"""Private origin detection, policy boundaries and durable recovery."""
import copy
from pathlib import Path
import random
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from modules.PeerSharing import PeerSharing
from modules.PeerSharingPolicy import DEFAULT_POLICY, apply_incident, observe_origin, validate
from modules.SharingOrigin import conntrack_origins, origin_id


class PolicyTest(unittest.TestCase):
    def events(self, origins, at=0, step=10, state=None):
        state = {} if state is None else state
        return [at + i * step for i, origin in enumerate(origins)
                if observe_origin(state, origin, at + i * step, DEFAULT_POLICY)]

    def test_mobile_and_shared_paths(self):
        random.seed(363)
        for _ in range(50):
            distinct = random.sample(range(1000), 35)
            self.assertEqual(self.events(distinct), [])
            pair = random.sample(range(1000), 2)
            self.assertEqual(self.events(pair * 20), [40])
            self.assertEqual(self.events([1, 2, 1, 2, 1], step=100), [])
        self.assertEqual(self.events([1, 2, 3, 1, 2, 3]), [40])
        self.assertEqual(self.events([1, 2, 2, 2, 2, 2]), [])

    def test_latch_and_unknown_origin(self):
        state = {}
        self.assertEqual(self.events("ababab", state=state), [40])
        state.pop("origin")
        self.assertEqual(self.events("ababab", at=60, state=state), [])
        self.assertEqual(self.events("babab", at=720, state=state), [760])

    def test_exact_penalties_and_expiry(self):
        state = {}
        stages = DEFAULT_POLICY["stages"]
        apply_incident(state, 60, stages)
        self.assertNotIn("until", state)
        at = 60 + 86399
        apply_incident(state, at, stages)
        self.assertEqual(state["until"], at + 1800)
        apply_incident(state, at + 1799, stages)
        self.assertEqual(state["until"], at + 1800)
        apply_incident(state, at + 1800, stages)
        self.assertEqual(state["until"], at + 1800 + 7200)
        apply_incident(state, at + 604799, stages)
        self.assertEqual(state["until"], at + 604799 + 7200)
        next_at = state["until"]
        apply_incident(state, next_at, stages)
        self.assertEqual((state["until"], state["stage"], state["incidents"]), (next_at, 0, [next_at]))
        state = {}
        apply_incident(state, 10, stages)
        apply_incident(state, 86410, stages)
        self.assertNotIn("until", state)

    def test_custom_stages_and_validation(self):
        rules = [{"incidents": 1, "window": 300, "duration": 30},
                 {"incidents": 2, "window": 500, "duration": 60},
                 {"incidents": 2, "window": 1000, "duration": 90}]
        policy = validate({**DEFAULT_POLICY, "quiet": 50, "stages": rules})
        state = {}
        for at, until in [(0, 30), (100, 30), (120, 180), (200, 180), (220, 310)]:
            apply_incident(state, at, policy["stages"])
            self.assertEqual(state["until"], until)
        for invalid in (
            {**DEFAULT_POLICY, "switches": True}, {**DEFAULT_POLICY, "quiet": 1},
            {**DEFAULT_POLICY, "stages": []}, {**DEFAULT_POLICY, "mode": "bad"},
        ):
            with self.assertRaises(ValueError):
                validate(invalid)

    def test_conntrack_exact_tuple_and_ambiguous_origins(self):
        secret = b"k" * 32

        def line(ip, port, src="10.251.205.89", dest="94.183.150.141", dest_port=51820):
            return (f"udp 17 90 src={ip} dst={dest} sport=23456 dport={dest_port} "
                    f"src={src} dst=10.251.205.90 sport=51820 dport={port} [ASSURED] mark=0")

        output = "\n".join([
            line("8.8.8.8", 41000), line("9.9.9.9", 41000), line("9.9.9.9", 41001),
            line("1.1.1.1", 41002, src="10.251.205.88"), line("1.1.1.1", 41003, dest_port=443),
            line("8.8.8.8", 41004, dest="94.183.150.140"), line("10.2.3.4", 41005),
        ])
        result = conntrack_origins(
            output, ingress="94.183.150.141", public_port=51820, inside="10.251.205.90",
            remote="10.251.205.89", target_port=51820, ports=set(range(41000, 41010)), key=secret,
        )
        self.assertEqual(result, {"41001": origin_id(secret, "9.9.9.9")})


class FakeFirewall:
    def __init__(self):
        self.applied = {}

    def replace(self, interface, entries, now, *, force=False):
        if entries:
            self.applied[interface] = entries
        else:
            self.applied.pop(interface, None)


class LifecycleTest(unittest.TestCase):
    def test_durable_observations_and_only_own_block_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sharing.db"
            guard = PeerSharing(path, firewall=FakeFirewall())
            peer = SimpleNamespace(id="shared", endpoint="8.8.8.8:2000", allowed_ip="10.8.0.2/32")
            other = SimpleNamespace(id="other", endpoint="9.9.9.9:2000", allowed_ip="10.8.0.3/32")
            active = [peer, other]
            config = SimpleNamespace(Protocol="wg", Name="wg0", getPeersList=lambda: active)
            self.assertEqual(guard.snapshot()["policy"]["mode"], "off")
            policy = copy.deepcopy(DEFAULT_POLICY)
            policy["mode"] = "enforce"
            guard.save({"policy": policy, "revision": 0})
            with self.assertRaises(ValueError):
                guard.save({"policy": policy, "revision": 0})
            received = 100

            def sample(at, endpoint):
                nonlocal received
                received += 5
                peer.endpoint = endpoint
                with patch("modules.PeerSharing.time", SimpleNamespace(time=lambda: at)):
                    guard.tick(config, {"shared": received, "other": 100})

            for at in range(5):
                sample(at, f"8.8.8.8:{2000 + at}")
            for at, address in enumerate(("9.9.9.9", "8.8.8.8") * 2, 10):
                sample(at, address + ":3000")
            self.assertFalse(guard.firewall.applied)
            # Process restart between first and second incident.
            guard = PeerSharing(path, firewall=FakeFirewall())
            sample(630, "8.8.8.8:4000")
            for at, address in enumerate(("9.9.9.9", "8.8.8.8") * 2, 631):
                sample(at, address + ":5000")
            until = 634 + 1800
            self.assertEqual(guard.firewall.applied["wg0"]["shared"][1], until)
            self.assertNotIn("other", guard.firewall.applied["wg0"])
            guard = PeerSharing(path, firewall=FakeFirewall())
            with patch("modules.PeerSharing.time", SimpleNamespace(time=lambda: 650)):
                guard.tick(config, restore=True)
                self.assertEqual(guard.firewall.applied["wg0"]["shared"][1], until)
                guard.prepare_route("wg0", "new", peer.allowed_ip)
                self.assertFalse(guard.firewall.applied)
            # Simulate a manual/quota restriction, with a different lease reused.
            active.remove(peer)
            other.allowed_ip = peer.allowed_ip
            sample(until, "8.8.8.8:6000")
            self.assertEqual([p.id for p in active], ["other"])
            self.assertFalse(guard.firewall.applied)
            self.assertNotIn(b"8.8.8.8", path.read_bytes())

    def test_monitoring_does_not_apply_retroactive_penalties(self):
        with tempfile.TemporaryDirectory() as folder:
            guard = PeerSharing(Path(folder) / "sharing.db", firewall=FakeFirewall())
            policy = {**DEFAULT_POLICY, "mode": "observe"}
            guard.save({"policy": policy, "revision": 0})
            guard.save({"policy": {**policy, "mode": "enforce"}, "revision": 1})
            self.assertEqual(guard.snapshot()["revision"], 2)
            self.assertFalse(guard.firewall.applied)


if __name__ == "__main__":
    unittest.main()
