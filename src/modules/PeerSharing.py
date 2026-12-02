"""Private per-peer observation ledger and temporary traffic blocks."""
from contextlib import closing, contextmanager
import ipaddress
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from .PeerSharingPolicy import DEFAULT_POLICY, apply_incident, observe_origin, validate
from .PeerState import address_networks, configuration_lock
from .SharingFirewall import SharingFirewall
from .SharingOrigin import MAX_PORTS, OriginClient, origin_id, public_address


def _endpoint(value):
    if not isinstance(value, str) or ":" not in value:
        return None, None
    address, _, port = value.rpartition(":")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        return None, None
    try:
        return str(ipaddress.ip_address(address.strip("[]"))), int(port)
    except ValueError:
        return None, None


def _overlap(network, others):
    return any(network.version == other.version and network.overlaps(other) for other in others)


def _networks(value):
    networks = address_networks(value)
    return tuple(
        network for version in (4, 6)
        for network in ipaddress.collapse_addresses(n for n in networks if n.version == version)
    )


class PeerSharing:
    def __init__(self, path, *, firewall=None):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.firewall = firewall if firewall is not None else SharingFirewall()
        self.origin = OriginClient(self.path.with_name("peer-sharing-origin.json"))
        self.samples = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS policy (
                    id INTEGER PRIMARY KEY, policy TEXT NOT NULL, revision INTEGER NOT NULL, secret TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS peers (
                    configuration TEXT NOT NULL, peer TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY (configuration, peer)
                )
            """)
            conn.execute("INSERT OR IGNORE INTO policy VALUES (1, ?, 0, ?)",
                         (json.dumps(DEFAULT_POLICY), secrets.token_hex(32)))
            policy, self.revision, secret = conn.execute(
                "SELECT policy, revision, secret FROM policy WHERE id = 1"
            ).fetchone()
            self.policy = validate(json.loads(policy))
            self.secret = bytes.fromhex(secret)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as conn, conn:
            yield conn

    def snapshot(self):
        with self.lock:
            self.origin.refresh()
            return {"policy": self.policy, "revision": self.revision, "origin": self.origin.status}

    def save(self, payload):
        updated = validate(payload["policy"])
        with self.lock:
            if type(payload["revision"]) is not int or payload["revision"] != self.revision:
                raise ValueError("Settings changed. Reload and try again.")
            if updated == self.policy:
                return
            now = int(time.time())
            with self._connect() as conn:
                # A changed policy starts a fresh observation window. A previous
                # penalty keeps its deadline while blocking remains enabled.
                retained = []
                if updated["mode"] == "enforce":
                    for interface, peer, data in conn.execute("SELECT configuration, peer, state FROM peers"):
                        until = json.loads(data).get("until", 0)
                        if until > now:
                            retained.append((interface, peer, json.dumps({"until": until})))
                else:
                    for interface in list(self.firewall.applied):
                        self.firewall.replace(interface, {}, now)
                conn.execute("DELETE FROM peers")
                conn.executemany("INSERT INTO peers VALUES (?, ?, ?)", retained)
                conn.execute("UPDATE policy SET policy = ?, revision = ? WHERE id = 1",
                             (json.dumps(updated), self.revision + 1))
            self.samples.clear()
            self.policy, self.revision = updated, self.revision + 1

    def _observations(self, interface, peers, received):
        old = self.samples.get(interface, {})
        self.samples[interface] = received
        endpoints = {
            peer.id: _endpoint(peer.endpoint)
            for peer in peers if peer.id in old and received.get(peer.id, 0) > old[peer.id]
        }
        self.origin.refresh()
        source_key = self.origin.key if interface == self.origin.interface else None
        ports = {
            port for address, port in endpoints.values()
            if source_key and address == self.origin.address
        }
        mapped = self.origin.resolve(ports) if 0 < len(ports) <= MAX_PORTS else {}
        key = source_key or self.secret
        provenance = origin_id(key, "configured-origin:" + (self.origin.address if source_key else "direct"))
        observations = {}
        for peer, (address, port) in endpoints.items():
            direct = public_address(address) if address else None
            if direct:
                observations[peer] = origin_id(key, direct)
            elif source_key and address == self.origin.address:
                observations[peer] = mapped.get(port)
            else:
                observations[peer] = None
        return provenance, observations

    def _entries(self, peers, states, now):
        blocked = {peer: state["until"] for peer, state in states.items() if state.get("until", 0) > now}
        if not blocked:
            return {}
        active = {peer.id: _networks(peer.allowed_ip) for peer in peers}
        entries = {}
        for key, until in blocked.items():
            if key not in active:
                continue
            # Imported configurations may contain overlapping AllowedIPs.
            # Do not drop a range that could carry somebody else's traffic.
            others = [network for peer, networks in active.items() if peer != key for network in networks]
            networks = tuple(network for network in active[key] if not _overlap(network, others))
            if networks:
                entries[key] = (networks, until)
        return entries

    def tick(self, configuration, received=None, *, restore=False):
        if configuration.Protocol != "wg":
            return
        with configuration_lock(configuration), self.lock:
            if self.policy["mode"] == "off":
                return
            interface = configuration.Name
            peers = configuration.getPeersList()
            provenance, observations = self._observations(interface, peers, received) if received is not None else (None, {})
            now = int(time.time())
            with self._connect() as conn:
                states = {peer: json.loads(data) for peer, data in conn.execute(
                    "SELECT peer, state FROM peers WHERE configuration = ?", (interface,)
                )}
                writes = []
                for key, origin in observations.items():
                    state = states.setdefault(key, {})
                    before = json.dumps(state)
                    if origin is None:
                        if state.get("origin") is not None:
                            state.pop("origin")
                    else:
                        continuous = state.get("provenance") == provenance
                        state["provenance"] = provenance
                        hit = observe_origin(state, origin, now, self.policy, continuous=continuous)
                        if hit:
                            apply_incident(state, now, self.policy["stages"])
                    after = json.dumps(state)
                    if after != before:
                        writes.append((interface, key, after))
                conn.executemany("""
                    INSERT INTO peers VALUES (?, ?, ?)
                    ON CONFLICT(configuration, peer) DO UPDATE SET state = excluded.state
                """, writes)
            # Save the deadline first so a transient nft error can be retried
            # without changing the observation or applying a second penalty.
            if self.policy["mode"] == "enforce":
                self.firewall.replace(interface, self._entries(peers, states, now), now, force=restore)

    def prepare_route(self, interface, key, addresses):
        """Keep stale lease blocks off another user's newly installed route."""
        with self.lock:
            if self.policy["mode"] != "enforce":
                return
            now = int(time.time())
            ranges = _networks(addresses)
            entries = self.firewall.applied.get(interface, {})
            candidates = {
                owner: (networks, until) for owner, (networks, until) in entries.items()
                if until > now and owner != key and not any(_overlap(n, ranges) for n in networks)
            }
            with self._connect() as conn:
                row = conn.execute("SELECT state FROM peers WHERE configuration = ? AND peer = ?",
                                   (interface, key)).fetchone()
            until = json.loads(row[0]).get("until", 0) if row else 0
            if until > now and ranges:
                candidates[key] = (ranges, until)
            self.firewall.replace(interface, candidates, now)

    def clear_interface(self, interface):
        with self.lock:
            self.firewall.replace(interface, {}, int(time.time()))
            self.samples.pop(interface, None)

    def forget_peer(self, interface, key):
        with self.lock, self._connect() as conn:
            conn.execute("DELETE FROM peers WHERE configuration = ? AND peer = ?", (interface, key))

    def forget_interface(self, interface):
        with self.lock, self._connect() as conn:
            conn.execute("DELETE FROM peers WHERE configuration = ?", (interface,))

    def rename_interface(self, old, new):
        with self.lock, self._connect() as conn:
            conn.execute("UPDATE OR REPLACE peers SET configuration = ? WHERE configuration = ?", (new, old))
