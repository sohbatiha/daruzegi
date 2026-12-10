#!/usr/bin/env python3
"""
Lightweight web panel for managing Mihomo rules.yaml with:
- Quick-add rule builder & full YAML editor
- Pre-apply validation via `mihomo -t`
- Zero-downtime live reload via Clash API (`PUT /configs?force=true`)
- Persistent snapshot history, unified diff viewer, and one-click rollback
"""

from __future__ import annotations

import concurrent.futures
import datetime
import difflib
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

from build_config import build_config
from port_forward import (
    T3_ISOLATED_IP,
    get_port_forwards_status,
    load_port_forwards,
    sync_port_forwards,
    validate_port_forward,
)

RULES_PATH = Path(os.environ.get("RULES_PATH", "/etc/mihomo/rules.yaml"))
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/etc/mihomo/config.yaml"))
HISTORY_DIR = Path(os.environ.get("HISTORY_DIR", "/etc/mihomo/history"))
PANEL_PORT = int(os.environ.get("MIHOMO_PANEL_INTERNAL_PORT", "9091"))
CLASH_API_HOST_PORT = os.environ.get("CLASH_API_PORT", "9090")
CLASH_API_SECRET = os.environ.get("CLASH_API_SECRET", "")
SOCKS_INTERNAL_PORT = int(os.environ.get("SOCKS_INTERNAL_PORT", "1080"))
T3_PORT = int(os.environ.get("T3_PORT", "3773"))
BROWSER_PORT = int(os.environ.get("BROWSER_PORT", "6080"))
MAX_HISTORY = int(os.environ.get("MIHOMO_MAX_HISTORY", "100"))

_LOCK = threading.Lock()
_REQ_LOCK = threading.Lock()
_REQ_DOMAINS: dict[str, dict] = {}
_REQ_IPS: dict[str, dict] = {}
_REQ_MAX_ITEMS = 1000
_LOG_CONN_RE = re.compile(
    r"^\[(TCP|UDP)\]\s+(\S+)\s+-->\s+(.+?)\s+match\s+(.+?)\s+using\s+(.+)$",
    re.IGNORECASE,
)


def _split_host_port(addr: str) -> tuple[str, str]:
    s = (addr or "").strip()
    if s.startswith("[") and "]:" in s:
        h, p = s[1:].rsplit("]:", 1)
        return h.strip(), p.strip()
    if ":" in s:
        h, p = s.rsplit(":", 1)
        return h.strip(), p.strip()
    return s, ""


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _record_request(host: str, port: str, proto: str, rule: str, proxy: str, src: str = "") -> None:
    host = (host or "").strip().rstrip(".")
    if not host:
        return
    is_ip = _is_ip_literal(host)
    # Skip fake-ip range noise if an IP literal is in 198.18.0.0/16
    if is_ip and host.startswith("198.18."):
        return
    now_ts = time.time()
    now_str = datetime.datetime.now().strftime("%H:%M:%S")
    store = _REQ_IPS if is_ip else _REQ_DOMAINS
    key = host.lower()
    with _REQ_LOCK:
        rec = store.get(key)
        if rec is None:
            if len(store) >= _REQ_MAX_ITEMS:
                oldest_key = min(store, key=lambda k: store[k]["last_ts"])
                store.pop(oldest_key, None)
            store[key] = {
                "target": host,
                "kind": "ip" if is_ip else "dns",
                "count": 1,
                "ports": [port] if port else [],
                "protos": [proto.upper()] if proto else [],
                "last_rule": rule,
                "last_proxy": proxy,
                "last_src": src,
                "first_seen": now_str,
                "last_seen": now_str,
                "last_ts": now_ts,
            }
        else:
            rec["count"] += 1
            if port and port not in rec["ports"] and len(rec["ports"]) < 8:
                rec["ports"].append(port)
            if proto and proto.upper() not in rec["protos"]:
                rec["protos"].append(proto.upper())
            if rule:
                rec["last_rule"] = rule
            if proxy:
                rec["last_proxy"] = proxy
            if src:
                rec["last_src"] = src
            rec["last_seen"] = now_str
            rec["last_ts"] = now_ts


def _request_tracker_loop() -> None:
    """Background daemon that subscribes to Mihomo info logs to record every requested domain & IP."""
    while True:
        try:
            url = "http://127.0.0.1:9090/logs?level=info"
            req = urllib.request.Request(url, headers=_clash_headers())
            with urllib.request.urlopen(req, timeout=None) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    payload = str(obj.get("payload", "")).strip()
                    m = _LOG_CONN_RE.match(payload)
                    if not m:
                        continue
                    proto, src_addr, dst_addr, rule, proxy = m.groups()
                    src_host, _ = _split_host_port(src_addr)
                    dst_host, dst_port = _split_host_port(dst_addr)
                    _record_request(dst_host, dst_port, proto, rule.strip(), proxy.strip(), src_host)
        except Exception:
            time.sleep(2)


def _get_requested_snapshot() -> dict:
    with _REQ_LOCK:
        domains = sorted(_REQ_DOMAINS.values(), key=lambda x: x["last_ts"], reverse=True)
        ips = sorted(_REQ_IPS.values(), key=lambda x: x["last_ts"], reverse=True)
    return {
        "domains": domains[:300],
        "ips": ips[:300],
        "domain_count": len(_REQ_DOMAINS),
        "ip_count": len(_REQ_IPS),
    }


def _clear_requested_history() -> None:
    with _REQ_LOCK:
        _REQ_DOMAINS.clear()
        _REQ_IPS.clear()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _count_rules(yaml_text: str) -> int:
    try:
        data = yaml.safe_load(yaml_text)
        if isinstance(data, dict) and isinstance(data.get("rules"), list):
            return sum(1 for r in data["rules"] if isinstance(r, str) and r.strip())
    except Exception:
        pass
    return 0


def _read_rules_text() -> str:
    if RULES_PATH.is_file():
        return RULES_PATH.read_text(encoding="utf-8")
    return "rules: []\n"


def _list_snapshots() -> list[dict]:
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    snaps: list[dict] = []
    for p in sorted(HISTORY_DIR.glob("*.json"), reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            snaps.append(data)
        except Exception:
            continue
    return snaps


def _save_snapshot(content: str, action: str, message: str) -> dict:
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc).astimezone()
    ts_id = now.strftime("%Y%m%d_%H%M%S_%f")
    digest = _sha256(content)
    snap_id = f"{ts_id}_{digest[:6]}"
    snap = {
        "id": snap_id,
        "timestamp": now.isoformat(timespec="seconds"),
        "action": action,
        "message": message.strip() or action,
        "rules_count": _count_rules(content),
        "sha256": digest,
        "content": content,
    }
    target = HISTORY_DIR / f"{snap_id}.json"
    target.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")

    # Prune oldest snapshots beyond MAX_HISTORY
    all_files = sorted(HISTORY_DIR.glob("*.json"), reverse=True)
    for stale in all_files[MAX_HISTORY:]:
        try:
            stale.unlink()
        except OSError:
            pass
    return snap


def _ensure_initial_snapshot() -> None:
    snaps = _list_snapshots()
    current = _read_rules_text()
    if not snaps:
        _save_snapshot(current, "initial", "Initial rules.yaml")


def _record_external_drift_if_needed(current_text: str) -> None:
    snaps = _list_snapshots()
    if not snaps:
        _save_snapshot(current_text, "initial", "Initial rules.yaml")
    elif snaps[0].get("sha256") != _sha256(current_text):
        _save_snapshot(current_text, "external", "External file edit (captured before panel change)")


def _validate_candidate(candidate_text: str) -> tuple[bool, str, dict | None, Path | None]:
    """Validate candidate rules.yaml by building full config and running `mihomo -t`."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="mihomo-val-"))
    tmp_rules = tmp_dir / "rules.yaml"
    tmp_config = tmp_dir / "config.yaml"
    try:
        tmp_rules.write_text(candidate_text, encoding="utf-8")
        meta = build_config(str(tmp_rules), str(tmp_config))
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False, f"Config build error: {exc}", None, None

    env = os.environ.copy()
    env["SAFE_PATHS"] = "/etc/mihomo"
    proc = subprocess.run(
        ["mihomo", "-t", "-d", "/etc/mihomo/cache", "-f", str(tmp_config)],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    output = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False, output or "mihomo -t failed", None, None

    return True, output, meta, tmp_dir


def _reload_mihomo() -> tuple[bool, str]:
    """Trigger live config reload via Mihomo Clash API."""
    url = "http://127.0.0.1:9090/configs?force=true"
    payload = json.dumps({"path": str(CONFIG_PATH)}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if CLASH_API_SECRET:
        headers["Authorization"] = f"Bearer {CLASH_API_SECRET}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return True, f"Reloaded live (HTTP {resp.status})"
            return False, f"Unexpected status: HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return False, f"Clash API error HTTP {exc.code}: {body}"
    except Exception as exc:
        return False, f"Could not reach Mihomo Clash API: {exc}"


def _apply_rules(candidate_text: str, action: str, message: str) -> tuple[int, dict]:
    with _LOCK:
        ok, val_output, meta, tmp_dir = _validate_candidate(candidate_text)
        if not ok or tmp_dir is None or meta is None:
            return 400, {"ok": False, "error": val_output}

        try:
            current_text = _read_rules_text()
            _record_external_drift_if_needed(current_text)

            # Write rules.yaml (in-place write preserves bind-mount inode on Docker host!)
            RULES_PATH.write_text(candidate_text, encoding="utf-8")

            # Replace active config.yaml
            tmp_config = tmp_dir / "config.yaml"
            shutil.copyfile(tmp_config, CONFIG_PATH)
            os.chmod(CONFIG_PATH, 0o600)

            snap = _save_snapshot(candidate_text, action, message)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        reloaded, reload_msg = _reload_mihomo()
        pf_res = sync_port_forwards(RULES_PATH)
        return 200, {
            "ok": True,
            "reloaded": reloaded,
            "reload_message": reload_msg,
            "port_forwards_synced": pf_res.get("ok", False),
            "validation": val_output,
            "meta": meta,
            "snapshot": {k: v for k, v in snap.items() if k != "content"},
        }


def _get_state() -> dict:
    current = _read_rules_text()
    tmp_dir = Path(tempfile.mkdtemp(prefix="mihomo-meta-"))
    meta: dict = {}
    try:
        meta = build_config(str(RULES_PATH), str(tmp_dir / "config.yaml"))
    except Exception as exc:
        meta = {"error": str(exc)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    snaps = [
        {k: v for k, v in s.items() if k != "content"}
        for s in _list_snapshots()
    ]
    custom_items = _parse_custom_items(current)
    return {
        "rules_yaml": current,
        "sha256": _sha256(current),
        "meta": meta,
        "custom_items": custom_items,
        "zashboard_url": f"http://127.0.0.1:{CLASH_API_HOST_PORT}/ui",
        "history": snaps,
    }


def _parse_custom_items(rules_text: str) -> dict:
    try:
        cfg = yaml.safe_load(rules_text) or {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    proxies = [
        {
            "name": p.get("name", ""),
            "type": p.get("type", ""),
            "server": p.get("server", ""),
            "port": p.get("port", ""),
            "dialer_proxy": p.get("dialer-proxy", ""),
            "yaml_text": yaml.safe_dump(p, sort_keys=False, allow_unicode=True),
        }
        for p in (cfg.get("proxies") or []) if isinstance(p, dict)
    ]
    groups = [
        {
            "name": g.get("name", ""),
            "type": g.get("type", ""),
            "proxies": g.get("proxies", []),
            "use": g.get("use", []),
            "yaml_text": yaml.safe_dump(g, sort_keys=False, allow_unicode=True),
        }
        for g in (cfg.get("proxy-groups") or []) if isinstance(g, dict)
    ]
    providers = [
        {
            "name": k,
            "url": v.get("url", "") if isinstance(v, dict) else "",
            "interval": v.get("interval", "") if isinstance(v, dict) else "",
            "yaml_text": yaml.safe_dump(v, sort_keys=False, allow_unicode=True) if isinstance(v, dict) else "",
        }
        for k, v in (cfg.get("proxy-providers") or {}).items()
    ]
    rules = [
        r.strip() for r in (cfg.get("rules") or [])
        if isinstance(r, str) and r.strip()
    ]
    return {"proxies": proxies, "groups": groups, "providers": providers, "rules": rules}


def _get_redacted_effective_config() -> str:
    if not CONFIG_PATH.is_file():
        return "# Active config.yaml not found\n"
    try:
        data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return f"# Could not parse active config.yaml: {exc}\n"

    if isinstance(data, dict):
        if data.get("secret"):
            data["secret"] = "***REDACTED***"
        for p in data.get("proxies") or []:
            if not isinstance(p, dict):
                continue
            for secret_key in ("private-key", "password", "uuid"):
                if p.get(secret_key):
                    p[secret_key] = "***REDACTED***"
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _safe_slug(name: str, fallback: str = "custom") -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "").strip()).strip("-")
    return slug or fallback


def _run_convert(raw_text: str, prefix: str = "") -> tuple[bool, list[dict] | str]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="mihomo-imp-"))
    try:
        inp = tmp_dir / "input.txt"
        outp = tmp_dir / "output.json"
        inp.write_text(raw_text, encoding="utf-8")
        env = os.environ.copy()
        if prefix:
            env["NAME_PREFIX"] = prefix
        proc = subprocess.run(
            ["python3", "/convert.py", str(inp), str(outp)],
            capture_output=True, text=True, env=env, timeout=20, check=False,
        )
        if proc.returncode != 0 or not outp.is_file():
            err = (proc.stderr or proc.stdout or "convert.py failed").strip()
            return False, err
        return True, json.loads(outp.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, str(exc)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _import_proxy_or_sub(body: dict) -> tuple[int, dict]:
    mode = str(body.get("mode", "uri")).strip().lower()
    group_name = re.sub(r"[\r\n,]+", " ", str(body.get("name", "")).strip()).strip()
    uri_text = str(body.get("uri", "")).strip()
    sub_url = str(body.get("url", "")).strip()
    interval = int(body.get("interval") or 3600)

    current_text = _read_rules_text()
    try:
        cfg = yaml.safe_load(current_text)
    except Exception as exc:
        return 400, {"ok": False, "error": f"Current rules.yaml has invalid YAML: {exc}"}
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        return 400, {"ok": False, "error": "Current rules.yaml must be a YAML mapping"}

    cfg.setdefault("rules", [])

    if mode == "sub-provider":
        if not sub_url.startswith(("http://", "https://")):
            return 400, {"ok": False, "error": "Subscription URL must start with http:// or https://"}
        prov_name = _safe_slug(group_name, "sub-provider")
        providers = cfg.setdefault("proxy-providers", {})
        if not isinstance(providers, dict):
            return 400, {"ok": False, "error": "'proxy-providers' in rules.yaml must be a mapping"}
        exit_enabled = os.environ.get("EXIT_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
        prov_cfg: dict = {
            "type": "http",
            "url": sub_url,
            "interval": max(60, interval),
            "path": f"./prov-{prov_name}.yaml",
            "health-check": {
                "enable": True,
                "interval": 300,
                "url": "https://www.gstatic.com/generate_204",
            },
        }
        if exit_enabled:
            prov_cfg["proxy"] = "exitNode"
        providers[prov_name] = prov_cfg
        groups = cfg.setdefault("proxy-groups", [])
        if not isinstance(groups, list):
            return 400, {"ok": False, "error": "'proxy-groups' in rules.yaml must be a list"}
        groups = [g for g in groups if not (isinstance(g, dict) and g.get("name") == prov_name)]
        groups.append({"name": prov_name, "type": "select", "use": [prov_name]})
        cfg["proxy-groups"] = groups
        candidate_text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
        return _apply_rules(candidate_text, "save", f"Add subscription provider: {prov_name}")

    # mode == "uri" or "sub-convert"
    if mode == "sub-convert":
        if not sub_url.startswith(("http://", "https://")):
            return 400, {"ok": False, "error": "Subscription URL must start with http:// or https://"}
        try:
            req = urllib.request.Request(sub_url, headers={"User-Agent": "clash-verge/v2.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            return 400, {"ok": False, "error": f"Failed to fetch subscription URL: {exc}"}
        prefix = f"{_safe_slug(group_name, 'sub')}-"
    else:
        if not uri_text:
            return 400, {"ok": False, "error": "Please paste at least one proxy link (vless://, vmess://, trojan://, ss://, socks5://, ssh://)"}
        raw_text = uri_text
        prefix = ""

    ok, converted = _run_convert(raw_text, prefix=prefix)
    if not ok or not isinstance(converted, list) or not converted:
        return 400, {"ok": False, "error": f"Could not parse proxy/subscription:\n{converted}"}

    proxies = cfg.setdefault("proxies", [])
    if not isinstance(proxies, list):
        return 400, {"ok": False, "error": "'proxies' in rules.yaml must be a list"}
    existing_names = {p.get("name") for p in proxies if isinstance(p, dict)}

    # If single URI with a custom name, use that exact name
    if mode == "uri" and len(converted) == 1 and group_name:
        converted[0]["name"] = group_name

    added_names: list[str] = []
    for p in converted:
        base = p["name"]
        name = base
        idx = 2
        while name in existing_names:
            name = f"{base}-{idx}"
            idx += 1
        p["name"] = name
        existing_names.add(name)
        proxies.append(p)
        added_names.append(name)

    # Create a selectable proxy-group when importing a subscription or multiple URIs (or named group)
    created_group = None
    if mode == "sub-convert" or len(added_names) > 1:
        gname = group_name or _safe_slug(added_names[0], "custom-group")
        groups = cfg.setdefault("proxy-groups", [])
        if not isinstance(groups, list):
            return 400, {"ok": False, "error": "'proxy-groups' in rules.yaml must be a list"}
        auto_name = f"{gname}-auto"
        groups = [g for g in groups if not (isinstance(g, dict) and g.get("name") in (gname, auto_name))]
        if len(added_names) > 1:
            groups.append({
                "name": auto_name,
                "type": "url-test",
                "url": "https://www.gstatic.com/generate_204",
                "interval": 300,
                "tolerance": 50,
                "proxies": added_names,
            })
            groups.append({"name": gname, "type": "select", "proxies": [auto_name] + added_names})
        else:
            groups.append({"name": gname, "type": "select", "proxies": added_names})
        cfg["proxy-groups"] = groups
        created_group = gname

    candidate_text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    note = (
        f"Import subscription '{created_group}' ({len(added_names)} node(s))"
        if mode == "sub-convert"
        else f"Import {len(added_names)} proxy link(s): {', '.join(added_names[:3])}"
    )
    status, payload = _apply_rules(candidate_text, "save", note)
    if status == 200:
        payload["added_proxies"] = added_names
        payload["created_group"] = created_group
    return status, payload


def _remove_custom_item(kind: str, name: str) -> tuple[int, dict]:
    if not name:
        return 400, {"ok": False, "error": "Missing item name"}
    current_text = _read_rules_text()
    try:
        cfg = yaml.safe_load(current_text) or {}
    except Exception as exc:
        return 400, {"ok": False, "error": f"Invalid YAML: {exc}"}
    if not isinstance(cfg, dict):
        return 400, {"ok": False, "error": "rules.yaml must be a mapping"}

    if kind == "proxy":
        cfg["proxies"] = [p for p in (cfg.get("proxies") or []) if not (isinstance(p, dict) and p.get("name") == name)]
        if not cfg["proxies"]:
            cfg.pop("proxies", None)
    elif kind == "group":
        cfg["proxy-groups"] = [g for g in (cfg.get("proxy-groups") or []) if not (isinstance(g, dict) and g.get("name") == name)]
        if not cfg["proxy-groups"]:
            cfg.pop("proxy-groups", None)
    elif kind == "provider":
        provs = cfg.get("proxy-providers") or {}
        if isinstance(provs, dict):
            provs.pop(name, None)
            if not provs:
                cfg.pop("proxy-providers", None)
    else:
        return 400, {"ok": False, "error": f"Unknown kind: {kind}"}

    candidate_text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    return _apply_rules(candidate_text, "save", f"Remove custom {kind}: {name}")


def _update_custom_item(kind: str, orig_name: str, new_name: str, item_yaml: str) -> tuple[int, dict]:
    if not orig_name or not item_yaml.strip():
        return 400, {"ok": False, "error": "Missing item name or YAML content"}
    try:
        parsed = yaml.safe_load(item_yaml)
    except Exception as exc:
        return 400, {"ok": False, "error": f"Invalid YAML: {exc}"}
    if not isinstance(parsed, dict):
        return 400, {"ok": False, "error": "Item YAML must be a mapping (key: value)"}

    current_text = _read_rules_text()
    try:
        cfg = yaml.safe_load(current_text) or {}
    except Exception as exc:
        return 400, {"ok": False, "error": f"Current rules.yaml has invalid YAML: {exc}"}
    if not isinstance(cfg, dict):
        return 400, {"ok": False, "error": "rules.yaml must be a mapping"}

    if kind == "proxy":
        if not parsed.get("name") or not parsed.get("type"):
            return 400, {"ok": False, "error": "Proxy must include 'name' and 'type'"}
        items = list(cfg.get("proxies") or [])
        replaced = False
        for i, p in enumerate(items):
            if isinstance(p, dict) and p.get("name") == orig_name:
                items[i] = parsed
                replaced = True
                break
        if not replaced:
            return 404, {"ok": False, "error": f"Proxy '{orig_name}' not found"}
        cfg["proxies"] = items
        # If renamed, update references inside custom proxy-groups
        if parsed["name"] != orig_name:
            for g in cfg.get("proxy-groups") or []:
                if isinstance(g, dict) and isinstance(g.get("proxies"), list):
                    g["proxies"] = [parsed["name"] if x == orig_name else x for x in g["proxies"]]
        label = parsed["name"]
    elif kind == "group":
        if not parsed.get("name") or not parsed.get("type"):
            return 400, {"ok": False, "error": "Proxy group must include 'name' and 'type'"}
        items = list(cfg.get("proxy-groups") or [])
        replaced = False
        for i, g in enumerate(items):
            if isinstance(g, dict) and g.get("name") == orig_name:
                items[i] = parsed
                replaced = True
                break
        if not replaced:
            return 404, {"ok": False, "error": f"Group '{orig_name}' not found"}
        cfg["proxy-groups"] = items
        label = parsed["name"]
    elif kind == "provider":
        target_key = _safe_slug(new_name or orig_name, orig_name)
        provs = dict(cfg.get("proxy-providers") or {})
        if orig_name not in provs:
            return 404, {"ok": False, "error": f"Provider '{orig_name}' not found"}
        new_provs = {}
        for k, v in provs.items():
            if k == orig_name:
                new_provs[target_key] = parsed
            else:
                new_provs[k] = v
        cfg["proxy-providers"] = new_provs
        if target_key != orig_name:
            for g in cfg.get("proxy-groups") or []:
                if isinstance(g, dict) and isinstance(g.get("use"), list):
                    g["use"] = [target_key if x == orig_name else x for x in g["use"]]
        label = target_key
    else:
        return 400, {"ok": False, "error": f"Unknown kind: {kind}"}

    candidate_text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    return _apply_rules(candidate_text, "save", f"Edit custom {kind}: {label}")


def _update_rules_list(rules: list, message: str) -> tuple[int, dict]:
    cleaned = [str(r).strip() for r in rules if isinstance(r, str) and str(r).strip()]
    current_text = _read_rules_text()
    try:
        cfg = yaml.safe_load(current_text) or {}
    except Exception as exc:
        return 400, {"ok": False, "error": f"Current rules.yaml has invalid YAML: {exc}"}
    if not isinstance(cfg, dict):
        cfg = {}
    cfg["rules"] = cleaned
    candidate_text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    return _apply_rules(candidate_text, "save", message.strip() or f"Update routing rules ({len(cleaned)} rule(s))")


def _toggle_auto_rule(rule_str: str, enabled: bool, convert_to_custom: bool = False) -> tuple[int, dict]:
    rule_str = rule_str.strip()
    if not rule_str:
        return 400, {"ok": False, "error": "Missing auto rule"}
    current_text = _read_rules_text()
    try:
        cfg = yaml.safe_load(current_text) or {}
    except Exception as exc:
        return 400, {"ok": False, "error": f"Invalid YAML: {exc}"}
    if not isinstance(cfg, dict):
        cfg = {}

    disabled = [r for r in (cfg.get("disabled-auto-rules") or []) if isinstance(r, str) and r.strip()]
    if convert_to_custom:
        if rule_str not in disabled:
            disabled.append(rule_str)
        rules = [r for r in (cfg.get("rules") or []) if isinstance(r, str) and r.strip()]
        if rule_str not in rules:
            rules.insert(0, rule_str)
        cfg["rules"] = rules
        msg = f"Convert auto rule to custom: {rule_str}"
    elif not enabled:
        if rule_str not in disabled:
            disabled.append(rule_str)
        msg = f"Disable auto rule: {rule_str}"
    else:
        disabled = [r for r in disabled if r != rule_str]
        msg = f"Enable auto rule: {rule_str}"

    if disabled:
        cfg["disabled-auto-rules"] = disabled
    else:
        cfg.pop("disabled-auto-rules", None)

    candidate_text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    return _apply_rules(candidate_text, "save", msg)


def _run_cmd(cmd: list[str], timeout: float = 8.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out:
            return True, out
        err = (proc.stderr or "").strip()
        return False, err or f"exit {proc.returncode}"
    except Exception as exc:
        return False, str(exc)


def _http_probe(url: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = resp.read(2048).decode("utf-8", errors="replace")
            return {"ok": 200 <= resp.status < 400, "http_code": resp.status, "body": body}
    except Exception as exc:
        return {"ok": False, "http_code": None, "error": str(exc)}


def _check_socks_ip() -> dict:
    ok, out = _run_cmd(
        [
            "curl", "-sS", "--max-time", "8",
            "--socks5-hostname", f"127.0.0.1:{SOCKS_INTERNAL_PORT}",
            "https://api.ipify.org",
        ],
        timeout=10,
    )
    return {"ok": ok, "ip": out if ok else None, "error": None if ok else out}


def _check_tun_ip() -> dict:
    ok, out = _run_cmd(
        ["curl", "-sS", "--noproxy", "*", "--max-time", "8", "https://api.ipify.org"],
        timeout=10,
    )
    return {"ok": ok, "ip": out if ok else None, "error": None if ok else out}


def _check_geo() -> dict:
    ok, out = _run_cmd(
        ["curl", "-sS", "--noproxy", "*", "--max-time", "8", "https://ipwho.is/"],
        timeout=10,
    )
    if not ok:
        return {"ok": False, "error": out}
    try:
        data = json.loads(out)
        if not data.get("success", True):
            return {"ok": False, "error": data.get("message", "lookup failed")}
        tz_info = data.get("timezone") or {}
        conn = data.get("connection") or {}
        return {
            "ok": True,
            "ip": data.get("ip"),
            "country": data.get("country"),
            "country_code": data.get("country_code"),
            "city": data.get("city"),
            "isp": conn.get("isp") or conn.get("org"),
            "exit_timezone": tz_info.get("id"),
            "exit_utc": tz_info.get("utc"),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _check_dns() -> dict:
    try:
        with open("/etc/resolv.conf", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except OSError as exc:
        return {"ok": False, "nameservers": [], "uses_docker_dns": False, "tun0": False, "error": str(exc)}

    nameservers = [ln.split()[1] for ln in lines if ln.startswith("nameserver") and len(ln.split()) >= 2]
    uses_docker_dns = "127.0.0.11" in nameservers

    resolved_ip = None
    is_fake_ip = False
    resolve_error = None
    try:
        infos = socket.getaddrinfo("example.com", 443, socket.AF_INET)
        if infos:
            resolved_ip = infos[0][4][0]
            is_fake_ip = resolved_ip.startswith("198.18.")
    except OSError as exc:
        resolve_error = str(exc)

    tun_exists = os.path.isdir("/sys/class/net/tun0")
    ok = (not uses_docker_dns) and bool(nameservers) and tun_exists and (resolved_ip is not None)
    return {
        "ok": ok,
        "nameservers": nameservers,
        "uses_docker_dns": uses_docker_dns,
        "tun0": tun_exists,
        "sample_domain": "example.com",
        "sample_resolved_ip": resolved_ip,
        "fake_ip_active": is_fake_ip,
        "error": resolve_error,
    }


def _check_ipv6() -> dict:
    try:
        val = Path("/proc/sys/net/ipv6/conf/all/disable_ipv6").read_text(encoding="utf-8").strip()
    except OSError:
        val = "unavailable"
    disabled = val == "1"
    return {"ok": disabled, "disabled": disabled, "sysctl_value": val}


def _check_timezone() -> dict:
    tz_env = os.environ.get("TZ", "")
    now = datetime.datetime.now().astimezone()
    tzdata_ok = (not tz_env) or os.path.isfile(f"/usr/share/zoneinfo/{tz_env}")
    return {
        "ok": bool(tz_env) and tzdata_ok,
        "tz_env": tz_env or "unset",
        "tz_abbr": now.tzname() or "",
        "utc_offset": now.strftime("%z"),
        "local_time": now.strftime("%Y-%m-%d %H:%M:%S %Z %z"),
        "tzdata_present": tzdata_ok,
    }


def _clash_headers() -> dict:
    return {"Authorization": f"Bearer {CLASH_API_SECRET}"} if CLASH_API_SECRET else {}


def _get_monitor_snapshot() -> dict:
    conn = _http_probe("http://127.0.0.1:9090/connections", headers=_clash_headers())
    if not conn.get("ok") or not conn.get("body"):
        return {
            "ok": False,
            "error": conn.get("error") or f"Clash API HTTP {conn.get('http_code')}",
            "connections": [],
            "uploadTotal": 0,
            "downloadTotal": 0,
            "memory": 0,
        }
    try:
        # Re-fetch full body without 2KB truncation for connections list
        req = urllib.request.Request("http://127.0.0.1:9090/connections", headers=_clash_headers())
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        conns = data.get("connections") or []
        for c in conns:
            m = c.get("metadata") or {}
            proto = str(m.get("network") or "tcp")
            port = str(m.get("destinationPort") or "")
            src = str(m.get("sourceIP") or "")
            rule = str(c.get("rule") or "")
            if c.get("rulePayload"):
                rule = f"{rule}({c.get('rulePayload')})"
            chains = c.get("chains") or []
            proxy = " → ".join(reversed(chains)) if chains else ""
            host = str(m.get("host") or "").strip()
            dst_ip = str(m.get("destinationIP") or "").strip()
            if host and host.lower() not in _REQ_DOMAINS:
                _record_request(host, port, proto, rule, proxy, src)
            if dst_ip and dst_ip.lower() not in _REQ_IPS:
                _record_request(dst_ip, port, proto, rule, proxy, src)
        return {
            "ok": True,
            "uploadTotal": data.get("uploadTotal", 0),
            "downloadTotal": data.get("downloadTotal", 0),
            "memory": data.get("memory", 0),
            "connections": conns,
            "requested": _get_requested_snapshot(),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "connections": [], "uploadTotal": 0, "downloadTotal": 0, "memory": 0}


def _close_connection(conn_id: str = "") -> tuple[int, dict]:
    target = f"http://127.0.0.1:9090/connections/{conn_id}" if conn_id else "http://127.0.0.1:9090/connections"
    req = urllib.request.Request(target, headers=_clash_headers(), method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return 200, {"ok": 200 <= resp.status < 300}
    except Exception as exc:
        return 500, {"ok": False, "error": str(exc)}


def _test_proxy_item(kind: str, name: str) -> tuple[int, dict]:
    if not name:
        return 400, {"ok": False, "error": "Missing name"}
    enc = urllib.parse.quote(name, safe="")
    test_url = urllib.parse.quote("https://www.gstatic.com/generate_204", safe="")
    headers = _clash_headers()

    try:
        if kind == "proxy":
            url = f"http://127.0.0.1:9090/proxies/{enc}/delay?timeout=5000&url={test_url}"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=7) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            delay = data.get("delay")
            if isinstance(delay, int) and delay > 0:
                return 200, {"ok": True, "delay": delay, "label": f"{delay} ms"}
            return 200, {"ok": False, "error": data.get("message") or "Timeout"}

        if kind == "group":
            url = f"http://127.0.0.1:9090/group/{enc}/delay?timeout=5000&url={test_url}"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data:
                delays = [v for v in data.values() if isinstance(v, int) and v > 0]
                if delays:
                    best = min(delays)
                    return 200, {
                        "ok": True,
                        "delay": best,
                        "alive": len(delays),
                        "total": len(data),
                        "label": f"{best} ms ({len(delays)}/{len(data)} alive)",
                    }
            return 200, {"ok": False, "error": "No alive nodes"}

        if kind == "provider":
            hc_url = f"http://127.0.0.1:9090/providers/proxies/{enc}/healthcheck"
            req_hc = urllib.request.Request(hc_url, headers=headers)
            with urllib.request.urlopen(req_hc, timeout=10):
                pass
            info_url = f"http://127.0.0.1:9090/providers/proxies/{enc}"
            req_info = urllib.request.Request(info_url, headers=headers)
            with urllib.request.urlopen(req_info, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            nodes = data.get("proxies") or []
            delays = []
            for n in nodes:
                hist = n.get("history") or []
                if hist and isinstance(hist[-1].get("delay"), int) and hist[-1]["delay"] > 0:
                    delays.append(hist[-1]["delay"])
            if delays:
                best = min(delays)
                return 200, {
                    "ok": True,
                    "delay": best,
                    "alive": len(delays),
                    "total": len(nodes),
                    "label": f"{best} ms ({len(delays)}/{len(nodes)} alive)",
                }
            return 200, {"ok": False, "error": f"0/{len(nodes)} alive"}

        return 400, {"ok": False, "error": f"Unknown kind: {kind}"}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            msg = json.loads(body).get("message") or body
        except Exception:
            msg = body or f"HTTP {exc.code}"
        return 200, {"ok": False, "error": msg[:120]}
    except Exception as exc:
        return 200, {"ok": False, "error": str(exc)[:120]}


def _domain_matches_pattern(domain: str, pattern: str) -> bool:
    d = domain.lower().strip(".")
    p = pattern.lower().strip()
    if p.startswith("+."):
        base = p[2:]
        return d == base or d.endswith("." + base)
    if p.startswith("*."):
        base = p[2:]
        return d.endswith("." + base)
    return d == p


def _match_port_expr(port: int, expr: str) -> bool:
    for part in expr.split("/"):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            if lo.isdigit() and hi.isdigit() and int(lo) <= port <= int(hi):
                return True
        elif part.isdigit() and int(part) == port:
            return True
    return False


def _match_single_condition(rtype: str, payload: str, domain: str, ips: list[str], port: int, network: str) -> tuple[bool, str]:
    rt = rtype.upper()
    if rt == "DOMAIN":
        return (bool(domain) and domain.lower() == payload.lower()), "Exact domain match"
    if rt == "DOMAIN-SUFFIX":
        p = payload.lower().lstrip(".")
        return (bool(domain) and (domain.lower() == p or domain.lower().endswith("." + p))), "Domain suffix match"
    if rt == "DOMAIN-KEYWORD":
        return (bool(domain) and payload.lower() in domain.lower()), "Domain keyword match"
    if rt == "DOMAIN-REGEX":
        try:
            return (bool(domain) and bool(re.search(payload, domain, re.IGNORECASE))), "Domain regex match"
        except re.error:
            return False, ""
    if rt in ("IP-CIDR", "IP-CIDR6"):
        try:
            net = ipaddress.ip_network(payload, strict=False)
            for ip in ips:
                try:
                    if ipaddress.ip_address(ip) in net:
                        return True, f"IP {ip} ∈ {net}"
                except ValueError:
                    continue
        except ValueError:
            pass
        return False, ""
    if rt == "DST-PORT":
        return _match_port_expr(port, payload), f"Port {port} matched {payload}"
    if rt == "NETWORK":
        return network.lower() == payload.lower(), f"Network {network.upper()} matched"
    return False, ""


def _eval_compound_and(expr: str, domain: str, ips: list[str], port: int, network: str) -> tuple[bool, str]:
    # Parses Mihomo AND,((NETWORK,UDP),(DST-PORT,443)) style expressions
    inner = expr.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1]
    conds = re.findall(r"\(([^()]+)\)", inner)
    if not conds:
        return False, ""
    reasons = []
    for c in conds:
        parts = [x.strip() for x in c.split(",")]
        if len(parts) < 2:
            return False, ""
        ok, reason = _match_single_condition(parts[0], parts[1], domain, ips, port, network)
        if not ok:
            return False, ""
        reasons.append(reason)
    return True, " & ".join(reasons)


def _trace_proxy_chain(target: str, cfg: dict) -> list[dict]:
    if target in ("DIRECT", "REJECT"):
        return [{"name": target, "type": target, "detail": "Direct via Docker host" if target == "DIRECT" else "Connection dropped"}]

    # Fetch live proxy states from Mihomo Clash API (for current `now` selections)
    live_proxies: dict = {}
    try:
        req = urllib.request.Request("http://127.0.0.1:9090/proxies", headers=_clash_headers())
        with urllib.request.urlopen(req, timeout=3) as resp:
            live_proxies = (json.loads(resp.read().decode("utf-8", errors="replace"))).get("proxies") or {}
    except Exception:
        pass

    cfg_proxies = {p.get("name"): p for p in (cfg.get("proxies") or []) if isinstance(p, dict)}
    cfg_groups = {g.get("name"): g for g in (cfg.get("proxy-groups") or []) if isinstance(g, dict)}

    chain: list[dict] = []
    visited: set[str] = set()
    cur = target
    while cur and cur not in visited and len(chain) < 12:
        visited.add(cur)
        if cur in ("DIRECT", "REJECT"):
            chain.append({"name": cur, "type": cur, "detail": "Direct" if cur == "DIRECT" else "Dropped"})
            break

        live = live_proxies.get(cur) or {}
        if cur in cfg_groups or live.get("now"):
            g = cfg_groups.get(cur) or {}
            nxt = live.get("now") or ((g.get("proxies") or [None])[0])
            chain.append({
                "name": cur,
                "type": live.get("type") or g.get("type") or "group",
                "detail": f"selected → {nxt}" if nxt else "proxy group",
            })
            cur = nxt
            continue

        p = cfg_proxies.get(cur) or {}
        ptype = live.get("type") or p.get("type") or "proxy"
        srv = f"{p.get('server')}:{p.get('port')}" if p.get("server") else ""
        dialer = p.get("dialer-proxy") or ""
        detail = srv + (f" (dialer-proxy → {dialer})" if dialer else "")
        chain.append({"name": cur, "type": ptype, "detail": detail.strip() or ptype})
        if dialer:
            cur = dialer
        else:
            break
    return chain


def _run_rule_test(body: dict) -> tuple[int, dict]:
    raw_target = str(body.get("target", "")).strip()
    network = str(body.get("network", "tcp")).strip().lower()
    if network not in ("tcp", "udp"):
        network = "tcp"
    port = int(body.get("port") or 443)

    if not raw_target:
        return 400, {"ok": False, "error": "Please enter a domain, URL, or IP address"}

    # Normalize URL / host:port
    host = raw_target
    if "://" in host:
        u = urlparse(host)
        host = u.hostname or host
        if u.port:
            port = u.port
        elif u.scheme == "http" and not body.get("port"):
            port = 80
    elif ":" in host and host.count(":") == 1:
        h_part, p_part = host.rsplit(":", 1)
        if p_part.isdigit():
            host = h_part
            port = int(p_part)
    host = host.strip().strip("/")

    is_ip = False
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False

    domain = "" if is_ip else host.lower()
    if not CONFIG_PATH.is_file():
        return 500, {"ok": False, "error": "Active /etc/mihomo/config.yaml not found"}
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    dns_cfg = cfg.get("dns") or {}

    # 1. DNS trace
    dns_info: dict = {
        "needed": not is_ip,
        "servers": [],
        "source": "ip-literal" if is_ip else "nameserver",
        "fake_ip_filtered": False,
        "resolved_ips": [host] if is_ip else [],
        "tun_resolved_ip": host if is_ip else None,
        "fake_ip_returned": False,
        "dns_error": None,
    }

    if not is_ip:
        # Check fake-ip-filter
        for pat in dns_cfg.get("fake-ip-filter") or []:
            if _domain_matches_pattern(domain, str(pat)):
                dns_info["fake_ip_filtered"] = True
                break

        # Check nameserver-policy
        policy = dns_cfg.get("nameserver-policy") or {}
        matched_policy = None
        for pat, srv in policy.items():
            if _domain_matches_pattern(domain, str(pat)):
                matched_policy = (str(pat), srv if isinstance(srv, list) else [str(srv)])
                break

        if matched_policy:
            dns_info["source"] = f"nameserver-policy ({matched_policy[0]})"
            dns_info["servers"] = matched_policy[1]
        else:
            dns_info["source"] = "nameserver (default)"
            dns_info["servers"] = list(dns_cfg.get("nameserver") or [])

        # Live DNS query via Mihomo's /dns/query API
        q_url = f"http://127.0.0.1:9090/dns/query?name={urllib.parse.quote(domain)}&type=A"
        q_res = _http_probe(q_url, headers=_clash_headers())
        if q_res.get("ok") and q_res.get("body"):
            try:
                q_json = json.loads(q_res["body"])
                answers = [a.get("data") for a in (q_json.get("Answer") or []) if a.get("type") == 1 and a.get("data")]
                dns_info["resolved_ips"] = answers
                if not answers:
                    dns_info["dns_error"] = f"No A record (RCODE={q_json.get('Status')})"
            except Exception as exc:
                dns_info["dns_error"] = str(exc)
        else:
            dns_info["dns_error"] = q_res.get("error") or f"Clash DNS API HTTP {q_res.get('http_code')}"

        # Container OS / TUN view (shows FakeIP if enhanced-mode=fake-ip)
        try:
            infos = socket.getaddrinfo(domain, port, socket.AF_INET)
            if infos:
                tun_ip = infos[0][4][0]
                dns_info["tun_resolved_ip"] = tun_ip
                dns_info["fake_ip_returned"] = tun_ip.startswith("198.18.")
        except OSError:
            pass

    # 2. Evaluate rules in exact order
    # Reconstruct source labels (auto / custom / locked)
    user_rules_set = set(_parse_custom_items(_read_rules_text()).get("rules") or [])
    all_rules = cfg.get("rules") or []
    candidate_ips = list(dns_info["resolved_ips"])

    matched = None
    notes: list[str] = []
    for idx, raw_rule in enumerate(all_rules, start=1):
        if not isinstance(raw_rule, str):
            continue
        r = raw_rule.strip()
        if not r:
            continue
        is_final = r.upper().startswith("MATCH,")
        source = "locked" if is_final else ("custom" if r in user_rules_set else "auto")

        if is_final:
            target_out = r.split(",", 1)[1].strip()
            matched = {"index": idx, "rule": r, "source": source, "target": target_out, "reason": "Final fallback rule (MATCH)"}
            break

        if r.upper().startswith("AND,"):
            # Format: AND,((...),(...)),TARGET
            last_comma = r.rfind(",")
            expr = r[4:last_comma]
            target_out = r[last_comma + 1:].strip()
            ok, reason = _eval_compound_and(expr, domain, candidate_ips, port, network)
            if ok:
                matched = {"index": idx, "rule": r, "source": source, "target": target_out, "reason": reason}
                break
            continue

        parts = [p.strip() for p in r.split(",")]
        if len(parts) < 3:
            continue
        rtype, payload, target_out = parts[0], parts[1], parts[2]
        flags = [f.lower() for f in parts[3:]]

        if rtype.upper() in ("IP-CIDR", "IP-CIDR6") and not is_ip and "no-resolve" in flags:
            # no-resolve skips IP-CIDR matching for domain requests unless IP is already known locally
            continue

        if rtype.upper() in ("GEOIP", "GEOSITE", "RULE-SET"):
            notes.append(f"Rule #{idx} ({r}) is evaluated dynamically by Mihomo core (GeoDB/Rule-Set).")
            continue

        ok, reason = _match_single_condition(rtype, payload, domain, candidate_ips, port, network)
        if ok:
            matched = {"index": idx, "rule": r, "source": source, "target": target_out, "reason": reason}
            break

    if not matched:
        matched = {"index": len(all_rules), "rule": "MATCH,DIRECT", "source": "locked", "target": "DIRECT", "reason": "Default"}

    # 3. Trace live outbound proxy chain
    chain = _trace_proxy_chain(matched["target"], cfg)
    return 200, {
        "ok": True,
        "input": {"host": host, "is_ip": is_ip, "port": port, "network": network},
        "dns": dns_info,
        "matched": matched,
        "total_rules": len(all_rules),
        "chain": chain,
        "notes": notes,
    }


def _check_services() -> dict:
    headers = {"Authorization": f"Bearer {CLASH_API_SECRET}"} if CLASH_API_SECRET else {}
    ver = _http_probe("http://127.0.0.1:9090/version", headers=headers)
    core_version = "unknown"
    core_name = "mihomo"
    if ver.get("ok") and ver.get("body"):
        try:
            vjson = json.loads(ver["body"])
            core_version = vjson.get("version", "unknown")
            core_name = "sing-box" if "sing-box" in core_version.lower() else "mihomo"
        except Exception:
            pass

    exit_node = {"present": False}
    ex = _http_probe("http://127.0.0.1:9090/proxies/exitNode", headers=headers)
    if ex.get("ok") and ex.get("body"):
        try:
            ej = json.loads(ex["body"])
            exit_node = {
                "present": True,
                "type": ej.get("type"),
                "alive": ej.get("alive"),
                "now": ej.get("now"),
            }
        except Exception:
            pass

    t3 = _http_probe(f"http://{T3_ISOLATED_IP}:{T3_PORT}/")
    novnc = _http_probe(f"http://{T3_ISOLATED_IP}:{BROWSER_PORT}/vnc.html")
    pf_status = get_port_forwards_status(RULES_PATH)
    return {
        "core": core_name,
        "version": core_version,
        "exit_node": exit_node,
        "clash_api": {"ok": ver["ok"], "http_code": ver.get("http_code")},
        "t3code": {"ok": t3["ok"], "http_code": t3.get("http_code")},
        "browser_vnc": {"ok": novnc["ok"], "http_code": novnc.get("http_code")},
        "gateway_firewall": {
            "ok": pf_status.get("ok", False),
            "firewall_drop": pf_status.get("firewall_drop", False),
            "tun_route_rule": pf_status.get("tun_route_rule", False),
        },
    }


def _save_port_forwards_list(items: list[dict], message: str) -> tuple[int, dict]:
    validated: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for raw in items:
        try:
            entry = validate_port_forward(raw)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        key = (entry["protocol"], entry["listen_port"])
        if key in seen:
            return 400, {"ok": False, "error": f"Duplicate listen port {entry['protocol']}/{entry['listen_port']}"}
        seen.add(key)
        validated.append(entry)

    current_text = _read_rules_text()
    try:
        cfg = yaml.safe_load(current_text) or {}
    except Exception as exc:
        return 400, {"ok": False, "error": f"Current rules.yaml has invalid YAML: {exc}"}
    if not isinstance(cfg, dict):
        return 400, {"ok": False, "error": "Current rules.yaml must be a YAML mapping"}

    cfg["port-forwards"] = validated
    candidate_text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    status, payload = _apply_rules(candidate_text, "save", message)
    if status == 200:
        payload["port_forwards"] = get_port_forwards_status(RULES_PATH)
    return status, payload


def _add_port_forward(body: dict) -> tuple[int, dict]:
    items = load_port_forwards(RULES_PATH)
    try:
        entry = validate_port_forward(body)
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    items.append(entry)
    return _save_port_forwards_list(
        items,
        f"Add port forward: {entry['name']} ({entry['protocol']}/{entry['listen_port']} → {entry['target_host']}:{entry['target_port']})",
    )


def _toggle_port_forward(index: int, enabled: bool) -> tuple[int, dict]:
    items = load_port_forwards(RULES_PATH)
    if not (0 <= index < len(items)):
        return 404, {"ok": False, "error": "Port forward index out of range"}
    items[index]["enabled"] = bool(enabled)
    state_word = "Enable" if enabled else "Disable"
    return _save_port_forwards_list(
        items,
        f"{state_word} port forward: {items[index]['name']} ({items[index]['listen_port']})",
    )


def _delete_port_forward(index: int) -> tuple[int, dict]:
    items = load_port_forwards(RULES_PATH)
    if not (0 <= index < len(items)):
        return 404, {"ok": False, "error": "Port forward index out of range"}
    removed = items.pop(index)
    return _save_port_forwards_list(
        items,
        f"Delete port forward: {removed['name']} ({removed['listen_port']})",
    )


def _run_security_checks() -> dict:
    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        f_socks = pool.submit(_check_socks_ip)
        f_tun = pool.submit(_check_tun_ip)
        f_geo = pool.submit(_check_geo)
        f_dns = pool.submit(_check_dns)
        f_ipv6 = pool.submit(_check_ipv6)
        f_tz = pool.submit(_check_timezone)
        f_svc = pool.submit(_check_services)

        socks = f_socks.result()
        tun = f_tun.result()
        geo = f_geo.result()
        dns = f_dns.result()
        ipv6 = f_ipv6.result()
        tz = f_tz.result()
        svc = f_svc.result()

    ip_match = bool(socks["ok"] and tun["ok"] and socks["ip"] == tun["ip"])
    tz_matches_exit = None
    if geo.get("ok") and geo.get("exit_timezone") and tz.get("tz_env") not in ("", "unset"):
        tz_matches_exit = geo["exit_timezone"] == tz["tz_env"]

    critical_ok = all([ip_match, dns["ok"], ipv6["ok"], tz["ok"], svc["clash_api"]["ok"]])
    return {
        "ok": critical_ok,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ip_match": ip_match,
        "socks5": socks,
        "tun": tun,
        "geo": geo,
        "dns": dns,
        "ipv6": ipv6,
        "timezone": {**tz, "matches_exit_ip": tz_matches_exit},
        "services": svc,
    }


HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mihomo Rules & History Panel</title>
<style>
  :root {
    --bg: #0f1117; --surface: #181b23; --surface2: #202430; --border: #2c3242;
    --text: #e6e9f0; --muted: #8b93a7; --accent: #5b8cff; --accent-hover: #749eff;
    --ok: #34d399; --err: #f87171; --warn: #fbbf24;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
    padding: 14px 20px; background: var(--surface); border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 600; font-size: 16px; }
  .pill { font-size: 12px; padding: 3px 9px; border-radius: 999px; background: var(--surface2); border: 1px solid var(--border); color: var(--muted); }
  .pill.lock { color: var(--ok); border-color: rgba(52,211,153,.35); }
  .pill.warn { color: var(--warn); border-color: rgba(251,191,36,.35); }
  a.btn, button {
    display: inline-flex; align-items: center; gap: 6px; padding: 7px 13px; border-radius: 7px;
    font-size: 13px; font-weight: 500; cursor: pointer; text-decoration: none; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); transition: .15s;
  }
  button:hover, a.btn:hover { border-color: var(--accent); }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { background: var(--accent-hover); }
  button.danger { border-color: rgba(248,113,113,.4); color: var(--err); }
  button.danger:hover { background: rgba(248,113,113,.12); }
  button:disabled { opacity: .5; cursor: not-allowed; }
  main { max-width: 1120px; margin: 18px auto; padding: 0 18px 40px; }
  .tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 14px; border-bottom: 1px solid var(--border); padding-bottom: 10px; }
  .tab { padding: 7px 13px; border-radius: 8px; background: transparent; border: 1px solid transparent; color: var(--muted); font-size: 13px; }
  .tab.active { background: var(--surface); border-color: var(--border); color: var(--text); }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 14px; }
  .quick-add { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  select, input[type="text"] {
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 7px; padding: 7px 10px; font-size: 13px;
  }
  input[type="text"].grow { flex: 1; min-width: 200px; }
  textarea#editor {
    width: 100%; min-height: 420px; resize: vertical; padding: 14px; border-radius: 8px;
    background: #0b0d12; color: #dbe2f0; border: 1px solid var(--border);
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 13px; line-height: 1.55;
    tab-size: 2;
  }
  .toolbar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 12px; }
  .status { display: none; margin-top: 12px; padding: 11px 14px; border-radius: 8px; font-size: 13px; white-space: pre-wrap; font-family: ui-monospace, monospace; }
  .status.ok { display: block; background: rgba(52,211,153,.1); border: 1px solid rgba(52,211,153,.35); color: var(--ok); }
  .status.err { display: block; background: rgba(248,113,113,.1); border: 1px solid rgba(248,113,113,.4); color: var(--err); }
  .hist-item {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    padding: 11px 12px; border-bottom: 1px solid var(--border);
  }
  .hist-item:last-child { border-bottom: none; }
  .badge { font-size: 11px; padding: 2px 7px; border-radius: 5px; text-transform: uppercase; font-weight: 600; }
  .badge.save { background: rgba(91,140,255,.18); color: #93b4ff; }
  .badge.rollback { background: rgba(251,191,36,.18); color: var(--warn); }
  .badge.initial { background: rgba(52,211,153,.16); color: var(--ok); }
  .badge.external { background: rgba(139,147,167,.2); color: var(--muted); }
  .meta-line { font-size: 12px; color: var(--muted); margin-top: 3px; }
  pre.diff {
    background: #0b0d12; border: 1px solid var(--border); border-radius: 8px; padding: 12px;
    overflow-x: auto; font-size: 12px; line-height: 1.5; max-height: 380px; margin-top: 10px;
  }
  .diff-add { color: #34d399; }
  .diff-del { color: #f87171; }
  .diff-hdr { color: #93b4ff; }
  .hidden { display: none; }
  .chk-banner {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    padding: 13px 16px; border-radius: 10px; margin-bottom: 14px; font-size: 13px; font-weight: 600;
  }
  .chk-banner.pass { background: rgba(52,211,153,.12); border: 1px solid rgba(52,211,153,.38); color: var(--ok); }
  .chk-banner.fail { background: rgba(248,113,113,.12); border: 1px solid rgba(248,113,113,.4); color: var(--err); }
  .chk-banner.loading { background: rgba(91,140,255,.12); border: 1px solid rgba(91,140,255,.38); color: #93b4ff; }
  .chk-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 12px; }
  .chk-card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .chk-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
  .chk-badge { padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }
  .chk-badge.ok { background: rgba(52,211,153,.16); color: var(--ok); }
  .chk-badge.warn { background: rgba(251,191,36,.16); color: var(--warn); }
  .chk-badge.err { background: rgba(248,113,113,.16); color: var(--err); }
  .chk-val { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 14px; font-weight: 600; color: var(--text); word-break: break-all; }
  .chk-sub { margin-top: 6px; font-size: 12px; color: var(--muted); line-height: 1.5; }
  .chk-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 4px; }
  .chk-pill { padding: 3px 9px; border-radius: 6px; font-size: 11px; font-weight: 600; background: var(--bg); border: 1px solid var(--border); }
  .chk-pill.ok { border-color: rgba(52,211,153,.45); color: var(--ok); }
  .chk-pill.err { border-color: rgba(248,113,113,.45); color: var(--err); }
  .rule-table { width: 100%; border-collapse: collapse; font-size: 13px; }
  .rule-table th, .rule-table td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  .rule-table th { font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
  .rule-table code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }
  .badge.auto { background: rgba(139,147,167,.2); color: var(--muted); }
  .badge.custom { background: rgba(91,140,255,.18); color: #93b4ff; }
  .badge.locked { background: rgba(52,211,153,.16); color: var(--ok); }
  textarea.small-ta {
    width: 100%; min-height: 92px; resize: vertical; padding: 10px 12px; border-radius: 7px;
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; line-height: 1.45;
  }
  .form-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
  pre.cfg-view {
    background: #0b0d12; border: 1px solid var(--border); border-radius: 8px; padding: 12px;
    overflow: auto; font-size: 12px; line-height: 1.5; max-height: 460px; color: #dbe2f0;
  }
  .mon-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; margin-bottom: 14px; }
  .mon-stat { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }
  .mon-stat .lbl { font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
  .mon-stat .num { font-size: 18px; font-weight: 700; margin-top: 4px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .mon-stat .sub { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
  .log-box {
    background: #0b0d12; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px;
    height: 360px; overflow-y: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; line-height: 1.55;
  }
  .log-line { white-space: pre-wrap; word-break: break-all; padding: 1px 0; border-bottom: 1px solid rgba(44,50,66,.35); }
  .log-line .ts { color: #64748b; margin-right: 6px; }
  .log-line .lvl { display: inline-block; min-width: 54px; font-weight: 700; text-transform: uppercase; margin-right: 6px; }
  .log-line.debug .lvl { color: #94a3b8; }
  .log-line.info .lvl { color: #60a5fa; }
  .log-line.warning .lvl { color: var(--warn); }
  .log-line.error .lvl { color: var(--err); }
  .seg-tabs { display: inline-flex; gap: 4px; background: var(--bg); padding: 4px; border-radius: 8px; border: 1px solid var(--border); margin-bottom: 12px; }
  .seg-btn { padding: 6px 12px; border-radius: 6px; border: none; background: transparent; color: var(--muted); font-size: 12.5px; font-weight: 600; cursor: pointer; }
  .seg-btn.active { background: var(--surface2); color: var(--text); }
  .rule-row {
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 9px 11px;
    border-bottom: 1px solid var(--border); background: var(--surface); transition: background .12s;
  }
  .rule-row:last-child { border-bottom: none; }
  .rule-row.dragging { opacity: .45; }
  .rule-row.drag-over { border-top: 2px solid var(--accent); background: rgba(91,140,255,.08); }
  .drag-handle { cursor: grab; color: var(--muted); font-size: 15px; user-select: none; padding: 0 4px; }
  .rule-idx { min-width: 26px; font-size: 12px; color: var(--muted); font-family: ui-monospace, monospace; }
  .rule-code { flex: 1; min-width: 220px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; word-break: break-all; }
  .icon-btn { padding: 4px 8px; font-size: 12px; border-radius: 6px; }
  .rule-static-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 8px 12px; border-radius: 7px; font-size: 12px; margin-bottom: 8px;
    background: var(--bg); border: 1px dashed var(--border); color: var(--muted);
  }
  .rule-static-bar.locked { margin-top: 8px; margin-bottom: 0; border-color: rgba(52,211,153,.35); color: var(--ok); }
  .modal-bg {
    position: fixed; inset: 0; z-index: 9999; background: rgba(5,7,12,.75); backdrop-filter: blur(4px);
    display: none; align-items: center; justify-content: center; padding: 16px;
  }
  .modal-bg.open { display: flex; }
  .modal-box {
    width: 100%; max-width: 640px; max-height: 88vh; overflow: auto;
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 18px;
    box-shadow: 0 20px 50px rgba(0,0,0,.55);
  }
  .trace-steps { display: flex; flex-direction: column; gap: 12px; }
  .trace-step {
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px;
    border-left: 3px solid var(--accent);
  }
  .trace-step.ok { border-left-color: var(--ok); }
  .trace-step.warn { border-left-color: var(--warn); }
  .trace-step.err { border-left-color: var(--err); }
  .trace-hops { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 8px; }
  .trace-hop {
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 7px 11px;
    font-size: 12.5px;
  }
  .trace-hop strong { display: block; color: var(--text); font-family: ui-monospace, monospace; }
  .trace-hop small { color: var(--muted); font-size: 11px; }
  .trace-arrow { color: var(--muted); font-weight: 700; }
  .chip-btn { padding: 3px 9px; font-size: 11.5px; border-radius: 999px; background: var(--bg); }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>Mihomo Rules &amp; History</span>
    <span id="chainPill" class="pill">Loading…</span>
    <span id="finalPill" class="pill lock">MATCH</span>
  </div>
  <div style="display:flex;gap:8px;align-items:center;">
    <button class="primary" onclick="openAndRunCheck()">🛡️ Security Check</button>
    <a id="zashboardLink" class="btn" href="#" target="_blank" rel="noopener">Open Zashboard ↗</a>
    <button onclick="loadState()">↻ Refresh</button>
  </div>
</header>

<main>
  <div class="tabs">
    <button class="tab active" id="tabBtnEditor" onclick="switchTab('editor')">🔀 Rules &amp; Routing (<span id="activeRuleCount">0</span>)</button>
    <button class="tab" id="tabBtnProxies" onclick="switchTab('proxies')">🔌 Proxies &amp; Subs</button>
    <button class="tab" id="tabBtnPortFwd" onclick="switchTab('portfwd')">🚪 Port Forwarding</button>
    <button class="tab" id="tabBtnTest" onclick="switchTab('test')">🔍 Rule Test</button>
    <button class="tab" id="tabBtnMonitor" onclick="switchTab('monitor')">📊 Monitoring &amp; Logs</button>
    <button class="tab" id="tabBtnHistory" onclick="switchTab('history')">🕘 History (<span id="histCount">0</span>)</button>
    <button class="tab" id="tabBtnCheck" onclick="switchTab('check')">🛡️ Security</button>
  </div>

  <section id="panelEditor">
    <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">
      <div class="seg-tabs">
        <button class="seg-btn active" id="segVisualRules" onclick="setRulesView('visual')">🎛️ Visual Rules</button>
        <button class="seg-btn" id="segRawYaml" onclick="setRulesView('raw')">📄 Raw rules.yaml</button>
        <button class="seg-btn" id="segEffectiveCfg" onclick="setRulesView('effective')">📋 Effective Config</button>
      </div>
      <span id="rulesDirtyBadge" class="pill warn hidden">Unsaved changes</span>
    </div>

    <div id="rulesVisualView">
      <div class="card">
        <div style="font-weight:600;font-size:13px;margin-bottom:8px;">➕ Add Routing Rule</div>
        <div class="quick-add">
          <select id="qType">
            <option value="DOMAIN-SUFFIX">DOMAIN-SUFFIX</option>
            <option value="DOMAIN">DOMAIN</option>
            <option value="DOMAIN-KEYWORD">DOMAIN-KEYWORD</option>
            <option value="IP-CIDR">IP-CIDR</option>
            <option value="IP-CIDR6">IP-CIDR6</option>
            <option value="GEOIP">GEOIP</option>
            <option value="GEOSITE">GEOSITE</option>
            <option value="RULE-SET">RULE-SET</option>
            <option value="DST-PORT">DST-PORT</option>
            <option value="NETWORK">NETWORK</option>
          </select>
          <input id="qValue" type="text" class="grow" placeholder="e.g. example.com, site2.ir or 198.51.100.0/24">
          <select id="qTarget"></select>
          <select id="qPos" title="Insert position">
            <option value="top">Insert at Top</option>
            <option value="bottom">Insert at Bottom</option>
          </select>
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:4px;">
            <input id="qNoResolve" type="checkbox"> no-resolve
          </label>
          <button class="primary" onclick="visualAddRule()">+ Add Rule</button>
        </div>
      </div>

      <div class="card">
        <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px;">
          <div>
            <strong>Active Routing Rules (Top = Highest Priority)</strong>
            <div class="meta-line">Manage system/<code>.env</code> auto rules, drag or reorder custom rules, edit inline, then click <b>Save &amp; Apply</b>.</div>
          </div>
          <div style="display:flex;gap:8px;">
            <button onclick="resetVisualRules()">↺ Reset</button>
            <button id="btnSaveVisualRules" class="primary" onclick="saveVisualRules()">💾 Save &amp; Apply (Live Reload)</button>
          </div>
        </div>

        <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:0 0 6px 2px;">System &amp; .env Auto Rules (Toggleable / Convertible to Custom)</div>
        <div id="autoRulesList" style="border:1px solid var(--border);border-radius:8px;overflow:hidden;margin-bottom:12px;"></div>

        <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:0 0 6px 2px;">Custom Routing Rules (<code>rules.yaml</code>)</div>
        <div id="visualRulesList" style="border:1px solid var(--border);border-radius:8px;overflow:hidden;"></div>

        <div class="rule-static-bar locked">
          <span id="visualLockedFinal">🔒 <b>Final Fail-Closed Rule:</b> <code>MATCH,exitNode</code></span>
          <span class="badge locked">LOCKED</span>
        </div>

        <div id="visualRulesStatus" class="status"></div>
      </div>
    </div>

    <div id="rulesRawView" class="hidden">
      <div class="card">
        <textarea id="editor" spellcheck="false"></textarea>
        <div class="toolbar">
          <input id="commitMsg" type="text" class="grow" placeholder="Optional change note (for History)…">
          <button id="btnValidate" onclick="validateOnly()">Validate (mihomo -t)</button>
          <button id="btnSave" class="primary" onclick="saveAndApply()">Save &amp; Apply (Live Reload)</button>
        </div>
        <div id="statusBox" class="status"></div>
      </div>
    </div>

    <div id="rulesEffectiveView" class="hidden">
      <div class="card">
        <div style="font-weight:600;margin-bottom:8px;">Active DNS, Proxy Groups &amp; Proxies</div>
        <div id="activeProxiesSummary" style="font-size:13px;color:var(--muted);">Loading…</div>
      </div>
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <strong>Rendered Active <code>/etc/mihomo/config.yaml</code> (Secrets Redacted)</strong>
          <button onclick="loadEffectiveConfig()">↻ Reload YAML</button>
        </div>
        <pre id="effectiveConfigPre" class="cfg-view">Loading…</pre>
      </div>
    </div>
  </section>

  <section id="panelTest" class="hidden">
    <div class="card">
      <div style="font-weight:600;margin-bottom:6px;">🔍 Route &amp; DNS Trace (Rule Test)</div>
      <div class="meta-line" style="margin-bottom:10px;">Enter any domain, URL, or IP to trace: which DNS server handles it, what IP it resolves to, which rule matches it, and which proxy chain it exits through.</div>
      <div class="form-row">
        <input id="rtTarget" type="text" class="grow" placeholder="e.g. github.com, https://api.ipify.org, 192.168.1.5, host.docker.internal" onkeydown="if(event.key==='Enter')runRuleTest()">
        <input id="rtPort" type="text" style="width:90px;" value="443" placeholder="Port">
        <select id="rtNet">
          <option value="tcp" selected>TCP</option>
          <option value="udp">UDP</option>
        </select>
        <button id="btnRunRuleTest" class="primary" onclick="runRuleTest()">🔍 Trace Route</button>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;font-size:12px;color:var(--muted);">
        <span>Quick tests:</span>
        <button class="chip-btn" onclick="quickRuleTest('github.com',443,'tcp')">github.com:443 (TCP)</button>
        <button class="chip-btn" onclick="quickRuleTest('google.com',443,'udp')">google.com:443 (QUIC/UDP)</button>
        <button class="chip-btn" onclick="quickRuleTest('host.docker.internal',3000,'tcp')">host.docker.internal</button>
        <button class="chip-btn" onclick="quickRuleTest('1.1.1.1',443,'tcp')">1.1.1.1 (IP)</button>
      </div>
    </div>
    <div id="ruleTestResult"></div>
  </section>

  <section id="panelProxies" class="hidden">
    <div class="card">
      <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:4px;">
        <div class="seg-tabs" style="margin-bottom:0;">
          <button class="seg-btn active" id="segAddUri" onclick="setAddProxyMode('uri')">🔗 Add Proxy Link (URI)</button>
          <button class="seg-btn" id="segAddSub" onclick="setAddProxyMode('sub')">🌐 Add Subscription URL</button>
        </div>
        <span class="meta-line">Validated with <code>mihomo -t</code> &amp; live-reloaded</span>
      </div>

      <div id="addUriPane" style="margin-top:12px;">
        <div class="form-row">
          <input id="impUriName" type="text" class="grow" placeholder="Optional custom name / group name (e.g. split-iran)">
        </div>
        <textarea id="impUriText" class="small-ta" spellcheck="false" placeholder="Paste one or more share links (vless://, vmess://, trojan://, ss://, socks5://, ssh://) or base64"></textarea>
        <div class="toolbar">
          <button id="btnImpUri" class="primary" onclick="importProxyUri()">+ Import Link(s) &amp; Apply</button>
        </div>
        <div id="impUriStatus" class="status"></div>
      </div>

      <div id="addSubPane" class="hidden" style="margin-top:12px;">
        <div class="form-row">
          <input id="impSubName" type="text" style="min-width:170px;" placeholder="Name (e.g. my-sub)">
          <input id="impSubUrl" type="text" class="grow" placeholder="https://sub.example.com/...">
          <select id="impSubMode">
            <option value="sub-convert">Import &amp; Convert Now (Xray JSON / Clash / URI)</option>
            <option value="sub-provider">Live Clash proxy-provider (Auto-refresh)</option>
          </select>
        </div>
        <div class="toolbar">
          <button id="btnImpSub" class="primary" onclick="importSubscription()">+ Add Subscription &amp; Apply</button>
        </div>
        <div id="impSubStatus" class="status"></div>
      </div>
    </div>

    <div class="card">
      <div class="form-row" style="justify-content:space-between;">
        <strong>Custom Proxies, Groups &amp; Subscriptions (Editable)</strong>
        <div style="display:flex;gap:8px;align-items:center;">
          <input id="proxySearch" type="text" placeholder="Filter by name, type, host…" oninput="renderCustomItems((currentState && currentState.custom_items) || {})">
          <button id="btnTestAllCustom" onclick="testAllCustomProxies()">⚡ Test All</button>
        </div>
      </div>
      <div id="customItemsList" style="color:var(--muted);font-size:13px;">Loading…</div>
    </div>

    <div class="card">
      <div style="font-weight:600;margin-bottom:8px;">Built-in Nodes from <code>.env</code> (Read-Only)</div>
      <div id="builtinProxiesList" style="font-size:13px;color:var(--muted);">Loading…</div>
    </div>
  </section>

  <section id="panelHistory" class="hidden">
    <div class="card">
      <div id="historyList">Loading history…</div>
    </div>
    <div id="diffCard" class="card hidden">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong id="diffTitle">Diff</strong>
        <button onclick="document.getElementById('diffCard').classList.add('hidden')">Close</button>
      </div>
      <pre id="diffBody" class="diff"></pre>
    </div>
  </section>

  <section id="panelMonitor" class="hidden">
    <div class="mon-stats">
      <div class="mon-stat">
        <div class="lbl">Active Connections</div>
        <div class="num" id="monConnCount">0</div>
        <div class="sub" id="monStreamState">Disconnected</div>
      </div>
      <div class="mon-stat">
        <div class="lbl">Download</div>
        <div class="num" id="monDownSpeed">0 B/s</div>
        <div class="sub" id="monDownTotal">Total: 0 B</div>
      </div>
      <div class="mon-stat">
        <div class="lbl">Upload</div>
        <div class="num" id="monUpSpeed">0 B/s</div>
        <div class="sub" id="monUpTotal">Total: 0 B</div>
      </div>
      <div class="mon-stat">
        <div class="lbl">Mihomo Memory</div>
        <div class="num" id="monMem">0 MB</div>
        <div class="sub">Live process RSS</div>
      </div>
    </div>

    <div class="card">
      <div class="form-row" style="justify-content:space-between;">
        <strong>📜 Live Mihomo Logs</strong>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <select id="logLevel" onchange="restartLogStream()">
            <option value="info" selected>info</option>
            <option value="debug">debug</option>
            <option value="warning">warning</option>
            <option value="error">error</option>
          </select>
          <input id="logFilter" type="text" placeholder="Filter logs (domain, IP, rule)…" oninput="renderLogs()">
          <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:4px;">
            <input id="logAutoScroll" type="checkbox" checked> Auto-scroll
          </label>
          <button id="btnLogPause" onclick="toggleLogPause()">⏸ Pause</button>
          <button onclick="clearLogs()">Clear</button>
        </div>
      </div>
      <div id="logBox" class="log-box"><div style="color:var(--muted)">Connecting to Mihomo log stream…</div></div>
    </div>

    <div class="card">
      <div class="form-row" style="justify-content:space-between;">
        <strong>🌐 Requested Domains (DNS) &amp; IPs</strong>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <button id="reqTabAll" class="primary" style="padding:4px 10px;font-size:12px;" onclick="setReqFilterKind('all')">All (<span id="reqCountAll">0</span>)</button>
          <button id="reqTabDns" style="padding:4px 10px;font-size:12px;" onclick="setReqFilterKind('dns')">DNS Domains (<span id="reqCountDns">0</span>)</button>
          <button id="reqTabIp" style="padding:4px 10px;font-size:12px;" onclick="setReqFilterKind('ip')">IPs (<span id="reqCountIp">0</span>)</button>
          <input id="reqFilter" type="text" placeholder="Filter domain, IP, proxy…" oninput="renderRequestedHosts()">
          <button onclick="clearRequestedHistory()">Clear</button>
        </div>
      </div>
      <div id="reqTableWrap" style="overflow-x:auto;max-height:360px;overflow-y:auto;color:var(--muted);font-size:13px;">Collecting requested domains &amp; IPs…</div>
    </div>

    <div class="card">
      <div class="form-row" style="justify-content:space-between;">
        <strong>🔗 Active Connections</strong>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <input id="connFilter" type="text" placeholder="Filter connections…" oninput="renderConnections()">
          <button onclick="pollMonitor()">↻ Refresh</button>
          <button class="danger" onclick="closeConn('')">Close All</button>
        </div>
      </div>
      <div id="connTableWrap" style="overflow-x:auto;color:var(--muted);font-size:13px;">Loading connections…</div>
    </div>
  </section>

  <section id="panelCheck" class="hidden">
    <div class="card" style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;">
      <div>
        <strong>Tunnel, IP, DNS, IPv6 &amp; Timezone Leak Check</strong>
        <div class="meta-line">Runs live checks inside the shared container network namespace (same as <code>t3code</code>)</div>
      </div>
      <button id="btnRunCheck" class="primary" onclick="runSecurityCheck()">↻ Run Check Now</button>
    </div>
    <div id="checkResults">
      <div class="chk-banner loading">Click <b>Run Check Now</b> to verify SOCKS5 IP, TUN routing, DNS, IPv6, Timezone, and local services.</div>
    </div>
  </section>

  <!-- Tab: Port Forwarding (Isolated t3code Gateway) -->
  <section id="panelPortFwd" class="hidden">
    <div class="card">
      <div class="section-head">
        <div>
          <strong>🚪 Port Forwarding (Isolated <code>t3code</code> Gateway)</strong>
          <div class="meta-line">
            <code>t3code</code> runs on an <code>internal: true</code> Docker network with zero direct internet access.
            Only ports enabled below are forwarded from <code>mihomo</code> to <code>t3code</code> via live <code>iptables</code> DNAT.
          </div>
        </div>
        <button onclick="loadPortForwards()">↻ Refresh</button>
      </div>
      <div id="pfGatewayBanner" class="status" style="display:block;margin-bottom:12px;">Loading gateway firewall status…</div>
      <div id="pfList"></div>
      <div id="pfStatus" class="status"></div>
    </div>

    <div class="card">
      <div class="section-head">
        <div>
          <strong>➕ Add Port Forward</strong>
          <div class="meta-line">
            Changes apply immediately via <code>iptables</code> and are saved in <code>rules.yaml</code> (with History &amp; Rollback).
            For custom host ports beyond <code>3773</code> / <code>6080</code>, also publish <code>127.0.0.1:&lt;port&gt;:&lt;port&gt;</code> under <code>mihomo.ports</code> in <code>docker-compose.yaml</code>.
          </div>
        </div>
      </div>
      <div class="form-row">
        <input id="pfName" type="text" placeholder="Name (e.g. Vite Dev Server)" class="grow">
        <input id="pfListenPort" type="number" min="1" max="65535" placeholder="Listen Port (e.g. 5173)" style="width:165px;">
        <input id="pfTargetPort" type="number" min="1" max="65535" placeholder="Target Port (default same)" style="width:185px;">
        <select id="pfProto" style="width:95px;">
          <option value="tcp">TCP</option>
          <option value="udp">UDP</option>
        </select>
        <input id="pfTargetHost" type="text" placeholder="Target IP" style="width:140px;">
        <button class="primary" onclick="addPortForward()">➕ Add &amp; Apply</button>
      </div>
    </div>
  </section>
</main>

<div id="editModal" class="modal-bg" onclick="if(event.target===this)closeEditModal()">
  <div class="modal-box">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong id="editModalTitle">View / Edit Item</strong>
      <button onclick="closeEditModal()">✕</button>
    </div>
    <div id="editProviderNameRow" class="form-row hidden">
      <label style="font-size:12px;color:var(--muted);">Provider Name:</label>
      <input id="editProviderName" type="text" class="grow">
    </div>
    <textarea id="editModalYaml" class="small-ta" style="min-height:260px;" spellcheck="false"></textarea>
    <div class="toolbar">
      <button id="btnSaveModal" class="primary" onclick="saveEditModal()">💾 Save &amp; Apply (Live Reload)</button>
      <button onclick="closeEditModal()">Cancel</button>
    </div>
    <div id="editModalStatus" class="status"></div>
  </div>
</div>

<script>
let currentState = null;

let checkLoadedOnce = false;

const TAB_ROUTES = {
  editor: '/rules',
  proxies: '/proxies',
  portfwd: '/port-forwarding',
  test: '/test',
  monitor: '/monitoring',
  history: '/history',
  check: '/security',
};

const ROUTE_TO_TAB = {
  '/': 'editor',
  '/index.html': 'editor',
  '/rules': 'editor',
  '/proxies': 'proxies',
  '/port-forwarding': 'portfwd',
  '/test': 'test',
  '/monitoring': 'monitor',
  '/history': 'history',
  '/security': 'check',
};

function tabFromLocation() {
  const path = (window.location.pathname || '/').replace(/\/+$/, '') || '/';
  if (ROUTE_TO_TAB[path]) return ROUTE_TO_TAB[path];
  const hash = (window.location.hash || '').replace(/^#\/?/, '').toLowerCase();
  if (TAB_ROUTES[hash]) return hash;
  if (ROUTE_TO_TAB['/' + hash]) return ROUTE_TO_TAB['/' + hash];
  return 'editor';
}

function switchTab(name, updateUrl = true) {
  const tabs = [
    ['editor', 'panelEditor', 'tabBtnEditor'],
    ['proxies', 'panelProxies', 'tabBtnProxies'],
    ['portfwd', 'panelPortFwd', 'tabBtnPortFwd'],
    ['test', 'panelTest', 'tabBtnTest'],
    ['monitor', 'panelMonitor', 'tabBtnMonitor'],
    ['history', 'panelHistory', 'tabBtnHistory'],
    ['check', 'panelCheck', 'tabBtnCheck'],
  ];
  if (!TAB_ROUTES[name]) name = 'editor';
  for (const [key, panelId, btnId] of tabs) {
    document.getElementById(panelId).classList.toggle('hidden', name !== key);
    document.getElementById(btnId).classList.toggle('active', name === key);
  }
  if (updateUrl && window.history && window.history.pushState) {
    const targetPath = TAB_ROUTES[name] || '/';
    if (window.location.pathname !== targetPath) {
      window.history.pushState({ tab: name }, '', targetPath);
    }
  }
  if (name === 'portfwd') {
    loadPortForwards();
  }
  if (name === 'check' && !checkLoadedOnce) {
    runSecurityCheck();
  }
  if (name === 'monitor') {
    startMonitoring();
  } else {
    stopMonitoring();
  }
}

window.addEventListener('popstate', () => {
  switchTab(tabFromLocation(), false);
});

async function loadPortForwards() {
  const banner = document.getElementById('pfGatewayBanner');
  const listEl = document.getElementById('pfList');
  try {
    const res = await fetch('/api/port-forwards', { cache: 'no-store' });
    const data = await res.json();
    const targetInput = document.getElementById('pfTargetHost');
    if (targetInput && !targetInput.value && data.t3_isolated_ip) {
      targetInput.value = data.t3_isolated_ip;
    }
    if (data.ok) {
      banner.className = 'status ok';
      banner.innerHTML = `🛡️ <b>Isolated Gateway Active:</b> <code>${escapeHtml(data.isolated_if || '?')}</code> (${escapeHtml(data.mihomo_isolated_ip || '')}) → <code>tun0</code> only | <code>FORWARD DROP</code> enforced | <code>t3code</code> IP: <code>${escapeHtml(data.t3_isolated_ip || '')}</code>`;
    } else {
      banner.className = 'status err';
      banner.innerHTML = `⚠️ <b>Gateway Firewall Degraded:</b> FORWARD DROP=${data.firewall_drop ? 'OK' : 'MISSING'}, TUN route rule=${data.tun_route_rule ? 'OK' : 'MISSING'}`;
    }
    const items = data.items || [];
    if (!items.length) {
      listEl.innerHTML = '<div class="meta-line">No port forwards configured.</div>';
      return;
    }
    listEl.innerHTML = items.map(it => {
      const enabled = !!it.enabled;
      const reachPill = it.target_reachable === null
        ? '<span class="pill">UDP</span>'
        : (it.target_reachable
            ? '<span class="pill" style="color:#4ade80;border-color:#22c55e55;">● Listening on t3code</span>'
            : '<span class="pill" style="color:#94a3b8;">○ Not listening</span>');
      const statePill = enabled
        ? '<span class="pill" style="color:#4ade80;border-color:#22c55e55;">ON</span>'
        : '<span class="pill" style="color:#f87171;border-color:#ef444455;">OFF</span>';
      const hostHint = it.published_default
        ? `<a href="http://127.0.0.1:${it.listen_port}" target="_blank" style="color:var(--accent);text-decoration:none;">127.0.0.1:${it.listen_port}</a>`
        : `<code>:${it.listen_port}</code> <span class="meta-line">(publish in compose for host)</span>`;
      return `
        <div class="list-row" style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;background:rgba(255,255,255,0.02);">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <strong>${escapeHtml(it.name)}</strong>
              ${statePill}
              <span class="pill">${escapeHtml(it.protocol.toUpperCase())}</span>
              ${reachPill}
            </div>
            <div class="meta-line" style="margin-top:4px;">
              ${hostHint} → <code>${escapeHtml(it.target_host)}:${it.target_port}</code>
            </div>
          </div>
          <div style="display:flex;gap:6px;flex-shrink:0;">
            <button onclick="togglePortForward(${it.index}, ${!enabled})">${enabled ? '⏸ Disable' : '▶ Enable'}</button>
            <button class="danger" onclick="deletePortForward(${it.index}, ${JSON.stringify(it.name)})">🗑</button>
          </div>
        </div>`;
    }).join('');
  } catch (err) {
    banner.className = 'status err';
    banner.textContent = 'Failed to load port forwards: ' + err;
  }
}

async function addPortForward() {
  const name = document.getElementById('pfName').value.trim();
  const listenPort = parseInt(document.getElementById('pfListenPort').value, 10);
  const targetPortRaw = document.getElementById('pfTargetPort').value.trim();
  const targetPort = targetPortRaw ? parseInt(targetPortRaw, 10) : listenPort;
  const protocol = document.getElementById('pfProto').value;
  const targetHost = document.getElementById('pfTargetHost').value.trim();
  if (!listenPort || listenPort < 1 || listenPort > 65535) {
    showBoxStatus('pfStatus', false, 'Please enter a valid Listen Port (1-65535).');
    return;
  }
  const res = await fetch('/api/port-forwards/add', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      name: name || `Port ${listenPort}`,
      listen_port: listenPort,
      target_port: targetPort,
      protocol,
      target_host: targetHost || undefined,
      enabled: true,
    }),
  });
  const data = await res.json();
  if (data.ok) {
    document.getElementById('pfName').value = '';
    document.getElementById('pfListenPort').value = '';
    document.getElementById('pfTargetPort').value = '';
    showBoxStatus('pfStatus', true, `✅ Added & applied live (${protocol.toUpperCase()} ${listenPort} → ${targetPort})`);
    await loadPortForwards();
    await loadState();
  } else {
    showBoxStatus('pfStatus', false, data.error || 'Failed to add port forward');
  }
}

async function togglePortForward(index, enabled) {
  const res = await fetch('/api/port-forwards/toggle', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ index, enabled }),
  });
  const data = await res.json();
  if (data.ok) {
    showBoxStatus('pfStatus', true, `✅ Port forward ${enabled ? 'enabled' : 'disabled'} live`);
    await loadPortForwards();
    await loadState();
  } else {
    showBoxStatus('pfStatus', false, data.error || 'Failed to toggle port forward');
  }
}

async function deletePortForward(index, name) {
  if (!confirm(`Delete port forward "${name}"?`)) return;
  const res = await fetch('/api/port-forwards/delete', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ index }),
  });
  const data = await res.json();
  if (data.ok) {
    showBoxStatus('pfStatus', true, `🗑 Deleted port forward "${name}"`);
    await loadPortForwards();
    await loadState();
  } else {
    showBoxStatus('pfStatus', false, data.error || 'Failed to delete port forward');
  }
}

function openAndRunCheck() {
  checkLoadedOnce = true;
  switchTab('check');
  runSecurityCheck();
}

function chkCard(title, state, badgeText, mainHtml, subHtml) {
  return `
    <div class="chk-card">
      <div class="chk-head">
        <span>${escapeHtml(title)}</span>
        <span class="chk-badge ${state}">${escapeHtml(badgeText)}</span>
      </div>
      <div class="chk-val">${mainHtml}</div>
      ${subHtml ? `<div class="chk-sub">${subHtml}</div>` : ''}
    </div>`;
}

async function runSecurityCheck() {
  checkLoadedOnce = true;
  const btn = document.getElementById('btnRunCheck');
  const box = document.getElementById('checkResults');
  btn.disabled = true;
  box.innerHTML = '<div class="chk-banner loading"><span>⏳ Running live IP, TUN, DNS, IPv6, Timezone &amp; service checks…</span></div>';
  try {
    const res = await fetch('/api/check', { cache: 'no-store' });
    const d = await res.json();
    const banner = `
      <div class="chk-banner ${d.ok ? 'pass' : 'fail'}">
        <span>${d.ok ? '✅ All security &amp; tunnel checks passed (zero leaks detected)' : '⚠️ One or more checks need attention'}</span>
        <span>${escapeHtml(String(d.duration_ms || 0))} ms · ${escapeHtml(d.timestamp || '')}</span>
      </div>`;

    const svc = d.services || {};
    const geo = d.geo || {};
    const dns = d.dns || {};
    const ipv6 = d.ipv6 || {};
    const tz = d.timezone || {};

    const exitInfo = svc.exit_node && svc.exit_node.present
      ? `exitNode: ${escapeHtml(svc.exit_node.type || 'active')}${svc.exit_node.now ? ' → ' + escapeHtml(svc.exit_node.now) : ''}${svc.exit_node.alive === false ? ' (offline)' : ''}`
      : 'exitNode: disabled';

    const geoLine = geo.ok
      ? escapeHtml([geo.country, geo.city, geo.isp].filter(Boolean).join(' • '))
      : 'Geo lookup unavailable';

    const coreCard = chkCard(
      'Proxy Core & Exit Node',
      svc.clash_api && svc.clash_api.ok ? 'ok' : 'err',
      svc.core || 'mihomo',
      escapeHtml(svc.version || 'unknown'),
      exitInfo
    );

    const ipCard = chkCard(
      'Exit IP (TUN vs SOCKS5)',
      d.ip_match ? 'ok' : 'err',
      d.ip_match ? 'MATCH' : 'MISMATCH',
      escapeHtml((d.tun && d.tun.ip) || 'Failed'),
      `SOCKS5: ${escapeHtml((d.socks5 && d.socks5.ip) || (d.socks5 && d.socks5.error) || 'Failed')}<br>${geoLine}`
    );

    const dnsCard = chkCard(
      'DNS & Hijack',
      dns.ok ? 'ok' : 'err',
      dns.ok ? (dns.fake_ip_active ? 'FAKE-IP' : 'TUNNELED') : 'LEAK / FAIL',
      escapeHtml((dns.nameservers || []).join(', ') || 'none'),
      `tun0: ${dns.tun0 ? 'up' : 'down'} · ${escapeHtml(dns.sample_domain || 'example.com')} → ${escapeHtml(dns.sample_resolved_ip || dns.error || 'failed')}${dns.uses_docker_dns ? '<br>⚠️ 127.0.0.11 detected!' : ''}`
    );

    const ipv6Card = chkCard(
      'IPv6 Leak Protection',
      ipv6.ok ? 'ok' : 'warn',
      ipv6.ok ? 'DISABLED' : 'ENABLED',
      ipv6.ok ? 'disable_ipv6 = 1' : `disable_ipv6 = ${escapeHtml(String(ipv6.sysctl_value))}`,
      ipv6.ok ? 'IPv6 is fully disabled in container network namespace' : 'IPv6 is enabled; verify no IPv6 leak'
    );

    const tzState = !tz.ok ? 'err' : tz.matches_exit_ip === false ? 'warn' : 'ok';
    const tzBadge = !tz.ok ? 'ERROR' : tz.matches_exit_ip === true ? 'MATCHES EXIT' : tz.matches_exit_ip === false ? 'DIFFERS' : 'SET';
    const tzCard = chkCard(
      'Timezone (TZ)',
      tzState,
      tzBadge,
      escapeHtml(tz.tz_env || 'unset'),
      `${escapeHtml(tz.local_time || '')}${geo.exit_timezone ? `<br>Exit IP TZ: ${escapeHtml(geo.exit_timezone)} (${escapeHtml(geo.exit_utc || '')})` : ''}`
    );

    const pills = [
      ['Clash API', svc.clash_api],
      ['T3 Code', svc.t3code],
      ['Browser noVNC', svc.browser_vnc],
    ].map(([label, item]) => {
      const ok = item && item.ok;
      const code = item && item.http_code ? ` (${item.http_code})` : '';
      return `<span class="chk-pill ${ok ? 'ok' : 'err'}">${ok ? '● ' : '○ '}${escapeHtml(label)}${escapeHtml(code)}</span>`;
    }).join('');

    const allSvcOk = svc.clash_api && svc.clash_api.ok && svc.t3code && svc.t3code.ok && svc.browser_vnc && svc.browser_vnc.ok;
    const svcCard = chkCard(
      'Local Services',
      allSvcOk ? 'ok' : 'warn',
      allSvcOk ? 'ALL UP' : 'CHECK',
      `<div class="chk-pills">${pills}</div>`,
      'Shared container loopback endpoints'
    );

    box.innerHTML = banner + `<div class="chk-grid">${coreCard}${ipCard}${dnsCard}${ipv6Card}${tzCard}${svcCard}</div>`;
  } catch (err) {
    box.innerHTML = `<div class="chk-banner fail"><span>❌ Check failed: ${escapeHtml(err.message || String(err))}</span></div>`;
  } finally {
    btn.disabled = false;
  }
}

function showStatus(ok, text) {
  const box = document.getElementById('statusBox');
  box.className = 'status ' + (ok ? 'ok' : 'err');
  box.textContent = text;
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function loadState() {
  const res = await fetch('/api/state');
  const data = await res.json();
  currentState = data;
  document.getElementById('editor').value = data.rules_yaml || '';
  document.getElementById('zashboardLink').href = data.zashboard_url || '#';
  const meta = data.meta || {};
  document.getElementById('chainPill').textContent = meta.chain || 'Mihomo';
  const finalPill = document.getElementById('finalPill');
  finalPill.textContent = 'FINAL: MATCH,' + (meta.final || 'exitNode');
  finalPill.className = 'pill ' + (meta.exit_enabled ? 'lock' : 'warn');

  const qTarget = document.getElementById('qTarget');
  const targets = meta.available_targets || ['exitNode', 'UPSTREAM', 'DIRECT', 'REJECT'];
  qTarget.innerHTML = targets.map(t => `<option value="${escapeHtml(t)}">${escapeHtml(t)}</option>`).join('');
  document.getElementById('visualLockedFinal').innerHTML = `🔒 <b>Final Fail-Closed Rule:</b> <code>MATCH,${escapeHtml(meta.final || 'exitNode')}</code>`;

  visualRules = [...((data.custom_items && data.custom_items.rules) || [])];
  editingRuleIdx = -1;
  setRulesDirty(false);
  renderVisualRules();
  renderActiveRouting(meta);
  renderCustomItems(data.custom_items || {});
  renderBuiltinProxies(meta);
  renderHistory(data.history || [], data.sha256);
}

let visualRules = [];
let editingRuleIdx = -1;
let dragFromIdx = -1;
let editModalCtx = null;

function setRulesView(mode) {
  document.getElementById('rulesVisualView').classList.toggle('hidden', mode !== 'visual');
  document.getElementById('rulesRawView').classList.toggle('hidden', mode !== 'raw');
  document.getElementById('rulesEffectiveView').classList.toggle('hidden', mode !== 'effective');
  document.getElementById('segVisualRules').classList.toggle('active', mode === 'visual');
  document.getElementById('segRawYaml').classList.toggle('active', mode === 'raw');
  document.getElementById('segEffectiveCfg').classList.toggle('active', mode === 'effective');
  if (mode === 'effective') {
    loadEffectiveConfig();
  }
}

function setAddProxyMode(mode) {
  document.getElementById('addUriPane').classList.toggle('hidden', mode !== 'uri');
  document.getElementById('addSubPane').classList.toggle('hidden', mode !== 'sub');
  document.getElementById('segAddUri').classList.toggle('active', mode === 'uri');
  document.getElementById('segAddSub').classList.toggle('active', mode === 'sub');
}

function setRulesDirty(dirty) {
  document.getElementById('rulesDirtyBadge').classList.toggle('hidden', !dirty);
}

function renderVisualRules() {
  const el = document.getElementById('visualRulesList');
  if (!visualRules.length) {
    el.innerHTML = '<div style="padding:16px;color:var(--muted);font-size:13px;text-align:center;">No custom routing rules yet. Add one above — all unmatched traffic goes to the locked final rule below.</div>';
    return;
  }
  el.innerHTML = visualRules.map((rule, idx) => {
    if (idx === editingRuleIdx) {
      return `
        <div class="rule-row">
          <span class="rule-idx">#${idx + 1}</span>
          <input id="editRuleInput" type="text" class="grow" value="${escapeHtml(rule)}" onkeydown="if(event.key==='Enter')commitEditVisualRule(${idx});if(event.key==='Escape')cancelEditVisualRule();">
          <button class="primary icon-btn" onclick="commitEditVisualRule(${idx})">✓ Done</button>
          <button class="icon-btn" onclick="cancelEditVisualRule()">Cancel</button>
        </div>`;
    }
    const parts = rule.split(',');
    const rType = parts[0] || '';
    const rTarget = parts.length >= 3 ? parts[2] : '';
    return `
      <div class="rule-row" draggable="true" data-idx="${idx}"
           ondragstart="onRuleDragStart(event,${idx})"
           ondragover="onRuleDragOver(event)"
           ondragleave="event.currentTarget.classList.remove('drag-over')"
           ondrop="onRuleDrop(event,${idx})"
           ondragend="event.currentTarget.classList.remove('dragging')">
        <span class="drag-handle" title="Drag to reorder">⠿</span>
        <span class="rule-idx">#${idx + 1}</span>
        <span class="rule-code"><code>${escapeHtml(rule)}</code></span>
        ${rTarget ? `<span class="pill">${escapeHtml(rTarget)}</span>` : ''}
        <div style="display:flex;gap:4px;">
          <button class="icon-btn" title="Move Up (Higher Priority)" ${idx === 0 ? 'disabled' : ''} onclick="moveVisualRule(${idx},-1)">↑</button>
          <button class="icon-btn" title="Move Down (Lower Priority)" ${idx === visualRules.length - 1 ? 'disabled' : ''} onclick="moveVisualRule(${idx},1)">↓</button>
          <button class="icon-btn" title="Edit Rule" onclick="startEditVisualRule(${idx})">✏️</button>
          <button class="icon-btn danger" title="Delete Rule" onclick="deleteVisualRule(${idx})">🗑️</button>
        </div>
      </div>`;
  }).join('');
}

function visualAddRule() {
  const type = document.getElementById('qType').value;
  const rawVal = document.getElementById('qValue').value.trim();
  const target = document.getElementById('qTarget').value;
  const pos = document.getElementById('qPos').value;
  const noRes = document.getElementById('qNoResolve').checked;
  if (!rawVal) return;

  const ipTypes = new Set(['IP-CIDR', 'IP-CIDR6', 'GEOIP', 'IP-ASN']);
  const values = rawVal.split(/[,;\s]+/).map(v => v.trim()).filter(Boolean);
  const newRules = values.map(val => {
    let rule = `${type},${val},${target}`;
    if (ipTypes.has(type) && (noRes || type === 'IP-CIDR' || type === 'IP-CIDR6')) {
      rule += ',no-resolve';
    }
    return rule;
  });

  if (pos === 'top') visualRules.unshift(...newRules);
  else visualRules.push(...newRules);
  document.getElementById('qValue').value = '';
  setRulesDirty(true);
  renderVisualRules();
}

function moveVisualRule(idx, delta) {
  const target = idx + delta;
  if (target < 0 || target >= visualRules.length) return;
  const [item] = visualRules.splice(idx, 1);
  visualRules.splice(target, 0, item);
  setRulesDirty(true);
  renderVisualRules();
}

function onRuleDragStart(ev, idx) {
  dragFromIdx = idx;
  ev.currentTarget.classList.add('dragging');
  ev.dataTransfer.effectAllowed = 'move';
}

function onRuleDragOver(ev) {
  ev.preventDefault();
  ev.dataTransfer.dropEffect = 'move';
  ev.currentTarget.classList.add('drag-over');
}

function onRuleDrop(ev, toIdx) {
  ev.preventDefault();
  ev.currentTarget.classList.remove('drag-over');
  if (dragFromIdx < 0 || dragFromIdx === toIdx) return;
  const [item] = visualRules.splice(dragFromIdx, 1);
  visualRules.splice(toIdx, 0, item);
  dragFromIdx = -1;
  setRulesDirty(true);
  renderVisualRules();
}

function startEditVisualRule(idx) {
  editingRuleIdx = idx;
  renderVisualRules();
  const inp = document.getElementById('editRuleInput');
  if (inp) { inp.focus(); inp.select(); }
}

function cancelEditVisualRule() {
  editingRuleIdx = -1;
  renderVisualRules();
}

function commitEditVisualRule(idx) {
  const inp = document.getElementById('editRuleInput');
  if (!inp) return;
  const val = inp.value.trim();
  if (!val) return;
  visualRules[idx] = val;
  editingRuleIdx = -1;
  setRulesDirty(true);
  renderVisualRules();
}

function deleteVisualRule(idx) {
  visualRules.splice(idx, 1);
  if (editingRuleIdx === idx) editingRuleIdx = -1;
  setRulesDirty(true);
  renderVisualRules();
}

function resetVisualRules() {
  visualRules = [...((currentState && currentState.custom_items && currentState.custom_items.rules) || [])];
  editingRuleIdx = -1;
  setRulesDirty(false);
  renderVisualRules();
}

async function saveVisualRules() {
  const btn = document.getElementById('btnSaveVisualRules');
  btn.disabled = true;
  try {
    const res = await fetch('/api/rules/update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ rules: visualRules, message: `Update routing rules (${visualRules.length} rule(s))` })
    });
    const data = await res.json();
    if (data.ok) {
      setRulesDirty(false);
      showBoxStatus('visualRulesStatus', true, `✅ Rules saved & live-reloaded! ${data.reload_message || ''}`);
      await loadState();
    } else {
      showBoxStatus('visualRulesStatus', false, '❌ Validation failed (unchanged):\n' + (data.error || 'Unknown error'));
    }
  } finally { btn.disabled = false; }
}

function renderActiveRouting(meta) {
  const rules = meta.effective_rules || [];
  document.getElementById('activeRuleCount').textContent = rules.length;

  const autoEl = document.getElementById('autoRulesList');
  const autoRules = meta.auto_rules || [];
  if (autoEl) {
    if (!autoRules.length) {
      autoEl.innerHTML = '<div style="padding:12px;color:var(--muted);font-size:13px;">No auto rules active.</div>';
    } else {
      autoEl.innerHTML = autoRules.map(a => {
        const disabledStyle = a.enabled ? '' : 'opacity:.5;text-decoration:line-through;';
        return `
          <div class="rule-row">
            <span class="badge ${a.enabled ? 'auto' : 'external'}">${escapeHtml(a.origin || 'AUTO')}</span>
            <span class="rule-code" style="${disabledStyle}"><code>${escapeHtml(a.rule)}</code></span>
            <div style="display:flex;gap:4px;">
              ${a.enabled ? `<button class="icon-btn" title="Disable auto rule and copy into Custom Rules to edit/reorder" onclick="toggleAutoRule('${escapeHtml(a.rule)}',false,true)">✏️ Override</button>` : ''}
              <button class="icon-btn ${a.enabled ? 'danger' : 'primary'}" onclick="toggleAutoRule('${escapeHtml(a.rule)}',${!a.enabled},false)">${a.enabled ? 'Disable' : 'Enable'}</button>
            </div>
          </div>`;
      }).join('');
    }
  }

  const groups = meta.group_summary || [];
  const proxies = meta.proxy_summary || [];
  const provs = meta.provider_summary || [];
  const dns = meta.dns_nameservers || [];
  let html = '';
  html += `<div style="margin-bottom:8px;"><strong>DNS Upstreams:</strong> ${dns.map(d => `<code>${escapeHtml(d)}</code>`).join(' · ') || 'none'}</div>`;
  html += `<div style="margin-bottom:8px;"><strong>Proxy Groups (${groups.length}):</strong> ${groups.map(g =>
    `<span class="pill" style="margin:2px 4px 2px 0;display:inline-block;">${escapeHtml(g.name)} <small>(${escapeHtml(g.type)}, ${(g.proxies||[]).length} node${(g.use||[]).length ? ' + ' + g.use.length + ' provider' : ''})</small></span>`
  ).join('') || 'none'}</div>`;
  if (provs.length) {
    html += `<div style="margin-bottom:8px;"><strong>Proxy Providers (${provs.length}):</strong> ${provs.map(p =>
      `<span class="pill" style="margin:2px 4px 2px 0;display:inline-block;">${escapeHtml(p.name)}</span>`
    ).join('')}</div>`;
  }
  html += `<div><strong>Total Proxies Loaded:</strong> ${proxies.length} (${proxies.slice(0, 12).map(p => `<code>${escapeHtml(p.name)}</code>`).join(', ')}${proxies.length > 12 ? `, … +${proxies.length - 12} more` : ''})</div>`;
  document.getElementById('activeProxiesSummary').innerHTML = html;
}

async function toggleAutoRule(rule, enabled, convertToCustom) {
  const res = await fetch('/api/auto-rule/toggle', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ rule, enabled, convert_to_custom: convertToCustom })
  });
  const data = await res.json();
  if (data.ok) {
    showBoxStatus('visualRulesStatus', true, `✅ ${convertToCustom ? 'Moved to Custom Rules (now editable below)' : (enabled ? 'Auto rule enabled' : 'Auto rule disabled')}! ${data.reload_message || ''}`);
    await loadState();
  } else {
    showBoxStatus('visualRulesStatus', false, '❌ Failed:\n' + (data.error || 'Unknown error'));
  }
}

async function loadEffectiveConfig() {
  const pre = document.getElementById('effectiveConfigPre');
  pre.textContent = 'Loading active config.yaml…';
  try {
    const res = await fetch('/api/effective-config', { cache: 'no-store' });
    const data = await res.json();
    pre.textContent = data.config_yaml || '# Empty';
  } catch (err) {
    pre.textContent = '# Error loading config: ' + err.message;
  }
}

const proxyTestResults = {};

function renderDelayPill(key) {
  const r = proxyTestResults[key];
  if (!r) return '';
  if (r.testing) return '<span class="pill" style="margin-left:6px">⏳ testing…</span>';
  if (r.ok) {
    const cls = r.delay < 300 ? 'ok' : (r.delay < 800 ? 'warn' : 'err');
    return `<span class="chk-badge ${cls}" style="margin-left:6px">⚡ ${escapeHtml(r.label)}</span>`;
  }
  return `<span class="chk-badge err" style="margin-left:6px" title="${escapeHtml(r.error || 'Failed')}">✕ ${escapeHtml(r.error || 'Failed')}</span>`;
}

async function testProxyItem(kind, name) {
  const key = `${kind}:${name}`;
  proxyTestResults[key] = { testing: true };
  renderCustomItems((currentState && currentState.custom_items) || {});
  renderBuiltinProxies((currentState && currentState.meta) || {});
  try {
    const res = await fetch('/api/test-proxy', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ kind, name })
    });
    proxyTestResults[key] = await res.json();
  } catch (err) {
    proxyTestResults[key] = { ok: false, error: err.message || 'Error' };
  }
  renderCustomItems((currentState && currentState.custom_items) || {});
  renderBuiltinProxies((currentState && currentState.meta) || {});
}

async function testAllCustomProxies() {
  const items = (currentState && currentState.custom_items) || {};
  const tasks = [];
  for (const p of (items.providers || [])) tasks.push(testProxyItem('provider', p.name));
  for (const g of (items.groups || [])) tasks.push(testProxyItem('group', g.name));
  for (const p of (items.proxies || [])) tasks.push(testProxyItem('proxy', p.name));
  if (!tasks.length) return;
  const btn = document.getElementById('btnTestAllCustom');
  if (btn) btn.disabled = true;
  try { await Promise.all(tasks); } finally { if (btn) btn.disabled = false; }
}

function renderCustomItems(items) {
  const el = document.getElementById('customItemsList');
  const q = ((document.getElementById('proxySearch') && document.getElementById('proxySearch').value) || '').trim().toLowerCase();
  const proxies = (items.proxies || []).filter(p => !q || `${p.name} ${p.type} ${p.server} ${p.port}`.toLowerCase().includes(q));
  const groups = (items.groups || []).filter(g => !q || `${g.name} ${g.type}`.toLowerCase().includes(q));
  const providers = (items.providers || []).filter(p => !q || `${p.name} ${p.url}`.toLowerCase().includes(q));
  if (!proxies.length && !groups.length && !providers.length) {
    el.innerHTML = q
      ? '<div style="color:var(--muted)">No matching custom proxies or subscriptions.</div>'
      : '<div style="color:var(--muted)">No custom proxies or subscriptions added yet. Use the form above to add a proxy link or subscription URL.</div>';
    return;
  }
  let rows = '';
  for (const p of providers) {
    rows += `<div class="hist-item">
      <div><span class="badge save">provider</span> <strong style="margin-left:6px">${escapeHtml(p.name)}</strong>${renderDelayPill('provider:' + p.name)}<div class="meta-line">${escapeHtml(p.url)} · interval: ${escapeHtml(String(p.interval || 3600))}s</div></div>
      <div style="display:flex;gap:6px;">
        <button class="icon-btn" onclick="testProxyItem('provider','${escapeHtml(p.name)}')">⚡ Test</button>
        <button class="icon-btn" onclick="openEditModal('provider','${escapeHtml(p.name)}')">👁️ View / Edit</button>
        <button class="icon-btn danger" onclick="removeCustom('provider','${escapeHtml(p.name)}')">Remove</button>
      </div>
    </div>`;
  }
  for (const g of groups) {
    rows += `<div class="hist-item">
      <div><span class="badge initial">group</span> <strong style="margin-left:6px">${escapeHtml(g.name)}</strong> <span class="pill">${escapeHtml(g.type)}</span>${renderDelayPill('group:' + g.name)}<div class="meta-line">${(g.proxies||[]).length} proxy(s)${(g.use||[]).length ? ' · uses provider: ' + escapeHtml(g.use.join(', ')) : ''}</div></div>
      <div style="display:flex;gap:6px;">
        <button class="icon-btn" onclick="testProxyItem('group','${escapeHtml(g.name)}')">⚡ Test</button>
        <button class="icon-btn" onclick="openEditModal('group','${escapeHtml(g.name)}')">👁️ View / Edit</button>
        <button class="icon-btn danger" onclick="removeCustom('group','${escapeHtml(g.name)}')">Remove</button>
      </div>
    </div>`;
  }
  for (const p of proxies) {
    rows += `<div class="hist-item">
      <div><span class="badge external">${escapeHtml(p.type)}</span> <strong style="margin-left:6px">${escapeHtml(p.name)}</strong>${p.dialer_proxy ? ` <span class="pill">via ${escapeHtml(p.dialer_proxy)}</span>` : ''}${renderDelayPill('proxy:' + p.name)}<div class="meta-line">${escapeHtml(p.server)}:${escapeHtml(String(p.port))}</div></div>
      <div style="display:flex;gap:6px;">
        <button class="icon-btn" onclick="testProxyItem('proxy','${escapeHtml(p.name)}')">⚡ Test</button>
        <button class="icon-btn" onclick="openEditModal('proxy','${escapeHtml(p.name)}')">👁️ View / Edit</button>
        <button class="icon-btn danger" onclick="removeCustom('proxy','${escapeHtml(p.name)}')">Remove</button>
      </div>
    </div>`;
  }
  el.innerHTML = rows;
}

function renderBuiltinProxies(meta) {
  const el = document.getElementById('builtinProxiesList');
  if (!el) return;
  const customNames = new Set(((currentState && currentState.custom_items && currentState.custom_items.proxies) || []).map(p => p.name));
  const builtin = (meta.proxy_summary || []).filter(p => !customNames.has(p.name));
  if (!builtin.length) {
    el.innerHTML = '<div style="color:var(--muted)">No built-in proxies loaded from <code>.env</code>.</div>';
    return;
  }
  el.innerHTML = builtin.map(p => `
    <div class="hist-item">
      <div>
        <span class="badge ${p.name === 'exitNode' ? 'locked' : 'auto'}">${escapeHtml(p.type)}</span>
        <strong style="margin-left:6px">${escapeHtml(p.name)}</strong>
        ${p.dialer_proxy ? `<span class="pill" style="margin-left:6px">dialer: ${escapeHtml(p.dialer_proxy)}</span>` : ''}
        ${renderDelayPill('proxy:' + p.name)}
        <div class="meta-line">${escapeHtml(p.server)}:${escapeHtml(String(p.port))}</div>
      </div>
      <div style="display:flex;gap:6px;align-items:center;">
        <button class="icon-btn" onclick="testProxyItem('proxy','${escapeHtml(p.name)}')">⚡ Test</button>
        <span class="pill">from .env</span>
      </div>
    </div>`).join('');
}

function openEditModal(kind, name) {
  const items = (currentState && currentState.custom_items) || {};
  const list = kind === 'proxy' ? (items.proxies || []) : kind === 'group' ? (items.groups || []) : (items.providers || []);
  const found = list.find(x => x.name === name);
  if (!found) return;
  editModalCtx = { kind, orig_name: name };
  document.getElementById('editModalTitle').textContent = `Edit ${kind}: ${name}`;
  document.getElementById('editModalYaml').value = found.yaml_text || '';
  const pRow = document.getElementById('editProviderNameRow');
  pRow.classList.toggle('hidden', kind !== 'provider');
  if (kind === 'provider') document.getElementById('editProviderName').value = name;
  document.getElementById('editModalStatus').className = 'status';
  document.getElementById('editModal').classList.add('open');
}

function closeEditModal() {
  document.getElementById('editModal').classList.remove('open');
  editModalCtx = null;
}

async function saveEditModal() {
  if (!editModalCtx) return;
  const btn = document.getElementById('btnSaveModal');
  btn.disabled = true;
  try {
    const res = await fetch('/api/update-custom', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        kind: editModalCtx.kind,
        orig_name: editModalCtx.orig_name,
        new_name: editModalCtx.kind === 'provider' ? document.getElementById('editProviderName').value.trim() : '',
        yaml_text: document.getElementById('editModalYaml').value,
      })
    });
    const data = await res.json();
    if (data.ok) {
      closeEditModal();
      await loadState();
    } else {
      showBoxStatus('editModalStatus', false, '❌ Save failed:\n' + (data.error || 'Unknown error'));
    }
  } finally { btn.disabled = false; }
}

function showBoxStatus(id, ok, text) {
  const box = document.getElementById(id);
  box.className = 'status ' + (ok ? 'ok' : 'err');
  box.textContent = text;
}

async function importProxyUri() {
  const btn = document.getElementById('btnImpUri');
  btn.disabled = true;
  try {
    const res = await fetch('/api/import-proxy', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        mode: 'uri',
        name: document.getElementById('impUriName').value.trim(),
        uri: document.getElementById('impUriText').value.trim(),
      })
    });
    const data = await res.json();
    if (data.ok) {
      document.getElementById('impUriName').value = '';
      document.getElementById('impUriText').value = '';
      const added = (data.added_proxies || []).join(', ');
      const grp = data.created_group ? ` (group: ${data.created_group})` : '';
      showBoxStatus('impUriStatus', true, `✅ Imported: ${added}${grp}\n${data.reload_message || ''}`);
      await loadState();
    } else {
      showBoxStatus('impUriStatus', false, '❌ Import failed:\n' + (data.error || 'Unknown error'));
    }
  } finally { btn.disabled = false; }
}

async function importSubscription() {
  const btn = document.getElementById('btnImpSub');
  btn.disabled = true;
  try {
    const res = await fetch('/api/import-proxy', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        mode: document.getElementById('impSubMode').value,
        name: document.getElementById('impSubName').value.trim(),
        url: document.getElementById('impSubUrl').value.trim(),
      })
    });
    const data = await res.json();
    if (data.ok) {
      document.getElementById('impSubName').value = '';
      document.getElementById('impSubUrl').value = '';
      const extra = data.added_proxies ? ` (${data.added_proxies.length} node(s) → group: ${data.created_group})` : '';
      showBoxStatus('impSubStatus', true, `✅ Subscription added${extra}\n${data.reload_message || ''}`);
      await loadState();
    } else {
      showBoxStatus('impSubStatus', false, '❌ Subscription import failed:\n' + (data.error || 'Unknown error'));
    }
  } finally { btn.disabled = false; }
}

async function removeCustom(kind, name) {
  if (!confirm(`Remove custom ${kind} "${name}" from rules.yaml and reload Mihomo?`)) return;
  const res = await fetch('/api/remove-custom', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ kind, name })
  });
  const data = await res.json();
  if (data.ok) {
    await loadState();
  } else {
    alert('Remove failed:\n' + (data.error || 'Unknown error'));
  }
}

function renderHistory(items, activeSha) {
  document.getElementById('histCount').textContent = items.length;
  const el = document.getElementById('historyList');
  if (!items.length) {
    el.innerHTML = '<div style="color:var(--muted)">No snapshots yet.</div>';
    return;
  }
  el.innerHTML = items.map((s, idx) => {
    const isCurrent = idx === 0 && s.sha256 === activeSha;
    return `
      <div class="hist-item">
        <div>
          <span class="badge ${escapeHtml(s.action)}">${escapeHtml(s.action)}</span>
          <strong style="margin-left:6px">${escapeHtml(s.message)}</strong>
          ${isCurrent ? '<span class="pill lock" style="margin-left:6px">Current</span>' : ''}
          <div class="meta-line">${escapeHtml(s.timestamp)} · ${s.rules_count} rule(s) · <code>${escapeHtml(s.sha256)}</code></div>
        </div>
        <div style="display:flex;gap:6px;">
          <button onclick="viewDiff('${escapeHtml(s.id)}', '${escapeHtml(s.timestamp)}')">Diff vs Current</button>
          <button class="danger" ${isCurrent ? 'disabled' : ''} onclick="rollbackTo('${escapeHtml(s.id)}', '${escapeHtml(s.timestamp)}')">Rollback</button>
        </div>
      </div>`;
  }).join('');
}

function quickAddRule() {
  const type = document.getElementById('qType').value;
  const val = document.getElementById('qValue').value.trim();
  const target = document.getElementById('qTarget').value;
  if (!val) return;
  let rule = `${type},${val},${target}`;
  if (type === 'IP-CIDR') rule += ',no-resolve';

  const ed = document.getElementById('editor');
  let text = ed.value;
  if (/^rules:\s*\[\s*\]/m.test(text)) {
    text = text.replace(/^rules:\s*\[\s*\]/m, `rules:\n  - ${rule}`);
  } else if (/^rules:\s*$/m.test(text)) {
    text = text.replace(/^rules:\s*$/m, `rules:\n  - ${rule}`);
  } else {
    text = text.trimEnd() + `\nrules:\n  - ${rule}\n`;
  }
  ed.value = text;
  document.getElementById('qValue').value = '';
  if (!document.getElementById('commitMsg').value) {
    document.getElementById('commitMsg').value = `Add rule: ${rule}`;
  }
}

async function validateOnly() {
  setBusy(true);
  try {
    const res = await fetch('/api/validate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ content: document.getElementById('editor').value })
    });
    const data = await res.json();
    if (data.ok) {
      const warns = (data.meta && data.meta.warnings && data.meta.warnings.length)
        ? '\nWarnings:\n- ' + data.meta.warnings.join('\n- ') : '';
      showStatus(true, '✅ mihomo -t validation passed!' + warns + '\n' + (data.validation || ''));
    } else {
      showStatus(false, '❌ Validation failed:\n' + (data.error || 'Unknown error'));
    }
  } finally { setBusy(false); }
}

async function saveAndApply() {
  setBusy(true);
  try {
    const res = await fetch('/api/save', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        content: document.getElementById('editor').value,
        message: document.getElementById('commitMsg').value
      })
    });
    const data = await res.json();
    if (data.ok) {
      document.getElementById('commitMsg').value = '';
      showStatus(true, `✅ Saved & applied! ${data.reload_message || ''}`);
      await loadState();
    } else {
      showStatus(false, '❌ Save rejected (config unchanged):\n' + (data.error || 'Unknown error'));
    }
  } finally { setBusy(false); }
}

async function viewDiff(id, ts) {
  const res = await fetch('/api/diff?id=' + encodeURIComponent(id));
  const data = await res.json();
  const card = document.getElementById('diffCard');
  document.getElementById('diffTitle').textContent = `Diff: Snapshot (${ts}) → Current`;
  const lines = (data.diff || '(No differences — identical to current rules.yaml)').split('\n');
  document.getElementById('diffBody').innerHTML = lines.map(l => {
    const cls = l.startsWith('+') && !l.startsWith('+++') ? 'diff-add'
              : l.startsWith('-') && !l.startsWith('---') ? 'diff-del'
              : l.startsWith('@@') ? 'diff-hdr' : '';
    return `<div class="${cls}">${escapeHtml(l)}</div>`;
  }).join('');
  card.classList.remove('hidden');
}

async function rollbackTo(id, ts) {
  if (!confirm(`Rollback rules.yaml to snapshot from ${ts} and live-reload Mihomo?`)) return;
  setBusy(true);
  try {
    const res = await fetch('/api/rollback', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ id })
    });
    const data = await res.json();
    if (data.ok) {
      switchTab('editor');
      showStatus(true, `✅ Rolled back to ${ts}! ${data.reload_message || ''}`);
      await loadState();
    } else {
      alert('Rollback failed:\n' + (data.error || 'Unknown error'));
    }
  } finally { setBusy(false); }
}

let logSource = null;
let monTimer = null;
let logPaused = false;
let logBuffer = [];
let lastMonitorData = null;
let prevTraffic = null;

function fmtBytes(n) {
  n = Number(n) || 0;
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + ' ' + units[i];
}

function startMonitoring() {
  if (!logSource) restartLogStream();
  pollMonitor();
  if (!monTimer) monTimer = setInterval(pollMonitor, 2000);
}

function stopMonitoring() {
  if (logSource) { logSource.close(); logSource = null; }
  if (monTimer) { clearInterval(monTimer); monTimer = null; }
  const st = document.getElementById('monStreamState');
  if (st) st.textContent = 'Paused (tab inactive)';
}

function restartLogStream() {
  if (logSource) { logSource.close(); logSource = null; }
  const level = document.getElementById('logLevel').value || 'info';
  const st = document.getElementById('monStreamState');
  st.textContent = 'Connecting…';
  logSource = new EventSource('/api/logs/stream?level=' + encodeURIComponent(level));
  logSource.onopen = () => { st.textContent = '● Live stream (' + level + ')'; };
  logSource.onmessage = (ev) => {
    if (logPaused) return;
    try {
      const item = JSON.parse(ev.data);
      const ts = new Date().toLocaleTimeString();
      logBuffer.push({ ts, type: (item.type || 'info').toLowerCase(), payload: item.payload || ev.data });
      if (logBuffer.length > 500) logBuffer.shift();
      renderLogs();
    } catch (_) {}
  };
  logSource.onerror = () => { st.textContent = 'Reconnecting…'; };
}

function toggleLogPause() {
  logPaused = !logPaused;
  document.getElementById('btnLogPause').textContent = logPaused ? '▶ Resume' : '⏸ Pause';
}

function clearLogs() {
  logBuffer = [];
  renderLogs();
}

function renderLogs() {
  const box = document.getElementById('logBox');
  const q = (document.getElementById('logFilter').value || '').trim().toLowerCase();
  const list = q ? logBuffer.filter(l => (l.payload + ' ' + l.type).toLowerCase().includes(q)) : logBuffer;
  if (!list.length) {
    box.innerHTML = '<div style="color:var(--muted)">No log lines yet.</div>';
    return;
  }
  box.innerHTML = list.map(l =>
    `<div class="log-line ${escapeHtml(l.type)}"><span class="ts">${escapeHtml(l.ts)}</span><span class="lvl">${escapeHtml(l.type)}</span><span>${escapeHtml(l.payload)}</span></div>`
  ).join('');
  if (document.getElementById('logAutoScroll').checked) {
    box.scrollTop = box.scrollHeight;
  }
}

async function pollMonitor() {
  try {
    const res = await fetch('/api/monitor', { cache: 'no-store' });
    const d = await res.json();
    lastMonitorData = d;
    const now = Date.now();
    document.getElementById('monConnCount').textContent = (d.connections || []).length;
    document.getElementById('monDownTotal').textContent = 'Total: ' + fmtBytes(d.downloadTotal);
    document.getElementById('monUpTotal').textContent = 'Total: ' + fmtBytes(d.uploadTotal);
    document.getElementById('monMem').textContent = fmtBytes(d.memory);
    if (prevTraffic && now > prevTraffic.ts) {
      const dt = (now - prevTraffic.ts) / 1000;
      const dSpeed = Math.max(0, (d.downloadTotal - prevTraffic.down) / dt);
      const uSpeed = Math.max(0, (d.uploadTotal - prevTraffic.up) / dt);
      document.getElementById('monDownSpeed').textContent = fmtBytes(dSpeed) + '/s';
      document.getElementById('monUpSpeed').textContent = fmtBytes(uSpeed) + '/s';
    }
    prevTraffic = { ts: now, down: d.downloadTotal || 0, up: d.uploadTotal || 0 };
    renderRequestedHosts();
    renderConnections();
  } catch (_) {}
}

let reqFilterKind = 'all';

function setReqFilterKind(kind) {
  reqFilterKind = kind;
  document.getElementById('reqTabAll').classList.toggle('primary', kind === 'all');
  document.getElementById('reqTabDns').classList.toggle('primary', kind === 'dns');
  document.getElementById('reqTabIp').classList.toggle('primary', kind === 'ip');
  renderRequestedHosts();
}

function renderRequestedHosts() {
  const wrap = document.getElementById('reqTableWrap');
  const d = lastMonitorData;
  const req = (d && d.requested) || { domains: [], ips: [], domain_count: 0, ip_count: 0 };
  const dnsCount = req.domain_count || 0;
  const ipCount = req.ip_count || 0;
  document.getElementById('reqCountDns').textContent = dnsCount;
  document.getElementById('reqCountIp').textContent = ipCount;
  document.getElementById('reqCountAll').textContent = dnsCount + ipCount;

  let list = [];
  if (reqFilterKind === 'dns') list = req.domains || [];
  else if (reqFilterKind === 'ip') list = req.ips || [];
  else list = [...(req.domains || []), ...(req.ips || [])].sort((a, b) => (b.last_ts || 0) - (a.last_ts || 0));

  const q = (document.getElementById('reqFilter').value || '').trim().toLowerCase();
  if (q) {
    list = list.filter(it =>
      `${it.target} ${it.kind} ${(it.ports||[]).join(',')} ${it.last_rule||''} ${it.last_proxy||''}`.toLowerCase().includes(q)
    );
  }

  if (!list.length) {
    wrap.innerHTML = '<div style="color:var(--muted)">No requested domains or IPs recorded yet.</div>';
    return;
  }

  wrap.innerHTML = `<table class="rule-table">
    <thead><tr><th>Type</th><th>Domain / IP</th><th>Ports</th><th>Hits</th><th>Rule</th><th>Outbound</th><th>Last Seen</th><th style="width:62px"></th></tr></thead>
    <tbody>${list.slice(0, 200).map(it => {
      const badge = it.kind === 'dns'
        ? '<span class="pill" style="color:#60a5fa;border-color:#3b82f655;">DNS</span>'
        : '<span class="pill" style="color:#f59e0b;border-color:#f59e0b55;">IP</span>';
      const ports = (it.ports || []).join(', ') || '—';
      const protos = (it.protos || []).join('/');
      const firstPort = parseInt((it.ports || [])[0] || '443', 10) || 443;
      const proxyColor = (it.last_proxy || '').includes('DIRECT') ? 'color:#f87171;' : 'color:#4ade80;';
      return `<tr>
        <td>${badge}</td>
        <td><code>${escapeHtml(it.target)}</code></td>
        <td style="font-size:12px;"><code>${escapeHtml(ports)}</code> <span class="meta-line">${escapeHtml(protos)}</span></td>
        <td><span class="pill">${it.count || 1}</span></td>
        <td><code style="font-size:12px;">${escapeHtml(it.last_rule || '')}</code></td>
        <td><code style="font-size:12px;${proxyColor}">${escapeHtml(it.last_proxy || '')}</code></td>
        <td style="font-size:12px;white-space:nowrap;">${escapeHtml(it.last_seen || '')}</td>
        <td><button style="padding:3px 7px;font-size:11px;" onclick="switchTab('test');quickRuleTest(${JSON.stringify(it.target)}, ${firstPort}, 'tcp')">🔍 Test</button></td>
      </tr>`;
    }).join('')}</tbody></table>`;
}

async function clearRequestedHistory() {
  await fetch('/api/monitor/clear-history', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
  });
  pollMonitor();
}

function renderConnections() {
  const wrap = document.getElementById('connTableWrap');
  const d = lastMonitorData;
  if (!d || !d.ok) {
    wrap.innerHTML = `<div style="color:var(--err)">${escapeHtml((d && d.error) || 'Could not load connections')}</div>`;
    return;
  }
  const q = (document.getElementById('connFilter').value || '').trim().toLowerCase();
  const conns = (d.connections || []).filter(c => {
    if (!q) return true;
    const m = c.metadata || {};
    const hay = `${m.host||''} ${m.destinationIP||''} ${m.destinationPort||''} ${c.rule||''} ${c.rulePayload||''} ${(c.chains||[]).join(' ')}`.toLowerCase();
    return hay.includes(q);
  });
  if (!conns.length) {
    wrap.innerHTML = '<div style="color:var(--muted)">No active connections.</div>';
    return;
  }
  wrap.innerHTML = `<table class="rule-table">
    <thead><tr><th>Destination</th><th>Proto</th><th>Rule</th><th>Chain</th><th>Traffic</th><th style="width:46px"></th></tr></thead>
    <tbody>${conns.slice(0, 150).map(c => {
      const m = c.metadata || {};
      const dest = (m.host || m.destinationIP || '?') + ':' + (m.destinationPort || '');
      const rule = c.rule + (c.rulePayload ? ` (${c.rulePayload})` : '');
      const chain = (c.chains || []).slice().reverse().join(' → ');
      return `<tr>
        <td><code>${escapeHtml(dest)}</code></td>
        <td><span class="pill">${escapeHtml((m.network||'').toUpperCase())}</span></td>
        <td><code>${escapeHtml(rule)}</code></td>
        <td><code>${escapeHtml(chain)}</code></td>
        <td style="white-space:nowrap;font-size:12px;">↓ ${fmtBytes(c.download)} · ↑ ${fmtBytes(c.upload)}</td>
        <td><button class="danger" style="padding:3px 7px;font-size:11px;" onclick="closeConn('${escapeHtml(c.id)}')">✕</button></td>
      </tr>`;
    }).join('')}</tbody></table>`;
}

async function closeConn(id) {
  await fetch('/api/connections/close', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ id })
  });
  pollMonitor();
}

function quickRuleTest(host, port, net) {
  document.getElementById('rtTarget').value = host;
  document.getElementById('rtPort').value = String(port);
  document.getElementById('rtNet').value = net;
  runRuleTest();
}

async function runRuleTest() {
  const target = document.getElementById('rtTarget').value.trim();
  const port = parseInt(document.getElementById('rtPort').value, 10) || 443;
  const network = document.getElementById('rtNet').value || 'tcp';
  const box = document.getElementById('ruleTestResult');
  const btn = document.getElementById('btnRunRuleTest');
  if (!target) {
    box.innerHTML = '<div class="chk-banner fail">Please enter a domain, URL, or IP address.</div>';
    return;
  }
  btn.disabled = true;
  box.innerHTML = '<div class="chk-banner loading">⏳ Tracing DNS resolution, routing rules, and live proxy chain…</div>';
  try {
    const res = await fetch('/api/rule-test', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ target, port, network })
    });
    const d = await res.json();
    if (!d.ok) {
      box.innerHTML = `<div class="chk-banner fail">❌ ${escapeHtml(d.error || 'Trace failed')}</div>`;
      return;
    }

    const inp = d.input || {};
    const dns = d.dns || {};
    const m = d.matched || {};
    const chain = d.chain || [];
    const notes = d.notes || [];

    // Step 1: DNS
    let dnsHtml = '';
    if (!dns.needed) {
      dnsHtml = `<div class="meta-line">Input is an IP literal (<code>${escapeHtml(inp.host)}</code>) — DNS lookup skipped.</div>`;
    } else {
      const srvs = (dns.servers || []).map(s => `<code>${escapeHtml(s)}</code>`).join(' · ') || 'none';
      const ips = (dns.resolved_ips || []).map(ip => `<code>${escapeHtml(ip)}</code>`).join(', ');
      dnsHtml = `
        <div style="margin-bottom:6px;"><strong>DNS Server(s):</strong> ${srvs} <span class="pill" style="margin-left:6px">${escapeHtml(dns.source || '')}</span></div>
        <div style="margin-bottom:6px;"><strong>Resolved Real IP(s):</strong> ${ips || `<span style="color:var(--warn)">${escapeHtml(dns.dns_error || 'none')}</span>`}</div>
        <div class="meta-line">
          Container / TUN sees: <code>${escapeHtml(dns.tun_resolved_ip || 'n/a')}</code>
          ${dns.fake_ip_returned ? ' <span class="chk-badge ok">FAKE-IP (198.18.x.x)</span>' : (dns.fake_ip_filtered ? ' <span class="pill">fake-ip-filter matched</span>' : '')}
        </div>`;
    }

    // Step 2: Matched Rule
    const matchState = m.target === 'REJECT' ? 'err' : (m.target === 'DIRECT' ? 'warn' : 'ok');
    const ruleHtml = `
      <div style="margin-bottom:6px;">
        <span class="badge ${escapeHtml(m.source || 'auto')}">${escapeHtml(m.source || 'auto')}</span>
        <strong style="margin-left:6px;">Rule #${escapeHtml(String(m.index))} of ${escapeHtml(String(d.total_rules || 0))}:</strong>
        <code style="margin-left:6px;">${escapeHtml(m.rule || '')}</code>
      </div>
      <div class="meta-line">Target: <code>${escapeHtml(m.target || '')}</code> · Reason: ${escapeHtml(m.reason || '')}</div>
      ${notes.length ? `<div class="meta-line" style="color:var(--warn);margin-top:6px;">ℹ️ ${notes.map(escapeHtml).join('<br>ℹ️ ')}</div>` : ''}`;

    // Step 3: Live Proxy Chain
    const hops = [
      { name: 'App (t3code)', type: `${(inp.network||'tcp').toUpperCase()}:${inp.port}`, detail: inp.host },
      { name: 'TUN (tun0)', type: 'strict-route', detail: 'Mihomo rule engine' },
      ...chain,
    ];
    if (m.target !== 'REJECT') {
      hops.push({ name: '🌐 Destination', type: 'egress', detail: (dns.resolved_ips && dns.resolved_ips[0]) || inp.host });
    }
    const hopsHtml = `<div class="trace-hops">${hops.map((h, i) => `
      ${i > 0 ? '<span class="trace-arrow">→</span>' : ''}
      <div class="trace-hop">
        <strong>${escapeHtml(h.name)}</strong>
        <small>${escapeHtml(h.type || '')}${h.detail ? ' · ' + escapeHtml(h.detail) : ''}</small>
      </div>`).join('')}</div>`;

    box.innerHTML = `
      <div class="trace-steps">
        <div class="trace-step ${dns.dns_error ? 'warn' : 'ok'}">
          <div style="font-weight:700;margin-bottom:8px;">1. DNS Resolution</div>
          ${dnsHtml}
        </div>
        <div class="trace-step ${matchState}">
          <div style="font-weight:700;margin-bottom:8px;">2. Matched Routing Rule</div>
          ${ruleHtml}
        </div>
        <div class="trace-step ${matchState}">
          <div style="font-weight:700;margin-bottom:4px;">3. Live Outbound Exit Chain</div>
          ${hopsHtml}
        </div>
      </div>`;
  } catch (err) {
    box.innerHTML = `<div class="chk-banner fail">❌ Trace error: ${escapeHtml(err.message || String(err))}</div>`;
  } finally {
    btn.disabled = false;
  }
}

function setBusy(b) {
  document.getElementById('btnValidate').disabled = b;
  document.getElementById('btnSave').disabled = b;
}

document.getElementById('editor').addEventListener('keydown', e => {
  if (e.key === 'Tab') {
    e.preventDefault();
    const s = e.target.selectionStart, end = e.target.selectionEnd;
    e.target.value = e.target.value.substring(0, s) + '  ' + e.target.value.substring(end);
    e.target.selectionStart = e.target.selectionEnd = s + 2;
  } else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
    e.preventDefault();
    saveAndApply();
  }
});

switchTab(tabFromLocation(), false);
loadState();
</script>
</body>
</html>
"""


class PanelHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return  # Keep container logs clean

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _is_allowed_host_and_origin(self, require_same_origin: bool = False) -> bool:
        host_port = os.environ.get("MIHOMO_PANEL_PORT", str(PANEL_PORT)).strip() or str(PANEL_PORT)
        allowed_hosts = {
            f"127.0.0.1:{PANEL_PORT}",
            f"localhost:{PANEL_PORT}",
            f"127.0.0.1:{host_port}",
            f"localhost:{host_port}",
        }
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host not in allowed_hosts:
            return False
        if require_same_origin:
            allowed_origins = {f"http://{h}" for h in allowed_hosts}
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin:
                return origin in allowed_origins
            referer = (self.headers.get("Referer") or "").strip().lower()
            if referer:
                return any(referer.startswith(o + "/") or referer == o for o in allowed_origins)
        return True

    def do_GET(self) -> None:
        if not self._is_allowed_host_and_origin(require_same_origin=False):
            self._send_json(403, {"ok": False, "error": "Forbidden host"})
            return
        parsed = urlparse(self.path)
        clean_path = parsed.path.rstrip("/") or "/"
        if clean_path in ("/", "/index.html", "/rules", "/proxies", "/port-forwarding", "/test", "/monitoring", "/history", "/security"):
            self._send_html(HTML_PAGE)
            return
        if parsed.path == "/api/state":
            self._send_json(200, _get_state())
            return
        if parsed.path == "/api/check":
            self._send_json(200, _run_security_checks())
            return
        if parsed.path == "/api/port-forwards":
            self._send_json(200, get_port_forwards_status(RULES_PATH))
            return
        if parsed.path == "/api/effective-config":
            self._send_json(200, {"ok": True, "config_yaml": _get_redacted_effective_config()})
            return
        if parsed.path == "/api/monitor":
            self._send_json(200, _get_monitor_snapshot())
            return
        if parsed.path == "/api/logs/stream":
            qs = parse_qs(parsed.query)
            level = (qs.get("level") or ["info"])[0].lower()
            if level not in ("debug", "info", "warning", "error"):
                level = "info"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            url = f"http://127.0.0.1:9090/logs?level={level}"
            req = urllib.request.Request(url, headers=_clash_headers())
            try:
                with urllib.request.urlopen(req, timeout=None) as resp:
                    for raw_line in resp:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        self.wfile.write(f"data: {line}\n\n".encode("utf-8"))
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                err_payload = json.dumps({"type": "error", "payload": f"Log stream ended: {exc}"})
                try:
                    self.wfile.write(f"data: {err_payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    pass
            return
        if parsed.path == "/api/diff":
            qs = parse_qs(parsed.query)
            snap_id = (qs.get("id") or [""])[0]
            snap_file = HISTORY_DIR / f"{Path(snap_id).name}.json"
            if not snap_id or not snap_file.is_file():
                self._send_json(404, {"ok": False, "error": "Snapshot not found"})
                return
            snap = json.loads(snap_file.read_text(encoding="utf-8"))
            current = _read_rules_text()
            diff_lines = difflib.unified_diff(
                snap.get("content", "").splitlines(),
                current.splitlines(),
                fromfile=f"snapshot/{snap['timestamp']}",
                tofile="current/rules.yaml",
                lineterm="",
            )
            self._send_json(200, {"ok": True, "diff": "\n".join(diff_lines)})
            return
        if parsed.path == "/health":
            self._send_json(200, {"ok": True})
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        if not self._is_allowed_host_and_origin(require_same_origin=True):
            self._send_json(403, {"ok": False, "error": "Forbidden cross-origin request"})
            return
        parsed = urlparse(self.path)
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
            return

        if parsed.path == "/api/validate":
            content = str(body.get("content", ""))
            ok, out, meta, tmp_dir = _validate_candidate(content)
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            if ok:
                self._send_json(200, {"ok": True, "validation": out, "meta": meta})
            else:
                self._send_json(400, {"ok": False, "error": out})
            return

        if parsed.path == "/api/save":
            content = str(body.get("content", ""))
            message = str(body.get("message", "")).strip() or "Updated rules via web panel"
            status, payload = _apply_rules(content, "save", message)
            self._send_json(status, payload)
            return

        if parsed.path == "/api/import-proxy":
            status, payload = _import_proxy_or_sub(body)
            self._send_json(status, payload)
            return

        if parsed.path == "/api/remove-custom":
            status, payload = _remove_custom_item(
                str(body.get("kind", "")).strip(),
                str(body.get("name", "")).strip(),
            )
            self._send_json(status, payload)
            return

        if parsed.path == "/api/update-custom":
            status, payload = _update_custom_item(
                str(body.get("kind", "")).strip(),
                str(body.get("orig_name", "")).strip(),
                str(body.get("new_name", "")).strip(),
                str(body.get("yaml_text", "")),
            )
            self._send_json(status, payload)
            return

        if parsed.path == "/api/rules/update":
            rules_list = body.get("rules")
            if not isinstance(rules_list, list):
                self._send_json(400, {"ok": False, "error": "'rules' must be a list"})
                return
            status, payload = _update_rules_list(rules_list, str(body.get("message", "")))
            self._send_json(status, payload)
            return

        if parsed.path == "/api/auto-rule/toggle":
            status, payload = _toggle_auto_rule(
                str(body.get("rule", "")),
                bool(body.get("enabled", True)),
                bool(body.get("convert_to_custom", False)),
            )
            self._send_json(status, payload)
            return

        if parsed.path == "/api/connections/close":
            status, payload = _close_connection(str(body.get("id", "")).strip())
            self._send_json(status, payload)
            return

        if parsed.path == "/api/monitor/clear-history":
            _clear_requested_history()
            self._send_json(200, {"ok": True})
            return

        if parsed.path == "/api/rule-test":
            status, payload = _run_rule_test(body)
            self._send_json(status, payload)
            return

        if parsed.path == "/api/test-proxy":
            status, payload = _test_proxy_item(
                str(body.get("kind", "")).strip(),
                str(body.get("name", "")).strip(),
            )
            self._send_json(status, payload)
            return

        if parsed.path == "/api/port-forwards/add":
            status, payload = _add_port_forward(body)
            self._send_json(status, payload)
            return

        if parsed.path == "/api/port-forwards/toggle":
            try:
                idx = int(body.get("index"))
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid index"})
                return
            status, payload = _toggle_port_forward(idx, bool(body.get("enabled", True)))
            self._send_json(status, payload)
            return

        if parsed.path == "/api/port-forwards/delete":
            try:
                idx = int(body.get("index"))
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid index"})
                return
            status, payload = _delete_port_forward(idx)
            self._send_json(status, payload)
            return

        if parsed.path == "/api/rollback":
            snap_id = str(body.get("id", "")).strip()
            snap_file = HISTORY_DIR / f"{Path(snap_id).name}.json"
            if not snap_id or not snap_file.is_file():
                self._send_json(404, {"ok": False, "error": "Snapshot not found"})
                return
            snap = json.loads(snap_file.read_text(encoding="utf-8"))
            msg = f"Rollback to {snap.get('timestamp', snap_id)} ({snap.get('message', '')})"
            status, payload = _apply_rules(snap.get("content", ""), "rollback", msg)
            self._send_json(status, payload)
            return

        self._send_json(404, {"ok": False, "error": "Not found"})


def main() -> int:
    _ensure_initial_snapshot()
    threading.Thread(target=_request_tracker_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PANEL_PORT), PanelHandler)
    print(f"📝 Mihomo Rules & History Panel listening on 0.0.0.0:{PANEL_PORT}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
