SHELL := /bin/bash
.DEFAULT_GOAL := help

-include .env

COMPOSE           := docker compose
FIREFOX_PROFILE   := $(HOME)/ff-claude-profile
TIMEZONE          := $(or $(TZ),Europe/Helsinki)
SOCKS_PORT        := $(or $(SOCKS_PORT),1080)
T3_PORT           := $(or $(T3_PORT),3773)
BROWSER_PORT      := $(or $(BROWSER_PORT),6080)
CLASH_API_PORT    := $(or $(CLASH_API_PORT),9090)
MIHOMO_PANEL_PORT := $(or $(MIHOMO_PANEL_PORT),9091)

.PHONY: help setup sync-projects add-project remove-project projects reload-mihomo update-mihomo up build update versions down restart ps dashboard zashboard panel browser firefox pair claude claude-login codex-login opencode agy agy-login shell root-shell check logs logs-mihomo logs-t3 fix-perms

help: ## Show available commands
	@echo "T3 Code Workspace (Mihomo Clash Meta → Exit Node)"
	@echo ""
	@echo "Usage: make <target>"
	@echo ""
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

setup: ## Create .env from .env.example
	@if [ -f .env ]; then echo ".env already exists"; else cp .env.example .env && chmod 600 .env && echo "created .env — edit it"; fi

sync-projects: ## Generate docker-compose.override.yaml from PROJECTS in .env
	@python3 scripts/sync-projects.py

add-project: ## Add host folder(s) to PROJECTS, create if missing, remount (make add-project P=/path[:name][,/path2])
	@if [ -z "$(P)" ]; then echo "usage: make add-project P=/path/to/project[:custom-name]"; exit 1; fi
	@python3 scripts/sync-projects.py add "$(P)"
	@$(MAKE) --no-print-directory up
	@$(MAKE) --no-print-directory projects

remove-project: ## Remove project(s) from PROJECTS and remount (make remove-project P=name|/path); host folder is kept
	@if [ -z "$(P)" ]; then echo "usage: make remove-project P=<name or /path>"; exit 1; fi
	@python3 scripts/sync-projects.py remove "$(P)"
	@$(MAKE) --no-print-directory up
	@$(MAKE) --no-print-directory projects

projects: ## List projects in PROJECTS and whether they are mounted in t3code
	@python3 scripts/sync-projects.py list

reload-mihomo: ## Reload Mihomo config & mihomo-chain/rules.yaml (restarts mihomo in-place)
	@$(COMPOSE) restart mihomo

update-mihomo: ## Pull latest metacubex/mihomo & Zashboard UI, rebuild, and restart mihomo
	$(COMPOSE) build --pull --no-cache mihomo
	$(COMPOSE) up -d mihomo t3code

up: sync-projects ## Start containers in background
	$(COMPOSE) up -d --remove-orphans

build: sync-projects ## Rebuild images and start containers
	$(COMPOSE) up -d --build --remove-orphans

update: sync-projects ## Update t3, claude, codex, opencode, agy, playwright-mcp to latest (sessions/logins kept)
	@echo "==> Rebuilding t3code image with the latest CLI versions..."
	$(COMPOSE) build --build-arg TOOLS_CACHE_BUST=$$(date +%s) t3code
	@echo "==> Recreating t3code only (mihomo untouched; ./data and t3_userdata volumes are kept)..."
	$(COMPOSE) up -d --no-deps t3code
	@echo "==> Updating user-level npm packages in ~/.npm-global (they shadow the image's copies)..."
	@$(COMPOSE) exec -T t3code sh -c '\
		pkgs=$$(npm ls -g --depth=0 --json 2>/dev/null | jq -r ".dependencies // {} | keys[]"); \
		if [ -n "$$pkgs" ]; then \
			echo "   $$(echo $$pkgs)"; \
			npm install -g $$(for p in $$pkgs; do printf "%s@latest " "$$p"; done); \
		else echo "   (none)"; fi'
	@$(MAKE) --no-print-directory versions

versions: ## Show installed versions of t3, claude, codex, opencode, agy, playwright-mcp
	@$(COMPOSE) exec -T t3code sh -c '\
		for c in t3 claude codex opencode agy; do \
			printf "%-15s %s  (%s)\n" "$$c" "$$($$c --version 2>/dev/null | head -n1)" "$$(command -v $$c)"; \
		done; \
		printf "%-15s %s\n" "playwright-mcp" "$$(jq -r .version /usr/local/lib/node_modules/@playwright/mcp/package.json 2>/dev/null)"'

down: ## Stop and remove containers
	$(COMPOSE) down

restart: ## Restart containers
	$(COMPOSE) restart

ps: ## Show container status
	$(COMPOSE) ps

pair: ## Print a T3 Code login link (make pair TTL=30d)
	$(COMPOSE) exec t3code t3-pair $(TTL)

claude: ## Run Claude Code inside t3code container
	$(COMPOSE) exec -it t3code claude

claude-login: ## Log in to Claude Code (run /login inside)
	$(COMPOSE) exec -it t3code claude

codex-login: ## Log in to Codex with ChatGPT
	$(COMPOSE) exec -it t3code codex login --device-auth

opencode: ## Run OpenCode CLI inside t3code container
	$(COMPOSE) exec -it t3code opencode

agy: ## Run Antigravity CLI (agy) inside t3code container
	$(COMPOSE) exec -it -e SSH_CONNECTION="127.0.0.1 0 127.0.0.1 22" t3code agy

agy-login: ## Log in to Antigravity CLI with Google OAuth (manual URL/code flow)
	$(COMPOSE) exec -it -e SSH_CONNECTION="127.0.0.1 0 127.0.0.1 22" t3code agy

shell: ## Open interactive bash shell inside t3code
	$(COMPOSE) exec -it t3code bash

root-shell: ## Open interactive bash shell inside t3code as root
	$(COMPOSE) exec -it -u root t3code bash

dashboard: ## Open Mihomo Clash web dashboard (Zashboard)
	@open "http://127.0.0.1:$(CLASH_API_PORT)/ui"
	@echo "Clash API / Zashboard: http://127.0.0.1:$(CLASH_API_PORT)/ui"

panel: ## Open Mihomo Rules & History web panel (edit rules, diff, rollback, live reload)
	@open "http://127.0.0.1:$(MIHOMO_PANEL_PORT)"
	@echo "Mihomo Rules & History Panel: http://127.0.0.1:$(MIHOMO_PANEL_PORT)"

zashboard: dashboard ## Open Zashboard web UI (http://127.0.0.1:<CLASH_API_PORT>/ui)

browser: ## Open live container browser (noVNC); optional: make browser URL=https://...
	@if [ -n "$(URL)" ]; then \
		if $(COMPOSE) exec -T t3code pgrep -f 'playwright-profile' >/dev/null 2>&1; then \
			echo "Chromium is already running inside t3code (opening live view)..."; \
		else \
			$(COMPOSE) exec -d -e TARGET_URL="$(URL)" t3code sh -c '\
				CHROME="$$(node -e "const p=require(require.resolve(\"playwright-core\",{paths:[\"/usr/local/lib/node_modules/@playwright/mcp\"]}));console.log(p.chromium.executablePath())")"; \
				exec "$$CHROME" --no-sandbox --ignore-certificate-errors --force-webrtc-ip-handling-policy=disable_non_proxied_udp --enforce-webrtc-ip-permission-check --lang=en-US --user-data-dir="$$HOME/.playwright-profile" --window-size=1280,760 --no-first-run "$$TARGET_URL" >/tmp/chromium-manual.log 2>&1'; \
			echo "Launched Chromium in t3code for $(URL) — close the browser window when done logging in."; \
		fi; \
	fi
	@open "http://127.0.0.1:$(BROWSER_PORT)/vnc.html?autoconnect=true&resize=scale"
	@echo "Live browser viewer: http://127.0.0.1:$(BROWSER_PORT)/vnc.html?autoconnect=true&resize=scale"

firefox: ## Launch hardened Firefox using SOCKS5 proxy (127.0.0.1:1080)
	@mkdir -p $(FIREFOX_PROFILE)
	@printf 'user_pref("network.proxy.type", 1);\n\
user_pref("network.proxy.socks", "127.0.0.1");\n\
user_pref("network.proxy.socks_port", $(SOCKS_PORT));\n\
user_pref("network.proxy.socks_version", 5);\n\
user_pref("network.proxy.socks_remote_dns", true);\n\
user_pref("network.dns.disableIPv6", true);\n\
user_pref("network.http.http3.enable", false);\n\
user_pref("network.trr.mode", 5);\n\
user_pref("network.captive-portal-service.enabled", false);\n\
user_pref("network.connectivity-service.enabled", false);\n\
user_pref("media.peerconnection.enabled", false);\n\
user_pref("geo.enabled", false);\n\
user_pref("permissions.default.geo", 2);\n\
user_pref("geo.provider.use_corelocation", false);\n\
user_pref("geo.wifi.uri", "");\n\
user_pref("privacy.resistFingerprinting", false);\n\
user_pref("privacy.trackingprotection.enabled", true);\n\
user_pref("intl.accept_languages", "en-US, en");\n' > $(FIREFOX_PROFILE)/user.js
	@TZ="$(TIMEZONE)" /Applications/Firefox.app/Contents/MacOS/firefox --profile $(FIREFOX_PROFILE) --no-remote --new-instance >/dev/null 2>&1 &
	@echo "Hardened Firefox launched on 127.0.0.1:$(SOCKS_PORT) (TZ=$(TIMEZONE))"

check: ## Verify SOCKS5 IP, TUN routing, DNS, IPv6, Timezone, and endpoints
	@echo "--- Host SOCKS5 Proxy IP (127.0.0.1:$(SOCKS_PORT)) ---"
	@curl -s --max-time 10 --socks5-hostname 127.0.0.1:$(SOCKS_PORT) https://api.ipify.org || echo "Failed"
	@echo ""
	@echo "--- Container IP (t3code) ---"
	@docker exec t3code curl -s --max-time 10 https://api.ipify.org || echo "Failed"
	@echo ""
	@echo "--- Transparent TUN Test (--noproxy '*', Expecting Same Exit IP) ---"
	@docker exec t3code curl -s --noproxy "*" --max-time 10 https://api.ipify.org || echo "Failed"
	@echo ""
	@echo "--- Container DNS Config ---"
	@docker exec t3code cat /etc/resolv.conf
	@echo ""
	@echo "--- Container Timezone & IPv6 Status ---"
	@docker exec t3code sh -c 'echo "TZ=$${TZ:-unset} | date=$$(date "+%Y-%m-%d %H:%M:%S %Z %z") | ipv6_disabled=$$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo n/a)"'
	@echo ""
	@echo "--- T3 Code Local Endpoint (http://127.0.0.1:$(T3_PORT)) ---"
	@curl -sS -o /dev/null -w "HTTP %{http_code}\n" --max-time 5 http://127.0.0.1:$(T3_PORT) || echo "Failed"
	@echo ""
	@echo "--- Browser Live View (http://127.0.0.1:$(BROWSER_PORT)) ---"
	@curl -sS -o /dev/null -w "HTTP %{http_code}\n" --max-time 5 http://127.0.0.1:$(BROWSER_PORT)/vnc.html || echo "Failed"
	@echo ""
	@echo "--- Mihomo Clash API (http://127.0.0.1:$(CLASH_API_PORT)) ---"
	@if [ -n "$(CLASH_API_SECRET)" ]; then \
		curl -sS --max-time 5 -H "Authorization: Bearer $(CLASH_API_SECRET)" http://127.0.0.1:$(CLASH_API_PORT)/version || echo "Disabled or Failed"; \
	else \
		curl -sS --max-time 5 http://127.0.0.1:$(CLASH_API_PORT)/version || echo "Disabled or Failed"; \
	fi
	@echo ""
	@echo "--- Mihomo Rules Panel (http://127.0.0.1:$(MIHOMO_PANEL_PORT)) ---"
	@curl -sS -o /dev/null -w "HTTP %{http_code}\n" --max-time 5 http://127.0.0.1:$(MIHOMO_PANEL_PORT)/health || echo "Disabled or Failed"

logs: ## Follow logs for all containers
	$(COMPOSE) logs -f --tail=200

logs-mihomo: ## Follow mihomo container logs
	docker logs -f --tail=200 mihomo

logs-t3: ## Follow t3code container logs
	docker logs -f --tail=200 t3code

fix-perms: ## Give node (container user) ownership of all projects
	docker exec -u 0 t3code chown -R node:node /workspace
