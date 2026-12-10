#!/usr/bin/env python3
"""
Build the final fail-closed Mihomo config.yaml from environment variables,
converted upstream/exit proxy JSONs, and user-editable rules.yaml.

Shared by entrypoint.sh (at startup) and panel.py (on live Save/Rollback)
so security guarantees (MATCH,exitNode, DoH DNS via exitNode, IPv6 off)
are always enforced identically.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import yaml


def parse_interval_seconds(raw: str, default: int = 300) -> int:
    s = (raw or "").strip().lower()
    m = re.fullmatch(r"(\d+)\s*([smh]?)", s)
    if not m:
        return default
    val = int(m.group(1))
    unit = m.group(2) or "s"
    mult = {"s": 1, "m": 60, "h": 3600}[unit]
    return max(30, val * mult)


def build_config(rules_path: str, output_path: str) -> dict:
    exit_enabled = os.environ.get("EXIT_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
    upstream_file = os.environ.get("UPSTREAM_FILE", "")
    exit_file = os.environ.get("EXIT_FILE", "")
    interval_sec = parse_interval_seconds(os.environ.get("SUB_TEST_INTERVAL", "5m"))

    proxies: list[dict] = []
    proxy_groups: list[dict] = []
    proxy_providers: dict = {}
    rule_providers: dict = {}
    extra_nameserver_policy: dict = {}
    user_rules: list[str] = []
    disabled_auto_rules: set[str] = set()
    warnings: list[str] = []

    has_upstream = False
    if upstream_file and os.path.isfile(upstream_file):
        with open(upstream_file, encoding="utf-8") as f:
            up_list = json.load(f)
        proxies.extend(up_list)
        up_names = [p["name"] for p in up_list]
        has_upstream = bool(up_names)
        if has_upstream:
            if len(up_names) > 1:
                proxy_groups.append({
                    "name": "UPSTREAM-AUTO",
                    "type": "url-test",
                    "url": "https://www.gstatic.com/generate_204",
                    "interval": interval_sec,
                    "tolerance": 50,
                    "proxies": up_names,
                })
                proxy_groups.append({
                    "name": "UPSTREAM",
                    "type": "select",
                    "proxies": ["UPSTREAM-AUTO"] + up_names,
                })
            else:
                proxy_groups.append({
                    "name": "UPSTREAM",
                    "type": "select",
                    "proxies": up_names,
                })

    exit_is_ssh = False
    exit_desc = ""
    if exit_enabled:
        if exit_file and os.path.isfile(exit_file):
            with open(exit_file, encoding="utf-8") as f:
                ex_list = json.load(f)
            for p in ex_list:
                if has_upstream and not p.get("dialer-proxy"):
                    p["dialer-proxy"] = "UPSTREAM"
            if len(ex_list) == 1:
                ex_list[0]["name"] = "exitNode"
                exit_is_ssh = ex_list[0].get("type") == "ssh"
                proxies.append(ex_list[0])
                exit_desc = f"exitNode (EXIT_URI: {ex_list[0].get('type')})"
            else:
                ex_names = [p["name"] for p in ex_list]
                exit_is_ssh = all(p.get("type") == "ssh" for p in ex_list)
                proxies.extend(ex_list)
                proxy_groups.append({
                    "name": "exitNode-auto",
                    "type": "url-test",
                    "url": "https://www.gstatic.com/generate_204",
                    "interval": interval_sec,
                    "tolerance": 50,
                    "proxies": ex_names,
                })
                proxy_groups.append({
                    "name": "exitNode",
                    "type": "select",
                    "proxies": ["exitNode-auto"] + ex_names,
                })
                exit_desc = f"exitNode ({len(ex_list)} EXIT_URI nodes)"
        else:
            raise ValueError("EXIT_ENABLED=true requires EXIT_URI to be set")
        final_outbound = "exitNode"
    else:
        final_outbound = "UPSTREAM" if has_upstream else "DIRECT"

    # Load user-editable rules.yaml (optional extra proxies/providers/groups/rules)
    if rules_path and os.path.isfile(rules_path):
        with open(rules_path, encoding="utf-8") as f:
            user_cfg = yaml.safe_load(f)
        if user_cfg is not None and not isinstance(user_cfg, dict):
            raise ValueError("rules.yaml must be a YAML mapping (key: value)")
        if isinstance(user_cfg, dict):
            if user_cfg.get("proxies") is not None:
                if not isinstance(user_cfg["proxies"], list):
                    raise ValueError("'proxies' in rules.yaml must be a list")
                proxies.extend(p for p in user_cfg["proxies"] if isinstance(p, dict))
            if user_cfg.get("proxy-providers") is not None:
                if not isinstance(user_cfg["proxy-providers"], dict):
                    raise ValueError("'proxy-providers' in rules.yaml must be a mapping")
                proxy_providers.update(user_cfg["proxy-providers"])
            if user_cfg.get("proxy-groups") is not None:
                if not isinstance(user_cfg["proxy-groups"], list):
                    raise ValueError("'proxy-groups' in rules.yaml must be a list")
                proxy_groups.extend(g for g in user_cfg["proxy-groups"] if isinstance(g, dict))
            if user_cfg.get("rule-providers") is not None:
                if not isinstance(user_cfg["rule-providers"], dict):
                    raise ValueError("'rule-providers' in rules.yaml must be a mapping")
                rule_providers.update(user_cfg["rule-providers"])
            if user_cfg.get("nameserver-policy") is not None:
                if not isinstance(user_cfg["nameserver-policy"], dict):
                    raise ValueError("'nameserver-policy' in rules.yaml must be a mapping")
                extra_nameserver_policy.update(user_cfg["nameserver-policy"])
            if user_cfg.get("disabled-auto-rules") is not None:
                if not isinstance(user_cfg["disabled-auto-rules"], list):
                    raise ValueError("'disabled-auto-rules' in rules.yaml must be a list")
                for r in user_cfg["disabled-auto-rules"]:
                    if isinstance(r, str) and r.strip():
                        disabled_auto_rules.add(r.strip())
            if user_cfg.get("rules") is not None:
                if not isinstance(user_cfg["rules"], list):
                    raise ValueError("'rules' in rules.yaml must be a list")
                for r in user_cfg["rules"]:
                    if not isinstance(r, str):
                        continue
                    r_str = r.strip()
                    if not r_str:
                        continue
                    if r_str.upper().startswith("MATCH,"):
                        msg = f"Ignoring MATCH rule in rules.yaml ({r_str!r}) — final rule is locked to {final_outbound}"
                        warnings.append(msg)
                        print(f"⚠️  {msg}", file=sys.stderr)
                        continue
                    user_rules.append(r_str)

    # Resolve Docker host domains (direct CIDRs & all other routing rules are managed in the panel / rules.yaml)
    host_domains = ["host.docker.internal", "gateway.docker.internal"]
    host_cidrs: list[str] = []
    for domain in host_domains:
        try:
            for res in socket.getaddrinfo(domain, None):
                ip = res[4][0]
                if ":" in ip:
                    continue
                cidr = f"{ip}/32"
                if cidr not in host_cidrs:
                    host_cidrs.append(cidr)
        except OSError:
            pass

    # Build ordered rules:
    # 1. Docker host -> DIRECT (toggleable via disabled-auto-rules)
    # 2. Block QUIC (UDP/443) when exitNode is TCP-only SSH
    # 3. User custom rules from rules.yaml
    # 4. Mandatory fail-closed final rule: MATCH,<final_outbound>
    rules: list[str] = []
    effective_rules: list[dict] = []
    auto_rules_meta: list[dict] = []

    def _add_auto_rule(rule_str: str, origin: str) -> None:
        enabled = rule_str not in disabled_auto_rules
        auto_rules_meta.append({"rule": rule_str, "origin": origin, "enabled": enabled})
        if enabled:
            rules.append(rule_str)
            effective_rules.append({"rule": rule_str, "source": "auto", "origin": origin})

    for d in host_domains:
        _add_auto_rule(f"DOMAIN,{d},DIRECT", "Docker Host")
    for cidr in host_cidrs:
        rule_type = "IP-CIDR6" if ":" in cidr else "IP-CIDR"
        _add_auto_rule(f"{rule_type},{cidr},DIRECT,no-resolve", "Docker Host")

    if exit_is_ssh:
        _add_auto_rule("AND,((NETWORK,UDP),(DST-PORT,443)),REJECT", "QUIC Block (SSH)")

    for r in user_rules:
        rules.append(r)
        effective_rules.append({"rule": r, "source": "custom", "origin": "rules.yaml"})

    final_rule = f"MATCH,{final_outbound}"
    rules.append(final_rule)
    effective_rules.append({"rule": final_rule, "source": "locked", "origin": "Fail-Closed"})

    nameserver_policy = {
        "host.docker.internal": "127.0.0.11",
        "gateway.docker.internal": "127.0.0.11",
    }
    nameserver_policy.update(extra_nameserver_policy)

    if final_outbound == "DIRECT":
        dns_nameservers = [
            "https://1.1.1.1/dns-query",
            "https://8.8.8.8/dns-query",
        ]
    else:
        dns_nameservers = [
            f"https://1.1.1.1/dns-query#{final_outbound}",
            f"https://8.8.8.8/dns-query#{final_outbound}",
        ]

    config: dict = {
        "mixed-port": 1080,
        "allow-lan": True,
        "bind-address": "*",
        "mode": "rule",
        "log-level": "info",
        "ipv6": False,
        "find-process-mode": "off",
        "unified-delay": True,
        "tcp-concurrent": True,
        "profile": {
            "store-selected": True,
            "store-fake-ip": True,
        },
        "tun": {
            "enable": True,
            "device": "tun0",
            "stack": "system",
            "auto-route": True,
            "strict-route": True,
            "auto-detect-interface": True,
            "dns-hijack": [
                "any:53",
                "tcp://any:53",
            ],
            "inet4-address": [
                "172.19.0.1/30",
            ],
        },
        "sniffer": {
            "enable": True,
            "force-dns-mapping": True,
            "parse-pure-ip": True,
            "sniff": {
                "HTTP": {
                    "ports": [80, "8080-8880"],
                    "override-destination": True,
                },
                "TLS": {
                    "ports": [443, 8443],
                },
                "QUIC": {
                    "ports": [443, 8443],
                },
            },
        },
        "dns": {
            "enable": True,
            "ipv6": False,
            "listen": "0.0.0.0:1053",
            "enhanced-mode": "fake-ip",
            "fake-ip-range": "198.18.0.1/16",
            "fake-ip-filter": [
                "host.docker.internal",
                "gateway.docker.internal",
                "localhost",
                "*.local",
            ],
            "default-nameserver": [
                "127.0.0.11",
            ],
            "proxy-server-nameserver": [
                "127.0.0.11",
            ],
            "nameserver-policy": nameserver_policy,
            "nameserver": dns_nameservers,
        },
        "proxies": proxies,
        "proxy-groups": proxy_groups,
        "rules": rules,
    }

    if proxy_providers:
        config["proxy-providers"] = proxy_providers
    if rule_providers:
        config["rule-providers"] = rule_providers

    clash_enabled = os.environ.get("CLASH_API_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
    clash_port = os.environ.get("CLASH_API_PORT", "9090").strip() or "9090"
    panel_port = os.environ.get("MIHOMO_PANEL_PORT", "9091").strip() or "9091"
    clash_secret = os.environ.get("CLASH_API_SECRET", "")
    if clash_enabled:
        config["external-controller"] = "0.0.0.0:9090"
        config["external-controller-cors"] = {
            "allow-origins": [
                f"http://127.0.0.1:{clash_port}",
                f"http://localhost:{clash_port}",
                f"http://127.0.0.1:{panel_port}",
                f"http://localhost:{panel_port}",
            ],
            "allow-private-network": False,
        }
        if os.path.isfile("/etc/mihomo/ui/index.html"):
            config["external-ui"] = "/etc/mihomo/ui"
        if clash_secret:
            config["secret"] = clash_secret

    # Resolve any file paths in SSH proxies' private-key field to inline PEM
    for p in proxies:
        if p.get("type") == "ssh" and isinstance(p.get("private-key"), str):
            pk = p["private-key"].strip()
            if not pk.startswith("-----BEGIN") and os.path.isfile(pk):
                with open(pk, encoding="utf-8") as kf:
                    p["private-key"] = kf.read()

    with open(output_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, sort_keys=False, allow_unicode=True)
    os.chmod(output_path, 0o600)

    hops = ["App", "TUN"]
    if has_upstream:
        hops.append("UPSTREAM")
    if exit_enabled:
        hops.append("exitNode")
    elif not has_upstream:
        hops.append("DIRECT (NO PROXY)")
    hops.append("🌐")

    return {
        "chain": " → ".join(hops),
        "exit_desc": exit_desc,
        "final": final_outbound,
        "user_rules_count": len(user_rules),
        "has_upstream": has_upstream,
        "exit_enabled": exit_enabled,
        "warnings": warnings,
        "auto_rules": auto_rules_meta,
        "effective_rules": effective_rules,
        "dns_nameservers": dns_nameservers,
        "proxy_summary": [
            {
                "name": p.get("name", ""),
                "type": p.get("type", ""),
                "server": p.get("server", ""),
                "port": p.get("port", ""),
                "dialer_proxy": p.get("dialer-proxy", ""),
            }
            for p in proxies
        ],
        "group_summary": [
            {
                "name": g.get("name", ""),
                "type": g.get("type", ""),
                "proxies": g.get("proxies", []),
                "use": g.get("use", []),
            }
            for g in proxy_groups
        ],
        "provider_summary": [
            {
                "name": k,
                "type": v.get("type", "") if isinstance(v, dict) else "",
                "url": v.get("url", "") if isinstance(v, dict) else "",
                "interval": v.get("interval", "") if isinstance(v, dict) else "",
            }
            for k, v in proxy_providers.items()
        ],
        "available_targets": list(dict.fromkeys(
            (["exitNode"] if exit_enabled else [])
            + (["UPSTREAM"] if has_upstream else [])
            + [g["name"] for g in proxy_groups if g.get("name") not in ("exitNode", "UPSTREAM", "UPSTREAM-AUTO", "exitNode-auto")]
            + [p["name"] for p in proxies if p.get("name") not in ("exitNode",) and p not in (up_list if has_upstream else [])]
            + ["DIRECT", "REJECT"]
        )),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rules", default=os.environ.get("RULES_PATH", "/etc/mihomo/rules.yaml"))
    parser.add_argument("--output", default=os.environ.get("CONFIG_PATH", "/etc/mihomo/config.yaml"))
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args()

    try:
        meta = build_config(args.rules, args.output)
    except Exception as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(meta, ensure_ascii=False))
    else:
        print(meta["chain"])
        print(f"EXIT_DESC:{meta['exit_desc']}")
        print(f"FINAL:{meta['final']}")
        print(f"USER_RULES:{meta['user_rules_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
