#!/usr/bin/env bash
set -u

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT_DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT_DIR/.env"
  set +a
fi

SOCKS_PORT="${SOCKS_PORT:-1080}"
T3_PORT="${T3_PORT:-3773}"
BROWSER_PORT="${BROWSER_PORT:-6080}"
CLASH_API_PORT="${CLASH_API_PORT:-9090}"
MIHOMO_PANEL_PORT="${MIHOMO_PANEL_PORT:-9091}"
CLASH_API_SECRET="${CLASH_API_SECRET:-}"

# Colors
if [ -t 1 ]; then
  C_RESET=$'\033[0m'
  C_BOLD=$'\033[1m'
  C_DIM=$'\033[2m'
  C_CYAN=$'\033[36m'
  C_GREEN=$'\033[32m'
  C_YELLOW=$'\033[33m'
  C_RED=$'\033[31m'
  C_BLUE=$'\033[34m'
else
  C_RESET=""; C_BOLD=""; C_DIM=""; C_CYAN=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_BLUE=""
fi

PASS=0
WARN=0
FAIL=0

ok()   { PASS=$((PASS + 1)); printf "  ${C_GREEN}✔${C_RESET}  %-24s %s\n" "$1" "$2"; }
warn() { WARN=$((WARN + 1)); printf "  ${C_YELLOW}⚠${C_RESET}  %-24s %s\n" "$1" "$2"; }
fail() { FAIL=$((FAIL + 1)); printf "  ${C_RED}✘${C_RESET}  %-24s %s\n" "$1" "$2"; }
sec()  { printf "\n${C_BOLD}${C_CYAN}▸ %s${C_RESET}\n" "$1"; }

printf "\n${C_BOLD}${C_BLUE}╔══════════════════════════════════════════════════════════════╗${C_RESET}\n"
printf "${C_BOLD}${C_BLUE}║   🛡️  T3 Code Isolated Workspace — Health & Leak Check       ║${C_RESET}\n"
printf "${C_BOLD}${C_BLUE}╚══════════════════════════════════════════════════════════════╝${C_RESET}\n"

# ── 1. Containers ─────────────────────────────────────────────────────────────
sec "Containers"
MIHOMO_STATE=$(docker inspect -f '{{.State.Status}}{{if .State.Health}} ({{.State.Health.Status}}){{end}}' mihomo 2>/dev/null || echo "missing")
T3_STATE=$(docker inspect -f '{{.State.Status}}' t3code 2>/dev/null || echo "missing")

if [[ "$MIHOMO_STATE" == running*healthy* ]]; then
  ok "mihomo" "${C_GREEN}${MIHOMO_STATE}${C_RESET}"
else
  fail "mihomo" "${C_RED}${MIHOMO_STATE}${C_RESET}"
fi

if [ "$T3_STATE" = "running" ]; then
  ok "t3code" "${C_GREEN}${T3_STATE}${C_RESET}"
else
  fail "t3code" "${C_RED}${T3_STATE}${C_RESET}"
fi

# ── 2. Tunnel, Exit IP & DNS Leak Check ───────────────────────────────────────
sec "Tunnel, Exit IP & DNS"
SOCKS_IP=$(curl -s --max-time 8 --socks5-hostname "127.0.0.1:${SOCKS_PORT}" https://api.ipify.org 2>/dev/null || true)
T3_IP=$(docker exec t3code curl -s --max-time 8 https://api.ipify.org 2>/dev/null || true)
TUN_IP=$(docker exec t3code curl -s --noproxy "*" --max-time 8 https://api.ipify.org 2>/dev/null || true)

if [ -n "$SOCKS_IP" ]; then
  ok "Host SOCKS5 (:${SOCKS_PORT})" "${C_BOLD}${SOCKS_IP}${C_RESET}"
else
  fail "Host SOCKS5 (:${SOCKS_PORT})" "Unreachable"
fi

if [ -n "$T3_IP" ] && [ "$T3_IP" = "$SOCKS_IP" ]; then
  ok "Container IP (t3code)" "${C_BOLD}${T3_IP}${C_RESET} ${C_DIM}(matches SOCKS5)${C_RESET}"
elif [ -n "$T3_IP" ]; then
  warn "Container IP (t3code)" "${C_YELLOW}${T3_IP}${C_RESET} (differs from SOCKS5: ${SOCKS_IP:-none})"
else
  fail "Container IP (t3code)" "Unreachable"
fi

if [ -n "$TUN_IP" ] && [ "$TUN_IP" = "$T3_IP" ]; then
  ok "Transparent TUN" "${C_BOLD}${TUN_IP}${C_RESET} ${C_DIM}(--noproxy '*')${C_RESET}"
else
  fail "Transparent TUN" "${TUN_IP:-Failed}"
fi

GEO_JSON=$(docker exec t3code curl -s --max-time 8 https://ipinfo.io/json 2>/dev/null || true)
EXIT_CITY=$(printf '%s' "$GEO_JSON" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("city",""))' 2>/dev/null || true)
EXIT_CC=$(printf '%s' "$GEO_JSON" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("country",""))' 2>/dev/null || true)
EXIT_ORG=$(printf '%s' "$GEO_JSON" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("org",""))' 2>/dev/null || true)
EXIT_TZ=$(printf '%s' "$GEO_JSON" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("timezone",""))' 2>/dev/null || true)

if [ -n "$EXIT_CC" ]; then
  ok "Exit Geo & ISP" "${EXIT_CITY}, ${EXIT_CC} · ${C_DIM}${EXIT_ORG}${C_RESET}"
else
  warn "Exit Geo & ISP" "Could not query ipinfo.io"
fi

RESOLV_NS=$(docker exec t3code awk '/^nameserver/{print $2}' /etc/resolv.conf 2>/dev/null | paste -sd, - || true)
EDNS_JSON=$(docker exec t3code curl -sL --max-time 8 https://edns.ip-api.com/json 2>/dev/null || true)
DNS_IP=$(printf '%s' "$EDNS_JSON" | python3 -c 'import sys,json; d=json.load(sys.stdin).get("dns",{}); print(d.get("ip",""))' 2>/dev/null || true)
DNS_GEO=$(printf '%s' "$EDNS_JSON" | python3 -c 'import sys,json; d=json.load(sys.stdin).get("dns",{}); print(d.get("geo",""))' 2>/dev/null || true)

if [ -n "$DNS_IP" ] && [ "$RESOLV_NS" = "1.1.1.1" ]; then
  ok "DNS Resolver (Live)" "${C_BOLD}${DNS_IP}${C_RESET} ${C_DIM}(${DNS_GEO} · resolv=${RESOLV_NS})${C_RESET}"
elif [ "$RESOLV_NS" = "1.1.1.1" ]; then
  warn "DNS Resolver" "resolv.conf=${RESOLV_NS} (live edns probe timed out)"
else
  fail "DNS Resolver" "resolv.conf=${RESOLV_NS:-empty} (expected 1.1.1.1)"
fi

# ── 3. Isolation, Kill-Switch & Environment ───────────────────────────────────
sec "Isolation, Kill-Switch & Environment"
T3_NET_INFO=$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}={{$v.IPAddress}} {{end}}' t3code 2>/dev/null || true)
T3_GW=$(docker exec t3code ip route 2>/dev/null | awk '/^default/{print $3; exit}' || true)
IS_INTERNAL=$(docker network inspect claude-workspace_t3_isolated -f '{{.Internal}}' 2>/dev/null || echo "false")

if [ "$IS_INTERNAL" = "true" ] && [ -n "$T3_GW" ]; then
  ok "Isolated Network" "${T3_NET_INFO% } ${C_DIM}(internal=true · gw=${T3_GW})${C_RESET}"
else
  fail "Isolated Network" "internal=${IS_INTERNAL}, gw=${T3_GW:-none}, nets=${T3_NET_INFO}"
fi

PF_JSON=$(curl -s --max-time 5 "http://127.0.0.1:${MIHOMO_PANEL_PORT}/api/port-forwards" 2>/dev/null || true)
FW_DROP=$(printf '%s' "$PF_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("firewall_drop",False))' 2>/dev/null || echo "False")
TUN_RULE=$(printf '%s' "$PF_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("tun_route_rule",False))' 2>/dev/null || echo "False")

if [ "$FW_DROP" = "True" ] && [ "$TUN_RULE" = "True" ]; then
  ok "Gateway Kill-Switch" "FORWARD DROP + TUN policy route active"
else
  fail "Gateway Kill-Switch" "FORWARD_DROP=${FW_DROP}, TUN_RULE=${TUN_RULE}"
fi

IPV6_T3=$(docker exec t3code cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo "?")
IPV6_MH=$(docker exec mihomo cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo "?")
if [ "$IPV6_T3" = "1" ] && [ "$IPV6_MH" = "1" ]; then
  ok "IPv6 Disabled" "t3code=1 · mihomo=1"
else
  fail "IPv6 Disabled" "t3code=${IPV6_T3} · mihomo=${IPV6_MH}"
fi

T3_TZ=$(docker exec t3code sh -c 'printf "%s" "${TZ:-unset}"' 2>/dev/null || echo "unset")
T3_DATE=$(docker exec t3code date "+%Y-%m-%d %H:%M %Z %z" 2>/dev/null || echo "?")
if [ -n "$EXIT_TZ" ] && [ "$T3_TZ" = "$EXIT_TZ" ]; then
  ok "Timezone" "${T3_TZ} ${C_DIM}(${T3_DATE} · matches exit)${C_RESET}"
elif [ "$T3_TZ" != "unset" ]; then
  warn "Timezone" "${T3_TZ} (${T3_DATE}) — exit TZ is ${EXIT_TZ:-unknown}"
else
  fail "Timezone" "TZ is unset"
fi

# ── 4. Local Endpoints & Security ─────────────────────────────────────────────
sec "Local Endpoints & Security"
T3_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://127.0.0.1:${T3_PORT}" 2>/dev/null || echo "000")
if [ "$T3_CODE" = "200" ] || [ "$T3_CODE" = "302" ]; then
  ok "T3 Code Web UI" "http://127.0.0.1:${T3_PORT} ${C_DIM}(HTTP ${T3_CODE})${C_RESET}"
else
  fail "T3 Code Web UI" "http://127.0.0.1:${T3_PORT} (HTTP ${T3_CODE})"
fi

VNC_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://127.0.0.1:${BROWSER_PORT}/vnc.html" 2>/dev/null || echo "000")
if [ "$VNC_CODE" = "200" ]; then
  ok "Browser Live View" "http://127.0.0.1:${BROWSER_PORT} ${C_DIM}(HTTP ${VNC_CODE})${C_RESET}"
else
  fail "Browser Live View" "http://127.0.0.1:${BROWSER_PORT} (HTTP ${VNC_CODE})"
fi

if [ -n "$CLASH_API_SECRET" ]; then
  CLASH_VER=$(curl -s --max-time 5 -H "Authorization: Bearer ${CLASH_API_SECRET}" "http://127.0.0.1:${CLASH_API_PORT}/version" 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true)
  CLASH_UNAUTH=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://127.0.0.1:${CLASH_API_PORT}/version" 2>/dev/null || echo "000")
  if [ -n "$CLASH_VER" ] && [ "$CLASH_UNAUTH" = "401" ]; then
    ok "Mihomo Clash API" "http://127.0.0.1:${CLASH_API_PORT}/ui ${C_DIM}(${CLASH_VER} · Auth 🔒)${C_RESET}"
  else
    fail "Mihomo Clash API" "ver=${CLASH_VER:-err}, unauth_code=${CLASH_UNAUTH}"
  fi
else
  CLASH_VER=$(curl -s --max-time 5 "http://127.0.0.1:${CLASH_API_PORT}/version" 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true)
  if [ -n "$CLASH_VER" ]; then
    warn "Mihomo Clash API" "http://127.0.0.1:${CLASH_API_PORT}/ui (${CLASH_VER} · NO SECRET)"
  else
    fail "Mihomo Clash API" "Disabled or Unreachable"
  fi
fi

PANEL_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://127.0.0.1:${MIHOMO_PANEL_PORT}/health" 2>/dev/null || echo "000")
if [ "$PANEL_CODE" = "200" ]; then
  ok "Mihomo Rules Panel" "http://127.0.0.1:${MIHOMO_PANEL_PORT} ${C_DIM}(HTTP ${PANEL_CODE})${C_RESET}"
else
  fail "Mihomo Rules Panel" "http://127.0.0.1:${MIHOMO_PANEL_PORT} (HTTP ${PANEL_CODE})"
fi

# ── Summary ───────────────────────────────────────────────────────────────────
TOTAL=$((PASS + WARN + FAIL))
printf "\n${C_DIM}──────────────────────────────────────────────────────────────${C_RESET}\n"
if [ "$FAIL" -eq 0 ] && [ "$WARN" -eq 0 ]; then
  printf "  ${C_BOLD}${C_GREEN}✅ ALL CHECKS PASSED (${PASS}/${TOTAL})${C_RESET}\n\n"
  exit 0
elif [ "$FAIL" -eq 0 ]; then
  printf "  ${C_BOLD}${C_YELLOW}⚠️  PASSED WITH WARNINGS (${PASS} ok, ${WARN} warn)${C_RESET}\n\n"
  exit 0
else
  printf "  ${C_BOLD}${C_RED}❌ ${FAIL} CHECK(S) FAILED (${PASS} ok, ${WARN} warn, ${FAIL} fail)${C_RESET}\n\n"
  exit 1
fi
