"""One private nftables table per WireGuard interface, with kernel expiration."""
import hashlib
import json
import re
import subprocess


class SharingFirewall:
    owner = "WireDash sharing guard"

    def __init__(self):
        self.applied = {}

    @staticmethod
    def _run(*args, rules=None):
        return subprocess.run(
            ["nft", *args], input=rules, text=True, capture_output=True,
            check=True, timeout=4,
        ).stdout

    def replace(self, interface, entries, now, *, force=False):
        if not re.fullmatch(r"[a-zA-Z0-9_=+.\-]{1,15}", interface):
            raise ValueError("Invalid WireGuard interface name")
        entries = {peer: entry for peer, entry in entries.items() if entry[1] > now}
        if not force and entries == self.applied.get(interface, {}):
            return
        table = "wiredash_share_" + hashlib.sha256(interface.encode()).hexdigest()[:16]
        listing = json.loads(self._run("-j", "list", "tables"))["nftables"]
        existing = next(
            (item["table"] for item in listing if item.get("table", {}).get("family") == "inet"
             and item["table"]["name"] == table),
            None,
        )
        rules = []
        if existing:
            if existing.get("comment") != self.owner:
                raise RuntimeError("The WireDash firewall table name is already in use")
            rules.append(f"delete table inet {table}")
        if entries:
            rules += [f"table inet {table} {{", f' comment "{self.owner}";']
            quoted = json.dumps(interface)
            families = []
            for version, protocol in ((4, "ip"), (6, "ip6")):
                elements = [
                    f"{network} timeout {until - now}s"
                    for networks, until in entries.values() if until > now
                    for network in networks if network.version == version
                ]
                if not elements:
                    continue
                families.append((version, protocol))
                rules += [
                    f" set blocked{version} {{ type ipv{version}_addr; flags interval, timeout;",
                    "  elements = { " + ", ".join(elements) + " }; }",
                ]
            for hook in ("input", "forward", "output"):
                rules.append(f" chain vpn_{hook} {{ type filter hook {hook} priority -10; policy accept;")
                for version, protocol in families:
                    if hook != "output":
                        rules.append(f"  iifname {quoted} {protocol} saddr @blocked{version} drop;")
                    if hook != "input":
                        rules.append(f"  oifname {quoted} {protocol} daddr @blocked{version} drop;")
                rules.append(" }")
            rules.append("}")
        if rules:
            self._run("-f", "-", rules="\n".join(rules) + "\n")
        if entries:
            self.applied[interface] = entries
        else:
            self.applied.pop(interface, None)
