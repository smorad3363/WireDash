"""Encrypted WireGuard traffic test in a disposable, disconnected namespace."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from modules.PeerSharing import PeerSharing
from modules.PeerSharingPolicy import DEFAULT_POLICY


def run(*arguments, input=None):
    try:
        return subprocess.check_output(arguments, input=input, text=True, stderr=subprocess.STDOUT).strip()
    except subprocess.CalledProcessError as error:
        raise RuntimeError(error.output.strip()) from error


def client(name, *arguments):
    return run("ip", "netns", "exec", name, *arguments)


def underlay(name, index):
    # These synthetic addresses exist only in this disconnected environment.
    server, station = f"11.240.{index}.1", f"11.240.{index}.2"
    adapter, remote = f"sharelink{index}", f"station{index}"
    run("ip", "link", "add", adapter, "type", "veth", "peer", "name", remote)
    run("ip", "link", "set", remote, "netns", name)
    run("ip", "addr", "add", f"{server}/30", "dev", adapter)
    run("ip", "link", "set", adapter, "up")
    client(name, "ip", "addr", "add", f"{station}/30", "dev", remote)
    client(name, "ip", "link", "set", remote, "up")
    return server


def keypair(folder, name):
    key = run("wg", "genkey")
    path = folder / name
    path.touch(mode=0o600)
    path.write_text(key + "\n")
    return str(path), run("wg", "pubkey", input=key)


def add_client(name, address, server_address, server_public, folder):
    private, public = keypair(folder, name)
    run("wg", "set", "wgtest0", "peer", public, "allowed-ips", f"{address}/32")
    client(name, "ip", "link", "add", "wgclient", "type", "wireguard")
    client(name, "wg", "set", "wgclient", "private-key", private, "peer", server_public,
           "allowed-ips", "10.230.4.1/32", "endpoint", server_address + ":51899")
    client(name, "ip", "addr", "add", f"{address}/32", "dev", "wgclient")
    client(name, "ip", "link", "set", "wgclient", "up")
    client(name, "ip", "route", "add", "10.230.4.1/32", "dev", "wgclient")
    return SimpleNamespace(id=public, endpoint=None, allowed_ip=f"{address}/32")


def ping(*args, expected=True):
    result = subprocess.run(args[:-1] + ("-c", "1", "-W", "1", args[-1]), capture_output=True, text=True)
    assert (result.returncode == 0) == expected, result.stdout + result.stderr


def main():
    assert os.environ.get("WIREDASH_DISPOSABLE_KERNEL_TEST") == "1"
    for name in ("sharedclient", "controlclient"):
        run("ip", "netns", "add", name)
        client(name, "ip", "link", "set", "lo", "up")
    first = underlay("sharedclient", 1)
    second = underlay("sharedclient", 2)
    control = underlay("controlclient", 3)
    run("ip", "link", "add", "wgtest0", "type", "wireguard")
    run("ip", "addr", "add", "10.230.4.1/24", "dev", "wgtest0")

    with tempfile.TemporaryDirectory(dir="/etc/wireguard") as work:
        folder = Path(work)
        server_private, server_public = keypair(folder, "server")
        run("wg", "set", "wgtest0", "private-key", server_private, "listen-port", "51899")
        run("ip", "link", "set", "wgtest0", "up")
        shared = add_client("sharedclient", "10.230.4.2", first, server_public, folder)
        other = add_client("controlclient", "10.230.4.3", control, server_public, folder)
        peers = [shared, other]
        configuration = SimpleNamespace(Protocol="wg", Name="wgtest0", getPeersList=lambda: peers)
        path = folder / "peer-sharing.db"
        guard = PeerSharing(path)
        guard.save({"revision": 0, "policy": {
            **DEFAULT_POLICY, "mode": "enforce", "quiet": 20,
            "stages": [{"incidents": 2, "window": 180, "duration": 7},
                       {"incidents": 1, "window": 240, "duration": 15}],
        }})

        def sample(at):
            endpoints = dict(line.split() for line in run("wg", "show", "wgtest0", "endpoints").splitlines())
            received = {key: int(count) for key, count, _ in
                        (line.split() for line in run("wg", "show", "wgtest0", "transfer").splitlines())}
            for peer in peers:
                peer.endpoint = endpoints[peer.id]
            with patch("modules.PeerSharing.time", SimpleNamespace(time=lambda: at)):
                guard.tick(configuration, received)

        def send_from(endpoint, at, listen_port=None):
            client("sharedclient", "wg", "set", "wgclient", "peer", server_public,
                   "endpoint", endpoint + ":51899")
            if listen_port is not None:
                client("sharedclient", "wg", "set", "wgclient", "listen-port", str(listen_port))
            ping("ip", "netns", "exec", "sharedclient", "ping", "10.230.4.1")
            sample(at)

        send_from(first, 100)
        for offset in range(5):
            send_from(first, 101 + offset, 51910 + offset)
        assert not guard.firewall.applied
        for offset, endpoint in enumerate((second, first, second, first)):
            send_from(endpoint, 110 + offset)
        assert not guard.firewall.applied, "First incident must be silent"

        for offset, endpoint in enumerate((second, first, second, first)):
            send_from(endpoint, 135 + offset)
        assert set(guard.firewall.applied["wgtest0"]) == {shared.id}
        ping("ip", "netns", "exec", "sharedclient", "ping", "10.230.4.1", expected=False)
        ping("ping", "10.230.4.2", expected=False)
        ping("ip", "netns", "exec", "controlclient", "ping", "10.230.4.1")

        # Restore the remaining deadline from SQLite into an empty firewall.
        guard.firewall.replace("wgtest0", {}, 139)
        guard = PeerSharing(path)
        with patch("modules.PeerSharing.time", SimpleNamespace(time=lambda: 139)):
            guard.tick(configuration, restore=True)
        assert guard.firewall.applied["wgtest0"][shared.id][1] == 145
        ping("ip", "netns", "exec", "sharedclient", "ping", "10.230.4.1", expected=False)
        time.sleep(6)
        ping("ip", "netns", "exec", "sharedclient", "ping", "10.230.4.1")
        print("PASS encrypted peer isolation, port changes, observation, timeout and restart")

        # A normal restriction remains effective when the guard expires.
        run("wg", "set", "wgtest0", "peer", shared.id, "remove")
        peers.remove(shared)
        with patch("modules.PeerSharing.time", SimpleNamespace(time=lambda: 145)):
            guard.tick(configuration)
        ping("ip", "netns", "exec", "sharedclient", "ping", "10.230.4.1", expected=False)
        ping("ip", "netns", "exec", "controlclient", "ping", "10.230.4.1")
        print("PASS a separate restriction survives and the control peer remains online")


if __name__ == "__main__":
    main()
