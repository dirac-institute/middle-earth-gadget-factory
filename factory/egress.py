"""Keep sandbox VMs off internal networks: firewall rules on qemu's traffic.

Sandbox VMs use qemu user-mode networking: every connection a VM makes is
a socket opened by its qemu process, in the controller container's network
namespace. vm.py starts qemu with the group SANDBOX_GID, and the rules here
match only sockets of that group (nft's `meta skgid`). So they apply to
sandbox VMs and to nothing else: the controller, agent containers and any
podman network (in the controller or inside a VM) are left alone.

The rules come from config/egress.toml: reject a VM's connections to its
`deny` networks except its `allow` ones; accept everything else. Loopback
and DNS to the nameservers in /etc/resolv.conf are always accepted (the
controller talks to VMs over loopback, and qemu's DNS forwards to those
nameservers).

apply() replaces the whole table in one nft transaction, so running it
again (every run does) never leaves the rules half-loaded. If it fails, the
run doesn't start: preflight aborts and says so.
"""
from __future__ import annotations

import ipaddress
import logging
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

TABLE = "gadget_factory_egress"
# The group qemu runs as (vm.py); the rules match only its sockets. Any
# number nothing else in the controller container uses would do: the
# container is rootful, so it needs no entry in /etc/group or a subgid map.
SANDBOX_GID = 64010
RESOLV_CONF = Path("/etc/resolv.conf")

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class EgressError(Exception):
    pass


def parse_networks(entries: list[str], what: str) -> list[Network]:
    nets = []
    for e in entries:
        try:
            nets.append(ipaddress.ip_network(e, strict=False))
        except ValueError as err:
            raise EgressError(f"config/egress.toml: bad {what} entry {e!r}: {err}") from None
    return nets


def nameservers(resolv_conf: Path = RESOLV_CONF) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The nameserver addresses in resolv.conf (scoped link-local ones skipped)."""
    found = []
    try:
        lines = resolv_conf.read_text().splitlines()
    except OSError:
        return found
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            try:
                addr = ipaddress.ip_address(parts[1])
            except ValueError:
                continue
            # nft can't match on a scope ("fe80::1%eth0"); link-local is
            # denied, so such a nameserver can't be used.
            if not getattr(addr, "scope_id", None):
                found.append(addr)
    return found


def _set(name: str, family: str, items) -> str:
    """An nft named set; `items` are networks or addresses of that family."""
    items = [str(i) for i in items]
    elements = f"\n        elements = {{ {', '.join(items)} }}" if items else ""
    return (f"    set {name} {{\n        type {family}_addr\n        flags interval{elements}\n    }}\n")


def ruleset(egress: dict, dns) -> str:
    """The nft script for an egress config and a list of nameserver addresses."""
    deny = parse_networks(egress.get("deny", []), "deny")
    allow = parse_networks(egress.get("allow", []), "allow")
    sets = []
    for v, family in ((4, "ipv4"), (6, "ipv6")):
        # Collapsing merges overlaps, which nft would refuse in an interval set.
        sets.append(_set(f"deny_v{v}", family,
                         ipaddress.collapse_addresses(n for n in deny if n.version == v)))
        sets.append(_set(f"allow_v{v}", family,
                         ipaddress.collapse_addresses(n for n in allow if n.version == v)))
        sets.append(_set(f"dns_v{v}", family, sorted({a for a in dns if a.version == v})))

    rules = """\
        oifname "lo" accept
        ip daddr @dns_v4 meta l4proto { tcp, udp } th dport 53 accept
        ip6 daddr @dns_v6 meta l4proto { tcp, udp } th dport 53 accept
        ip daddr @allow_v4 accept
        ip6 daddr @allow_v6 accept
        ip daddr @deny_v4 counter reject with icmpx type admin-prohibited
        ip6 daddr @deny_v6 counter reject with icmpx type admin-prohibited
"""
    # Only "output": qemu's connections are made in this namespace, and
    # nothing here forwards a VM's packets. Packets of any other socket, or
    # of none (kernel replies), never enter the sandbox_vm chain.
    chains = (f"    chain output {{\n"
              f"        type filter hook output priority filter; policy accept;\n"
              f"        meta skgid {SANDBOX_GID} jump sandbox_vm\n"
              f"    }}\n"
              f"    chain sandbox_vm {{\n{rules}    }}\n")
    # Declaring the table first makes the delete succeed even on the first
    # run; the three statements are applied as one transaction.
    return (f"table inet {TABLE}\ndelete table inet {TABLE}\n"
            f"table inet {TABLE} {{\n{''.join(sets)}{chains}}}\n")


def apply(egress: dict, resolv_conf: Path = RESOLV_CONF) -> None:
    """Load the rules into this network namespace. Raises EgressError on failure."""
    script = ruleset(egress, nameservers(resolv_conf))
    try:
        r = subprocess.run(["nft", "-f", "-"], input=script, capture_output=True, text=True,
                           timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EgressError(f"couldn't run nft: {e}") from None
    if r.returncode != 0:
        raise EgressError(f"nft refused the egress rules: {r.stderr.strip()[-1000:]}")
    log.info("egress rules loaded: %d denied, %d allowed networks",
             len(egress.get("deny", [])), len(egress.get("allow", [])))
