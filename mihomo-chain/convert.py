#!/usr/bin/env python3
"""
Convert Clash/Mihomo YAML, Xray/V2Ray JSON, or share URIs → Mihomo proxy dicts (JSON list).
Handles:
- Native Clash / Mihomo YAML (with top-level `proxies:`)
- Sanaei panel JSON format (array of configs with flat settings)
- Standard Xray/V2Ray JSON configs
- Single or multi-line share URIs (plain text or base64-encoded):
  vless://, vmess://, trojan://, ss://, socks://, socks5://, ssh://
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from urllib.parse import parse_qs, unquote, urlsplit

import yaml

URI_SCHEMES = (
    "vless://",
    "vmess://",
    "trojan://",
    "ss://",
    "socks://",
    "socks5://",
    "ssh://",
)

SSH_URI_DEFAULT_KEY = os.environ.get("SSH_URI_KEY_PATH", "/etc/mihomo/ssh-key")
SKIP_PROTOCOLS = {"freedom", "blackhole", "dns", "loopback"}


def decode_base64(data: str) -> str:
    cleaned = "".join(data.strip().split())
    padding = (-len(cleaned)) % 4
    cleaned += "=" * padding
    try:
        return base64.urlsafe_b64decode(cleaned).decode("utf-8")
    except Exception:
        return base64.b64decode(cleaned).decode("utf-8")


def _resolve_proxy_host(host: str) -> str:
    if host.lower() in ("127.0.0.1", "localhost", "::1"):
        print(
            f"🔁 Rewriting loopback proxy host {host} → host.docker.internal",
            file=sys.stderr,
        )
        return "host.docker.internal"
    return host


def _sanitize_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[\r\n,]+", " ", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or fallback


def _qget(params: dict[str, list[str]], *keys: str, default: str = "") -> str:
    for key in keys:
        vals = params.get(key)
        if vals and vals[0]:
            return vals[0]
    return default


def _apply_mihomo_transport(proxy: dict, net: str, path: str, host: str, header_type: str = "", service_name: str = "") -> None:
    net = (net or "tcp").lower()
    if net == "ws":
        proxy["network"] = "ws"
        ws_opts: dict = {}
        if path:
            ws_opts["path"] = path
        if host:
            ws_opts["headers"] = {"Host": host}
        if ws_opts:
            proxy["ws-opts"] = ws_opts
    elif net in ("httpupgrade", "xhttp", "splithttp"):
        proxy["network"] = "ws"
        ws_opts = {"v2ray-http-upgrade": True}
        if path:
            ws_opts["path"] = path
        if host:
            ws_opts["headers"] = {"Host": host}
        proxy["ws-opts"] = ws_opts
    elif net == "grpc":
        proxy["network"] = "grpc"
        svc = service_name or path
        if svc:
            proxy["grpc-opts"] = {"grpc-service-name": svc}
    elif net == "h2":
        proxy["network"] = "h2"
        h2_opts: dict = {}
        if path:
            h2_opts["path"] = path
        if host:
            h2_opts["host"] = [h.strip() for h in host.split(",") if h.strip()]
        if h2_opts:
            proxy["h2-opts"] = h2_opts
    elif net == "http" or (net == "tcp" and header_type == "http"):
        proxy["network"] = "http"
        http_opts: dict = {}
        if path:
            http_opts["path"] = [path] if isinstance(path, str) else path
        if host:
            hosts = [h.strip() for h in host.split(",") if h.strip()] if isinstance(host, str) else host
            http_opts["headers"] = {"Host": hosts}
        if http_opts:
            proxy["http-opts"] = http_opts


# ─── Xray JSON converters ────────────────────────────────────────────────────

def _extract_server_info(outbound: dict) -> tuple[str, int, str]:
    settings = outbound.get("settings", {})
    protocol = outbound.get("protocol", "")
    if "vnext" in settings:
        vnext = settings["vnext"][0]
        users = vnext.get("users", [{}])[0]
        return vnext["address"], int(vnext["port"]), users.get("id", "")
    if "servers" in settings:
        server = settings["servers"][0]
        pwd_key = "password" if protocol in ("trojan", "shadowsocks") else "id"
        return server["address"], int(server["port"]), server.get(pwd_key, "")
    if "address" in settings:
        return (
            settings["address"],
            int(settings.get("port", 443)),
            settings.get("id", settings.get("password", "")),
        )
    raise ValueError(f"Cannot extract server info from: {json.dumps(settings)[:200]}")


def _apply_xray_tls(proxy: dict, stream: dict, fallback_sni: str, is_trojan: bool = False) -> None:
    security = stream.get("security", "none")
    if security == "tls":
        tls_s = stream.get("tlsSettings", {})
        if not is_trojan:
            proxy["tls"] = True
        sni = tls_s.get("serverName") or fallback_sni
        if sni:
            proxy["sni" if is_trojan else "servername"] = sni
        if tls_s.get("alpn"):
            proxy["alpn"] = tls_s["alpn"]
        if tls_s.get("fingerprint"):
            proxy["client-fingerprint"] = tls_s["fingerprint"]
        if tls_s.get("allowInsecure"):
            proxy["skip-cert-verify"] = True
    elif security == "reality":
        real_s = stream.get("realitySettings", {})
        if not is_trojan:
            proxy["tls"] = True
        sni = real_s.get("serverName") or fallback_sni
        if sni:
            proxy["sni" if is_trojan else "servername"] = sni
        proxy["reality-opts"] = {
            "public-key": real_s.get("publicKey", ""),
            "short-id": real_s.get("shortId", ""),
        }
        if real_s.get("fingerprint"):
            proxy["client-fingerprint"] = real_s["fingerprint"]


def _apply_xray_transport(proxy: dict, stream: dict) -> None:
    net = stream.get("network", "tcp")
    if net == "ws":
        ws = stream.get("wsSettings", {})
        _apply_mihomo_transport(proxy, "ws", ws.get("path", ""), ws.get("headers", {}).get("Host", ""))
    elif net in ("xhttp", "splithttp", "httpupgrade"):
        xh = stream.get("httpupgradeSettings", stream.get("xhttpSettings", stream.get("splithttpSettings", {})))
        _apply_mihomo_transport(proxy, "httpupgrade", xh.get("path", ""), xh.get("host", ""))
    elif net == "grpc":
        grpc = stream.get("grpcSettings", {})
        _apply_mihomo_transport(proxy, "grpc", "", "", service_name=grpc.get("serviceName", ""))
    elif net in ("h2", "http"):
        h2 = stream.get("httpSettings", {})
        host = h2.get("host", "")
        if isinstance(host, list):
            host = ",".join(host)
        _apply_mihomo_transport(proxy, net, h2.get("path", ""), host)
    elif net == "tcp":
        header = stream.get("tcpSettings", {}).get("header", {})
        if header.get("type") == "http":
            req = header.get("request", {})
            path = req.get("path", "")
            if isinstance(path, list):
                path = path[0] if path else ""
            host = req.get("headers", {}).get("Host", "")
            if isinstance(host, list):
                host = ",".join(host)
            _apply_mihomo_transport(proxy, "tcp", path, host, header_type="http")


def convert_xray_outbound(ob: dict, name: str) -> dict | None:
    proto = ob.get("protocol", "")
    if proto in SKIP_PROTOCOLS:
        return None
    stream = ob.get("streamSettings", {})
    settings = ob.get("settings", {})

    if proto == "vless":
        addr, port, uuid = _extract_server_info(ob)
        p: dict = {"name": name, "type": "vless", "server": _resolve_proxy_host(addr), "port": port, "uuid": uuid, "udp": True}
        flow = settings.get("flow", "")
        if not flow and "vnext" in settings:
            flow = settings["vnext"][0].get("users", [{}])[0].get("flow", "")
        if flow:
            p["flow"] = flow
        _apply_xray_tls(p, stream, addr)
        _apply_xray_transport(p, stream)
        return p

    if proto == "vmess":
        addr, port, uuid = _extract_server_info(ob)
        p = {
            "name": name,
            "type": "vmess",
            "server": _resolve_proxy_host(addr),
            "port": port,
            "uuid": uuid,
            "alterId": int(settings.get("alterId", 0)),
            "cipher": settings.get("security", "auto"),
            "udp": True,
        }
        _apply_xray_tls(p, stream, addr)
        _apply_xray_transport(p, stream)
        return p

    if proto == "trojan":
        addr, port, password = _extract_server_info(ob)
        p = {"name": name, "type": "trojan", "server": _resolve_proxy_host(addr), "port": port, "password": password, "udp": True}
        _apply_xray_tls(p, stream, addr, is_trojan=True)
        _apply_xray_transport(p, stream)
        return p

    if proto == "shadowsocks":
        srv = settings["servers"][0] if "servers" in settings else settings
        return {
            "name": name,
            "type": "ss",
            "server": _resolve_proxy_host(srv.get("address", "")),
            "port": int(srv.get("port", 443)),
            "cipher": srv.get("method", "aes-256-gcm"),
            "password": srv.get("password", ""),
            "udp": True,
        }

    if proto == "socks":
        srv = settings["servers"][0] if "servers" in settings else settings
        p = {
            "name": name,
            "type": "socks5",
            "server": _resolve_proxy_host(srv.get("address", "")),
            "port": int(srv.get("port", 1080)),
            "udp": True,
        }
        users = srv.get("users") or []
        user = users[0] if users else {}
        username = user.get("user") or srv.get("user") or srv.get("username") or ""
        password = user.get("pass") or srv.get("pass") or srv.get("password") or ""
        if username:
            p["username"] = username
        if password:
            p["password"] = password
        return p

    print(f"⚠️  Skipping unsupported protocol: {proto}", file=sys.stderr)
    return None


def convert_xray_config(data: dict | list) -> list[dict]:
    proxies = []
    if isinstance(data, list):
        for i, cfg in enumerate(data):
            if not isinstance(cfg, dict):
                continue
            remark = cfg.get("remarks", "")
            for ob in cfg.get("outbounds", []):
                try:
                    p = convert_xray_outbound(ob, _sanitize_name(remark, f"proxy-{i}"))
                    if p:
                        proxies.append(p)
                except Exception as e:
                    print(f"⚠️  Error converting [{i}]: {e}", file=sys.stderr)
        return proxies

    for i, ob in enumerate(data.get("outbounds", [])):
        try:
            p = convert_xray_outbound(ob, _sanitize_name(ob.get("tag", ""), f"proxy-{i}"))
            if p:
                proxies.append(p)
        except Exception as e:
            print(f"⚠️  Error converting [{i}]: {e}", file=sys.stderr)
    return proxies


# ─── Share URI converters ────────────────────────────────────────────────────

def _apply_uri_tls(proxy: dict, params: dict[str, list[str]], default_sec: str, fallback_sni: str, is_trojan: bool = False) -> None:
    sec = _qget(params, "security", default=default_sec).lower()
    if sec in ("", "none"):
        return
    sni = _qget(params, "sni", "peer", "host", default=fallback_sni)
    fp = _qget(params, "fp", "fingerprint")
    alpn_raw = _qget(params, "alpn")
    alpn = [a.strip() for a in alpn_raw.split(",") if a.strip()] if alpn_raw else []
    insecure = _qget(params, "allowInsecure", "insecure").lower() in ("1", "true", "yes")

    if not is_trojan:
        proxy["tls"] = True
    if sni:
        proxy["sni" if is_trojan else "servername"] = sni
    if alpn:
        proxy["alpn"] = alpn
    if fp:
        proxy["client-fingerprint"] = fp
    if insecure:
        proxy["skip-cert-verify"] = True
    if sec == "reality":
        proxy["reality-opts"] = {
            "public-key": _qget(params, "pbk", "publicKey"),
            "short-id": _qget(params, "sid", "shortId"),
        }


def parse_vless_uri(uri: str, fallback: str) -> dict:
    parsed = urlsplit(uri)
    if not parsed.hostname or not parsed.username:
        raise ValueError("Missing host or UUID in vless URI")
    params = parse_qs(parsed.query, keep_blank_values=False)
    name = _sanitize_name(unquote(parsed.fragment), fallback)
    p: dict = {
        "name": name,
        "type": "vless",
        "server": _resolve_proxy_host(parsed.hostname),
        "port": parsed.port or 443,
        "uuid": unquote(parsed.username),
        "udp": True,
    }
    flow = _qget(params, "flow")
    if flow:
        p["flow"] = flow
    _apply_uri_tls(p, params, "none", parsed.hostname)
    _apply_mihomo_transport(
        p,
        _qget(params, "type", "net", default="tcp"),
        _qget(params, "path"),
        _qget(params, "host"),
        _qget(params, "headerType"),
        _qget(params, "serviceName"),
    )
    return p


def parse_trojan_uri(uri: str, fallback: str) -> dict:
    parsed = urlsplit(uri)
    if not parsed.hostname or not parsed.username:
        raise ValueError("Missing host or password in trojan URI")
    params = parse_qs(parsed.query, keep_blank_values=False)
    name = _sanitize_name(unquote(parsed.fragment), fallback)
    p: dict = {
        "name": name,
        "type": "trojan",
        "server": _resolve_proxy_host(parsed.hostname),
        "port": parsed.port or 443,
        "password": unquote(parsed.username),
        "udp": True,
    }
    _apply_uri_tls(p, params, "tls", parsed.hostname, is_trojan=True)
    _apply_mihomo_transport(
        p,
        _qget(params, "type", "net", default="tcp"),
        _qget(params, "path"),
        _qget(params, "host"),
        _qget(params, "headerType"),
        _qget(params, "serviceName"),
    )
    return p


def parse_vmess_uri(uri: str, fallback: str) -> dict:
    payload = uri[len("vmess://"):].split("#", 1)[0].strip()
    data = json.loads(decode_base64(payload))
    server = data.get("add", "")
    if not server:
        raise ValueError("Missing 'add' in vmess URI")
    name = _sanitize_name(str(data.get("ps", "")), fallback)
    p: dict = {
        "name": name,
        "type": "vmess",
        "server": _resolve_proxy_host(server),
        "port": int(data.get("port", 443)),
        "uuid": data.get("id", ""),
        "alterId": int(data.get("aid") or 0),
        "cipher": data.get("scy") or "auto",
        "udp": True,
    }
    params: dict[str, list[str]] = {}
    if str(data.get("tls", "")).lower() == "tls":
        params["security"] = ["tls"]
    for k, target in (("sni", "sni"), ("alpn", "alpn"), ("fp", "fp")):
        if data.get(k):
            params[target] = [str(data[k])]
    _apply_uri_tls(p, params, "none", server)
    _apply_mihomo_transport(
        p,
        str(data.get("net") or "tcp"),
        str(data.get("path") or ""),
        str(data.get("host") or ""),
        str(data.get("type") or ""),
        str(data.get("path") or ""),
    )
    return p


def parse_ss_uri(uri: str, fallback: str) -> dict:
    rest = uri[len("ss://"):]
    body, frag = (rest.split("#", 1) + [""])[:2]
    body = body.split("?", 1)[0].strip()
    name = _sanitize_name(unquote(frag), fallback)

    if "@" in body:
        userinfo, hostport = body.rsplit("@", 1)
        userinfo = unquote(userinfo)
        if ":" in userinfo:
            method, password = userinfo.split(":", 1)
        else:
            method, password = decode_base64(userinfo).split(":", 1)
    else:
        decoded = decode_base64(body)
        creds, hostport = decoded.rsplit("@", 1)
        method, password = creds.split(":", 1)

    hp = urlsplit(f"//{hostport}")
    if not hp.hostname or not hp.port:
        raise ValueError(f"Invalid host:port in Shadowsocks URI: {hostport!r}")
    return {
        "name": name,
        "type": "ss",
        "server": _resolve_proxy_host(hp.hostname),
        "port": hp.port,
        "cipher": method,
        "password": password,
        "udp": True,
    }


def parse_socks_uri(uri: str, fallback: str) -> dict:
    _, rest = uri.split("://", 1)
    body, frag = (rest.split("#", 1) + [""])[:2]
    body = body.split("?", 1)[0].strip()
    name = _sanitize_name(unquote(frag), fallback)

    username, password = "", ""
    if "@" in body:
        userinfo, hostport = body.rsplit("@", 1)
        userinfo = unquote(userinfo)
        if ":" in userinfo:
            username, password = userinfo.split(":", 1)
        else:
            try:
                dec = decode_base64(userinfo)
                username, password = dec.split(":", 1) if ":" in dec else (userinfo, "")
            except Exception:
                username = userinfo
    else:
        hostport = body if ":" in body else decode_base64(body).strip()
        if "@" in hostport:
            creds, hostport = hostport.rsplit("@", 1)
            username, password = creds.split(":", 1) if ":" in creds else (creds, "")

    hp = urlsplit(f"//{hostport}")
    if not hp.hostname or not hp.port:
        raise ValueError(f"Invalid host:port in SOCKS URI: {hostport!r}")
    p: dict = {
        "name": name,
        "type": "socks5",
        "server": _resolve_proxy_host(hp.hostname),
        "port": hp.port,
        "udp": True,
    }
    if username:
        p["username"] = username
    if password:
        p["password"] = password
    return p


def parse_ssh_uri(uri: str, fallback: str) -> dict:
    parsed = urlsplit(uri)
    if not parsed.hostname or not parsed.username:
        raise ValueError("Missing host or user in SSH URI")
    params = parse_qs(parsed.query)
    name = _sanitize_name(unquote(parsed.fragment), fallback)
    p: dict = {
        "name": name,
        "type": "ssh",
        "server": _resolve_proxy_host(parsed.hostname),
        "port": parsed.port or 22,
        "username": unquote(parsed.username),
    }
    if parsed.password:
        p["password"] = unquote(parsed.password)
    else:
        p["private-key"] = _qget(params, "key", "private-key", default=SSH_URI_DEFAULT_KEY)
    host_key = _qget(params, "host_key", "hostkey")
    if host_key:
        p["host-key"] = [host_key]
    return p


URI_PARSERS = {
    "vless://": parse_vless_uri,
    "vmess://": parse_vmess_uri,
    "trojan://": parse_trojan_uri,
    "ss://": parse_ss_uri,
    "socks://": parse_socks_uri,
    "socks5://": parse_socks_uri,
    "ssh://": parse_ssh_uri,
}


def extract_uris(text: str) -> list[str]:
    tokens = [tok.strip() for tok in text.split() if tok.strip()]
    direct = [t for t in tokens if t.lower().startswith(URI_SCHEMES)]
    if direct:
        return direct
    try:
        decoded = decode_base64(text)
    except Exception:
        return []
    return [t for t in decoded.split() if t.strip().lower().startswith(URI_SCHEMES)]


def deduplicate_and_rename(proxies: list[dict], prefix: str = "") -> list[dict]:
    seen_endpoints = set()
    used_names: set[str] = set()
    result = []
    for i, p in enumerate(proxies):
        if not isinstance(p, dict) or not p.get("type") or not p.get("server"):
            continue
        key = (p.get("type"), p.get("server"), int(p.get("port", 0)), p.get("uuid", p.get("password", "")))
        if key in seen_endpoints:
            continue
        seen_endpoints.add(key)

        base = _sanitize_name(str(p.get("name", "")), f"proxy-{i}")
        if prefix and not base.startswith(prefix):
            base = f"{prefix}{base}"
        name = base
        idx = 2
        while name in used_names:
            name = f"{base}-{idx}"
            idx += 1
        used_names.add(name)
        p = dict(p)
        p["name"] = name
        result.append(p)
    return result


def main() -> int:
    if len(sys.argv) < 3:
        print(f"Usage: {sys.argv[0]} <input_file> <output_json>", file=sys.stderr)
        return 1

    input_path, output_path = sys.argv[1], sys.argv[2]
    prefix = os.environ.get("NAME_PREFIX", "")

    with open(input_path, encoding="utf-8", errors="replace") as f:
        raw = f.read().strip()

    if not raw:
        print("❌ Input config is empty", file=sys.stderr)
        return 1

    proxies: list[dict] = []

    # 1. Try JSON (Xray / V2Ray / Sanaei panel)
    if raw[0] in "{[":
        try:
            data = json.loads(raw)
            proxies = convert_xray_config(data)
            if proxies:
                print(f"✅ Parsed {len(proxies)} proxy(s) from Xray/V2Ray JSON", file=sys.stderr)
        except json.JSONDecodeError:
            pass

    # 2. Try Share URIs (plain or base64)
    if not proxies:
        uris = extract_uris(raw)
        if uris:
            for i, u in enumerate(uris):
                lower = u.lower()
                for scheme, fn in URI_PARSERS.items():
                    if lower.startswith(scheme):
                        try:
                            proxies.append(fn(u, f"proxy-{i}"))
                        except Exception as e:
                            print(f"⚠️  Error parsing URI [{i}]: {e}", file=sys.stderr)
                        break
            if proxies:
                print(f"✅ Parsed {len(proxies)} proxy(s) from URI list", file=sys.stderr)

    # 3. Try Clash / Mihomo YAML
    if not proxies:
        try:
            ydata = yaml.safe_load(raw)
            if isinstance(ydata, dict) and isinstance(ydata.get("proxies"), list):
                proxies = [p for p in ydata["proxies"] if isinstance(p, dict)]
                for p in proxies:
                    if isinstance(p.get("server"), str):
                        p["server"] = _resolve_proxy_host(p["server"])
                if proxies:
                    print(f"✅ Parsed {len(proxies)} proxy(s) from Clash/Mihomo YAML", file=sys.stderr)
        except Exception as e:
            print(f"⚠️  YAML parse error: {e}", file=sys.stderr)

    proxies = deduplicate_and_rename(proxies, prefix=prefix)
    if not proxies:
        print("❌ No valid proxies could be parsed from input", file=sys.stderr)
        return 1

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(proxies, f, indent=2, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
