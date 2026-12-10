#!/usr/bin/env python3
"""
Manage the fail-closed iptables gateway firewall and live port-forwarding
between the host-facing mihomo container and the isolated (internal: true) t3code container.

- All outbound traffic from t3code (ISOLATED_IF) is routed exclusively into tun0 (table 2022)
  and NEVER permitted to leave via EXT_IF (FORWARD policy DROP).
- Inbound port forwards (e.g. 3773 T3 Code, 6080 noVNC, or custom ports) are stored in
  rules.yaml under `port-forwards:` and synced live to dedicated iptables chains
  (T3_PORTFWD_NAT / T3_PORTFWD_FWD).
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import yaml

RULES_PATH = Path(os.environ.get("RULES_PATH", "/etc/mihomo/rules.yaml"))
MIHOMO_ISOLATED_IP = os.environ.get("MIHOMO_ISOLATED_IP", "192.168.88.2").strip()
T3_ISOLATED_IP = os.environ.get("T3_ISOLATED_IP", "192.168.88.10").strip()
T3_PORT = int(os.environ.get("T3_PORT", "3773"))
BROWSER_PORT = int(os.environ.get("BROWSER_PORT", "6080"))
CLASH_API_INTERNAL_PORT = 9090
PANEL_INTERNAL_PORT = int(os.environ.get("MIHOMO_PANEL_INTERNAL_PORT", "9091"))

NAT_CHAIN = "T3_PORTFWD_NAT"
FWD_CHAIN = "T3_PORTFWD_FWD"
MIHOMO_TABLE = "2022"


def _run(cmd: list[str], check: bool = False) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=check)
        out = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, out
    except Exception as exc:
        return False, str(exc)


def detect_interfaces() -> tuple[str | None, str | None]:
    """Return (ext_if, isolated_if) by inspecting Linux routing/address tables."""
    isolated_if: str | None = None
    ext_if: str | None = None

    ok, out = _run(["ip", "-o", "-4", "addr", "show"])
    if ok:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                iface = parts[1]
                ip_cidr = parts[3]
                if ip_cidr.split("/")[0] == MIHOMO_ISOLATED_IP:
                    isolated_if = iface
                    break

    ok, out = _run(["ip", "-4", "route", "show", "table", "main"])
    if ok:
        for line in out.splitlines():
            if line.startswith("default "):
                m = re.search(r"\bdev\s+(\S+)", line)
                if m and m.group(1) not in ("tun0", isolated_if):
                    ext_if = m.group(1)
                    break

    return ext_if, isolated_if


def default_port_forwards() -> list[dict]:
    return [
        {
            "name": "T3 Code Web UI",
            "listen_port": T3_PORT,
            "target_host": T3_ISOLATED_IP,
            "target_port": T3_PORT,
            "protocol": "tcp",
            "enabled": True,
        },
        {
            "name": "Browser Live View (noVNC)",
            "listen_port": BROWSER_PORT,
            "target_host": T3_ISOLATED_IP,
            "target_port": BROWSER_PORT,
            "protocol": "tcp",
            "enabled": True,
        },
    ]


def validate_port_forward(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Port forward entry must be a mapping")
    name = str(item.get("name", "")).strip() or "Custom Forward"
    try:
        listen_port = int(item.get("listen_port"))
        target_port = int(item.get("target_port", listen_port))
    except (TypeError, ValueError) as exc:
        raise ValueError("listen_port and target_port must be integers (1-65535)") from exc
    if not (1 <= listen_port <= 65535) or not (1 <= target_port <= 65535):
        raise ValueError("Ports must be between 1 and 65535")

    target_host = str(item.get("target_host") or T3_ISOLATED_IP).strip()
    try:
        ipaddress.IPv4Address(target_host)
    except ValueError as exc:
        raise ValueError(f"target_host must be a valid IPv4 address (got {target_host!r})") from exc

    protocol = str(item.get("protocol", "tcp")).strip().lower()
    if protocol not in ("tcp", "udp"):
        raise ValueError("protocol must be 'tcp' or 'udp'")

    enabled = item.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in ("false", "0", "no", "off")
    else:
        enabled = bool(enabled)

    return {
        "name": name,
        "listen_port": listen_port,
        "target_host": target_host,
        "target_port": target_port,
        "protocol": protocol,
        "enabled": enabled,
    }


def load_port_forwards(rules_path: Path | str = RULES_PATH) -> list[dict]:
    p = Path(rules_path)
    if p.is_file():
        try:
            cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            if isinstance(cfg, dict) and "port-forwards" in cfg and isinstance(cfg["port-forwards"], list):
                items = []
                for raw in cfg["port-forwards"]:
                    try:
                        items.append(validate_port_forward(raw))
                    except ValueError:
                        continue
                return items
        except Exception:
            pass
    return default_port_forwards()


def _ensure_chain(table: str, chain: str) -> None:
    ok, _ = _run(["iptables", "-t", table, "-L", chain, "-n"])
    if not ok:
        _run(["iptables", "-t", table, "-N", chain])


def _ensure_rule(table: str, chain: str, rule_args: list[str], insert_pos: int | None = None) -> None:
    ok, _ = _run(["iptables", "-t", table, "-C", chain] + rule_args)
    if not ok:
        if insert_pos is not None:
            _run(["iptables", "-t", table, "-I", chain, str(insert_pos)] + rule_args)
        else:
            _run(["iptables", "-t", table, "-A", chain] + rule_args)


def setup_gateway_firewall() -> dict:
    """
    Configure fail-closed iptables FORWARD rules and policy routing so that:
    - All outbound packets from ISOLATED_IF (t3code) go ONLY into tun0 (table 2022).
    - Direct forwarding ISOLATED_IF -> EXT_IF is unconditionally DROPPED.
    - Inbound port-forwarded packets (EXT_IF -> ISOLATED_IF) are DNAT'd & MASQUERADEd.
    """
    ext_if, isolated_if = detect_interfaces()
    if not isolated_if:
        return {
            "ok": False,
            "error": f"Isolated interface ({MIHOMO_ISOLATED_IP}) not found",
            "ext_if": ext_if,
            "isolated_if": isolated_if,
        }

    # Fail-closed FORWARD policy
    _run(["iptables", "-P", "FORWARD", "DROP"])

    # Dedicated port-forwarding chains
    _ensure_chain("nat", NAT_CHAIN)
    _ensure_chain("filter", FWD_CHAIN)

    # Flush and rebuild base FORWARD chain deterministically
    _run(["iptables", "-F", "FORWARD"])
    _run(["iptables", "-A", "FORWARD", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"])
    _run(["iptables", "-A", "FORWARD", "-i", isolated_if, "-o", "tun0", "-j", "ACCEPT"])
    if ext_if:
        _run(["iptables", "-A", "FORWARD", "-i", ext_if, "-o", isolated_if, "-j", FWD_CHAIN])
        _run(["iptables", "-A", "FORWARD", "-i", isolated_if, "-o", ext_if, "-j", "DROP"])
    else:
        _run(["iptables", "-A", "FORWARD", "-o", isolated_if, "-j", FWD_CHAIN])

    # PREROUTING DNAT hook + POSTROUTING MASQUERADE on isolated_if
    if ext_if:
        _ensure_rule("nat", "PREROUTING", ["-i", ext_if, "-j", NAT_CHAIN], insert_pos=1)
    else:
        _ensure_rule("nat", "PREROUTING", ["-j", NAT_CHAIN], insert_pos=1)
    _ensure_rule("nat", "POSTROUTING", ["-o", isolated_if, "-j", "MASQUERADE"])

    # Block isolated container (t3code) from reaching Mihomo's management APIs (Clash API & Rules Panel)
    for mgmt_port in sorted({CLASH_API_INTERNAL_PORT, PANEL_INTERNAL_PORT}):
        _ensure_rule(
            "filter",
            "INPUT",
            ["-i", isolated_if, "-p", "tcp", "--dport", str(mgmt_port), "-j", "DROP"],
            insert_pos=1,
        )

    # Policy route: all non-local traffic arriving from isolated_if uses Mihomo's tun0 table (2022)
    _run(["ip", "rule", "del", "iif", isolated_if, "lookup", MIHOMO_TABLE])
    _run(["ip", "rule", "add", "iif", isolated_if, "lookup", MIHOMO_TABLE, "pref", "9003"])

    return {
        "ok": True,
        "ext_if": ext_if,
        "isolated_if": isolated_if,
    }


def sync_port_forwards(rules_path: Path | str = RULES_PATH) -> dict:
    """Apply all enabled port-forwards from rules.yaml into iptables live."""
    fw = setup_gateway_firewall()
    if not fw.get("ok"):
        return {**fw, "applied": 0, "items": load_port_forwards(rules_path)}

    items = load_port_forwards(rules_path)
    _run(["iptables", "-t", "nat", "-F", NAT_CHAIN])
    _run(["iptables", "-F", FWD_CHAIN])

    applied = 0
    errors: list[str] = []
    for item in items:
        if not item.get("enabled", True):
            continue
        proto = item["protocol"]
        lport = str(item["listen_port"])
        thost = item["target_host"]
        tport = str(item["target_port"])

        ok1, err1 = _run([
            "iptables", "-t", "nat", "-A", NAT_CHAIN,
            "-p", proto, "--dport", lport,
            "-j", "DNAT", "--to-destination", f"{thost}:{tport}",
        ])
        ok2, err2 = _run([
            "iptables", "-A", FWD_CHAIN,
            "-p", proto, "-d", thost, "--dport", tport,
            "-j", "ACCEPT",
        ])
        if ok1 and ok2:
            applied += 1
        else:
            errors.append(f"{item['name']} ({lport}): {err1 or err2}")

    return {
        "ok": len(errors) == 0,
        "ext_if": fw.get("ext_if"),
        "isolated_if": fw.get("isolated_if"),
        "applied": applied,
        "items": items,
        "errors": errors,
    }


def probe_tcp(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_port_forwards_status(rules_path: Path | str = RULES_PATH) -> dict:
    ext_if, isolated_if = detect_interfaces()
    items = load_port_forwards(rules_path)
    published_ports = {T3_PORT, BROWSER_PORT}

    # Check if FORWARD policy is DROP and ip rule 9003 exists
    ok_fw, fw_out = _run(["iptables", "-S", "FORWARD"])
    fw_drop = ok_fw and ("-P FORWARD DROP" in fw_out)
    ok_rule, rule_out = _run(["ip", "rule", "show"])
    rule_active = bool(
        isolated_if
        and ok_rule
        and (
            f"iif {isolated_if} lookup {MIHOMO_TABLE}" in rule_out
            or f"not from all iif lo lookup {MIHOMO_TABLE}" in rule_out
        )
    )

    enriched = []
    for idx, item in enumerate(items):
        reachable = probe_tcp(item["target_host"], item["target_port"]) if item["protocol"] == "tcp" else None
        enriched.append({
            **item,
            "index": idx,
            "target_reachable": reachable,
            "published_default": item["listen_port"] in published_ports,
        })

    return {
        "ok": fw_drop and rule_active,
        "firewall_drop": fw_drop,
        "tun_route_rule": rule_active,
        "ext_if": ext_if,
        "isolated_if": isolated_if,
        "mihomo_isolated_ip": MIHOMO_ISOLATED_IP,
        "t3_isolated_ip": T3_ISOLATED_IP,
        "items": enriched,
    }


if __name__ == "__main__":
    res = sync_port_forwards()
    if res.get("ok"):
        print(
            f"🛡️  Gateway firewall active ({res.get('isolated_if')} → tun0 only, "
            f"FORWARD DROP) | {res.get('applied', 0)} port-forward(s) applied"
        )
        sys.exit(0)
    print(f"⚠️  Gateway firewall warning: {res.get('error') or res.get('errors')}", file=sys.stderr)
    sys.exit(0)
