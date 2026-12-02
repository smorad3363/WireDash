"""Private, authenticated origin lookup for a WireGuard GRE forward with SNAT.

Run this file with the frontend's JSON configuration to serve lookups. Replies
contain keyed origin identifiers only. No raw public addresses leave the frontend.
"""
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

MAX_PORTS = 8192
MAX_REQUEST = 65536
MAX_RESPONSE = 800000
IP_FIELDS = re.compile(r"\b(src|dst|sport|dport)=([^\s]+)")
TOKEN = re.compile(r"[0-9a-f]{64}")


def signature(key, context, data):
    return hmac.digest(key, context + b"\0" + data, hashlib.sha256).hex()


def public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address.is_global and not address.is_multicast:
        return str(address)
    return None


def origin_id(key, address):
    return signature(key, b"origin", address.encode())


def _private_ip(value):
    address = ipaddress.ip_address(value)
    if not any(address in ipaddress.ip_network(block) for block in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
    )):
        raise ValueError("Origin service requires a private tunnel address")
    return str(address)


def _port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Invalid origin service port")
    return value


def _secret(value):
    if not TOKEN.fullmatch(value):
        raise ValueError("Origin service key must be 32 bytes encoded as hex")
    return bytes.fromhex(value)


class OriginClient:
    def __init__(self, path):
        self.path = Path(path)
        self.interface = None
        self.address = None
        self.key = None
        self.status = "unconfigured"
        self._mtime = None

    def refresh(self):
        try:
            changed = self.path.stat().st_mtime_ns
            if self._mtime == changed:
                return
            raw = json.loads(self.path.read_text())
            self.interface = raw["interface"]
            self.address = _private_ip(raw["address"])
            self.port = _port(raw["port"])
            self.key = _secret(raw["key"])
            self.status = "configured"
            self._mtime = changed
        except (OSError, ValueError, KeyError, TypeError):
            self._mtime = None
            self.key = self.address = self.interface = None
            self.status = "invalid" if self.path.is_file() else "unconfigured"

    def resolve(self, ports):
        if not ports:
            return {}
        nonce = secrets.token_hex(16)
        body = json.dumps({"nonce": nonce, "time": int(time.time()), "ports": sorted(ports)}).encode()
        connection = http.client.HTTPConnection(self.address, self.port, timeout=3)
        try:
            connection.request("POST", "/origins", body, {
                "X-Origin-Signature": signature(self.key, b"request", body),
                "Content-Type": "application/json",
            })
            response = connection.getresponse()
            data = response.read(MAX_RESPONSE + 1)
            provided = response.getheader("X-Origin-Signature", "")
            if response.status != 200 or len(data) > MAX_RESPONSE or not hmac.compare_digest(
                signature(self.key, b"response", data), provided
            ):
                raise ValueError("Origin reply could not be verified")
            payload = json.loads(data)
            if payload["nonce"] != nonce:
                raise ValueError("Origin reply is stale")
            origins = {
                port: payload["origins"][str(port)] for port in ports
                if TOKEN.fullmatch(payload["origins"].get(str(port), ""))
            }
            self.status = "connected"
            return origins
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            self.status = "unreachable"
            return {}
        finally:
            connection.close()


def conntrack_origins(output, *, ingress, public_port, inside, remote, target_port, ports, key):
    origins, ambiguous = {}, set()
    for line in output.splitlines():
        tuples = IP_FIELDS.findall(line)
        if [field for field, _ in tuples] != ["src", "dst", "sport", "dport"] * 2:
            continue
        address, destination, _, dport, reply_source, reply_destination, reply_port, mapped_port = (
            value for _, value in tuples
        )
        if (destination, dport, reply_source, reply_destination, reply_port) != (
            ingress, str(public_port), remote, inside, str(target_port),
        ) or not mapped_port.isdecimal() or int(mapped_port) not in ports:
            continue
        address = public_address(address)
        if address:
            token = origin_id(key, address)
            if mapped_port in origins and origins[mapped_port] != token:
                ambiguous.add(mapped_port)
            origins[mapped_port] = token
    return {port: token for port, token in origins.items() if port not in ambiguous}


def serve(config):
    inside = _private_ip(config["address"])
    remote = _private_ip(config["remote"])
    ingress = str(ipaddress.IPv4Address(config["ingress"]))
    public_port = _port(config["public_port"])
    target_port = _port(config["target_port"])
    key = _secret(config["key"])
    service_port = _port(config["port"])
    allowed_client = _private_ip(config.get("client", remote))

    class Lookup(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_REQUEST or self.path != "/origins":
                    raise ValueError
                body = self.rfile.read(length)
                if self.client_address[0] != allowed_client or not hmac.compare_digest(
                    signature(key, b"request", body), self.headers.get("X-Origin-Signature", "")
                ):
                    self.send_error(403)
                    return
                query = json.loads(body)
                if type(query["time"]) is not int or abs(query["time"] - time.time()) > 15:
                    raise ValueError
                if not re.fullmatch(r"[a-f0-9]{32}", query["nonce"]) or not (
                    isinstance(query["ports"], list) and 0 < len(query["ports"]) <= MAX_PORTS
                ):
                    raise ValueError
                ports = {_port(value) for value in query["ports"]}
            except (OSError, ValueError, TypeError, KeyError):
                self.send_error(400)
                return
            try:
                result = subprocess.run([
                    "conntrack", "-L", "-f", "ipv4", "-p", "udp",
                    "--orig-dst", ingress, "--dport", str(public_port),
                    "--reply-src", remote, "--reply-dst", inside,
                    "--reply-port-src", str(target_port),
                ], text=True, capture_output=True, check=True, timeout=2).stdout
            except (OSError, subprocess.SubprocessError):
                self.send_error(503)
                return
            origins = conntrack_origins(
                result, ingress=ingress, public_port=public_port, inside=inside,
                remote=remote, target_port=target_port, ports=ports, key=key,
            )
            reply = json.dumps({"nonce": query["nonce"], "origins": origins}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.send_header("X-Origin-Signature", signature(key, b"response", reply))
            self.end_headers()
            self.wfile.write(reply)

    # The GRE translation and conntrack lookup in this collector are IPv4.
    ipaddress.IPv4Address(inside)
    with HTTPServer((inside, service_port), Lookup) as server:
        server.serve_forever()


if __name__ == "__main__":
    with open(sys.argv[1]) as handle:
        serve(json.load(handle))
