#!/bin/sh
set -e

CONFIG_PATH="/etc/mihomo/config.yaml"
RULES_PATH="/etc/mihomo/rules.yaml"
HISTORY_DIR="/etc/mihomo/history"
TEMP_DIR="/tmp/mihomo-setup"
mkdir -p "$TEMP_DIR" "$(dirname "$CONFIG_PATH")" /etc/mihomo/cache "$HISTORY_DIR"

# ─── Normalize modes ────────────────────────────────────────
PROXY_MODE=$(printf '%s' "${PROXY_MODE:-sub}" | tr '[:upper:]' '[:lower:]')
case "$PROXY_MODE" in
  sub|subscription) PROXY_MODE="sub" ;;
  uri|single|config) PROXY_MODE="uri" ;;
  direct) PROXY_MODE="direct" ;;
  *)
    echo "❌ Invalid PROXY_MODE: '$PROXY_MODE' (expected: sub, uri, or direct)"
    exit 1
    ;;
esac

# EXIT_ENABLED defaults to true
EXIT_ENABLED_RAW=$(printf '%s' "${EXIT_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')
case "$EXIT_ENABLED_RAW" in
  false|0|no|off) EXIT_ENABLED="false" ;;
  *) EXIT_ENABLED="true" ;;
esac

SSH_KEY_PATH="${SSH_KEY_PATH:-/etc/mihomo/ssh-key}"
SUB_TEST_INTERVAL="${SUB_TEST_INTERVAL:-5m}"

CLASH_API_ENABLED_RAW=$(printf '%s' "${CLASH_API_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')
case "$CLASH_API_ENABLED_RAW" in
  false|0|no|off) CLASH_API_ENABLED="false" ;;
  *) CLASH_API_ENABLED="true" ;;
esac
CLASH_API_PORT="${CLASH_API_PORT:-9090}"
CLASH_API_SECRET="${CLASH_API_SECRET:-}"

MIHOMO_PANEL_ENABLED_RAW=$(printf '%s' "${MIHOMO_PANEL_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')
case "$MIHOMO_PANEL_ENABLED_RAW" in
  false|0|no|off) MIHOMO_PANEL_ENABLED="false" ;;
  *) MIHOMO_PANEL_ENABLED="true" ;;
esac
MIHOMO_PANEL_PORT="${MIHOMO_PANEL_PORT:-9091}"

# ─── Validate required env ──────────────────────────────────
if [ "$PROXY_MODE" = "sub" ] && [ -z "${SUB_URL:-}" ]; then
  echo "❌ Missing required env for PROXY_MODE=sub: SUB_URL"
  exit 1
fi

if [ "$PROXY_MODE" = "uri" ] && [ -z "${PROXY_URI:-}" ]; then
  echo "❌ Missing required env for PROXY_MODE=uri: PROXY_URI"
  exit 1
fi

if [ "$EXIT_ENABLED" = "true" ] && [ -z "${EXIT_URI:-}" ]; then
  echo "❌ Missing required env for EXIT_ENABLED=true: EXIT_URI"
  exit 1
fi

# ─── Security warnings if exitNode is disabled ──────────────
if [ "$EXIT_ENABLED" = "false" ]; then
  echo ""
  echo "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
  if [ "$PROXY_MODE" = "direct" ]; then
    echo "  🚨 CRITICAL WARNING: DIRECT MODE WITH EXIT_ENABLED=false!"
    echo "  ALL traffic goes directly from your real IP — YOUR IP WILL LEAK!"
  else
    echo "  ⚠️  WARNING: EXIT_ENABLED=false — exitNode is DISABLED!"
    echo "  Traffic exits directly from UPSTREAM without exitNode."
  fi
  echo "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
  echo ""
fi

# ─── Preserve original Docker DNS ───────────────────────────
if [ -f /tmp/resolv.conf.orig ]; then
  cat /tmp/resolv.conf.orig > /etc/resolv.conf
else
  cp /etc/resolv.conf /tmp/resolv.conf.orig
fi

# ─── Fetch & convert upstream proxies (if not direct) ───────
UPSTREAM_FILE=""
if [ "$PROXY_MODE" = "sub" ]; then
  echo "⬇️  Fetching upstream subscription..."
  wget -qO "$TEMP_DIR/sub.input" "$SUB_URL" 2>/dev/null || {
    echo "❌ Failed to fetch subscription from: $SUB_URL"
    exit 1
  }
  echo "🔄 Converting upstream subscription to Mihomo format..."
  python3 /convert.py "$TEMP_DIR/sub.input" "$TEMP_DIR/upstream.json"
  UPSTREAM_FILE="$TEMP_DIR/upstream.json"
elif [ "$PROXY_MODE" = "uri" ]; then
  echo "🔗 Parsing single upstream proxy (PROXY_URI)..."
  printf '%s\n' "$PROXY_URI" > "$TEMP_DIR/uri.input"
  python3 /convert.py "$TEMP_DIR/uri.input" "$TEMP_DIR/upstream.json"
  UPSTREAM_FILE="$TEMP_DIR/upstream.json"
else
  echo "➡️  PROXY_MODE=direct: skipping upstream proxy/subscription"
fi

# ─── Fetch & convert EXIT_URI (when EXIT_ENABLED=true) ──────
EXIT_FILE=""
if [ "$EXIT_ENABLED" = "true" ] && [ -n "${EXIT_URI:-}" ]; then
  case "$EXIT_URI" in
    http://*|https://*)
      echo "⬇️  Fetching exitNode subscription..."
      wget -qO "$TEMP_DIR/exit.input" "$EXIT_URI" 2>/dev/null || {
        echo "❌ Failed to fetch exitNode subscription from: $EXIT_URI"
        exit 1
      }
      ;;
    *)
      echo "🔗 Parsing exitNode config (EXIT_URI)..."
      printf '%s\n' "$EXIT_URI" > "$TEMP_DIR/exit.input"
      ;;
  esac
  NAME_PREFIX="exit-" python3 /convert.py "$TEMP_DIR/exit.input" "$TEMP_DIR/exit.json"
  EXIT_FILE="$TEMP_DIR/exit.json"
fi

# ─── Build final Mihomo YAML config (via shared build_config.py) ─
export PROXY_MODE EXIT_ENABLED SSH_KEY_PATH
export SUB_TEST_INTERVAL UPSTREAM_FILE EXIT_FILE CONFIG_PATH RULES_PATH HISTORY_DIR
export CLASH_API_ENABLED CLASH_API_PORT CLASH_API_SECRET

CHAIN_DESC=$(python3 /build_config.py --rules "$RULES_PATH" --output "$CONFIG_PATH")

EXIT_DESC=$(printf '%s\n' "$CHAIN_DESC" | sed -n 's/^EXIT_DESC://p')
FINAL_OUTBOUND=$(printf '%s\n' "$CHAIN_DESC" | sed -n 's/^FINAL://p')
USER_RULES_COUNT=$(printf '%s\n' "$CHAIN_DESC" | sed -n 's/^USER_RULES://p')
CHAIN_LINE=$(printf '%s\n' "$CHAIN_DESC" | grep -v -e '^EXIT_DESC:' -e '^FINAL:' -e '^USER_RULES:' || true)

echo ""
echo "═══════════════════════════════════════════"
echo "  ✅ Mihomo config built successfully"
echo "  ⚙️  Mode:       $PROXY_MODE"
if [ "$PROXY_MODE" = "sub" ]; then
  echo "  ⏱️  Test every: $SUB_TEST_INTERVAL"
fi
if [ "$EXIT_ENABLED" = "true" ]; then
  echo "  🔑 Exit node:  $EXIT_DESC"
else
  echo "  ⚠️  Exit node:  DISABLED (EXIT_ENABLED=false)"
fi
echo "  🛡️  Kill switch: strict-route=true, ipv6=off, MATCH,$FINAL_OUTBOUND"
echo "  🧭 DNS:        DoH (1.1.1.1 / 8.8.8.8) → #$FINAL_OUTBOUND (fake-ip)"
echo "  📜 Rules:      $USER_RULES_COUNT custom rule(s) from $RULES_PATH"
echo "  🔗 Chain:      $CHAIN_LINE"
if [ "$CLASH_API_ENABLED" = "true" ]; then
  CLASH_URL="http://127.0.0.1:$CLASH_API_PORT"
  if [ -f /etc/mihomo/ui/index.html ]; then
    CLASH_URL="$CLASH_URL/ui"
  fi
  if [ -n "$CLASH_API_SECRET" ]; then
    echo "  🎛️  Clash API:  $CLASH_URL (secret enabled)"
  else
    echo "  🎛️  Clash API:  $CLASH_URL"
  fi
fi
if [ "$MIHOMO_PANEL_ENABLED" = "true" ]; then
  echo "  📝 Rules Panel: http://127.0.0.1:$MIHOMO_PANEL_PORT"
fi
echo "═══════════════════════════════════════════"
echo ""

# ─── Validate config ──────────────────────────────────────
export SAFE_PATHS="/etc/mihomo"
echo "🔍 Validating Mihomo config..."
mihomo -t -d /etc/mihomo/cache -f "$CONFIG_PATH" && echo "✅ Config valid" || {
  echo "❌ Config validation failed (inspect $CONFIG_PATH inside container)"
  exit 1
}

# ─── Apply fail-closed gateway firewall & port forwards BEFORE starting mihomo ─
python3 /port_forward.py

# ─── Start Rules & History Web Panel (background) ─────────
if [ "$MIHOMO_PANEL_ENABLED" = "true" ]; then
  python3 /panel.py &
fi

# ─── Route container DNS through TUN so mihomo hijacks it ─
echo "nameserver 1.1.1.1" > /etc/resolv.conf

# ─── Run ──────────────────────────────────────────────────
echo "🚀 Starting mihomo..."
exec mihomo -d /etc/mihomo/cache -f "$CONFIG_PATH"
