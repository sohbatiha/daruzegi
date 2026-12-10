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
TAIL              := $(or $(TAIL),200)
ROOT_DIR          := $(abspath $(dir $(firstword $(MAKEFILE_LIST))))

# Allow positional arg for `make alias <name>` (e.g. `make alias t3`)
ifeq (alias,$(firstword $(MAKECMDGOALS)))
  ALIAS_POS := $(wordlist 2,2,$(MAKECMDGOALS))
  ifneq ($(strip $(ALIAS_POS)),)
    $(eval $(ALIAS_POS):;@:)
    .PHONY: $(ALIAS_POS)
  endif
endif
ALIAS_NAME        := $(or $(NAME),$(ALIAS_POS))

.PHONY: help setup alias sync-projects add-project remove-project projects reload-mihomo update-mihomo up build update versions down restart ps dashboard zashboard panel browser firefox pair claude claude-login codex-login opencode agy agy-login shell root-shell check logs logs-mihomo logs-t3 fix-perms

help:
	@printf "\n\033[1;34m╔══════════════════════════════════════════════════════════════════╗\033[0m\n"
	@printf "\033[1;34m║   🛡️  T3 Code Isolated Workspace  (Mihomo Gateway → Exit Node)   ║\033[0m\n"
	@printf "\033[1;34m╚══════════════════════════════════════════════════════════════════╝\033[0m\n"
	@printf "\n\033[2mUsage:\033[0m  \033[1mmake <target> [PARAM=value]\033[0m\n"
	@awk 'BEGIN {FS = ":.*## "} \
		/^##@ / { printf "\n\033[1;36m▸ %s\033[0m\n", substr($$0, 5) } \
		/^[a-zA-Z0-9_-]+:.*## / { printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)
	@printf "\n\033[2mTips:\033[0m   Run \033[36mmake add-project\033[0m / \033[36mmake remove-project\033[0m without args, or add \033[36mHELP=1\033[0m to \033[36mpair\033[0m / \033[36mbrowser\033[0m / \033[36mlogs\033[0m for examples.\n\n"

##@ Setup & Lifecycle

setup: ## Create .env from .env.example (chmod 600)
	@if [ -f .env ]; then echo ".env already exists"; else cp .env.example .env && chmod 600 .env && echo "created .env — edit it"; fi

alias: ## Register a global shell alias for this Makefile  [make alias t3]
ifeq ($(strip $(ALIAS_NAME)),)
	@printf "\n\033[1;36m▸ make alias\033[0m — Register a global terminal alias to run this Makefile from any folder\n\n"
	@printf "  \033[1mParameters:\033[0m\n"
	@printf "    \033[36m<name>\033[0m or \033[36mNAME=<name>\033[0m  (required)  Alias name (letters, digits, _, -)\n\n"
	@printf "  \033[1mExamples:\033[0m\n"
	@printf "    make alias t3\n"
	@printf "    make alias NAME=ws\n\n"
	@printf "  \033[1mAfter setup, run from anywhere:\033[0m\n"
	@printf "    t3 ps      ·  t3 check  ·  t3 panel  ·  t3 shell\n\n"
else
	@if ! printf '%s' "$(ALIAS_NAME)" | grep -Eq '^[a-zA-Z][a-zA-Z0-9_-]*$$'; then \
		printf "\033[31m✘ Invalid alias name:\033[0m '%s' (use letters, digits, _, -)\n" "$(ALIAS_NAME)"; exit 1; \
	fi
	@MARKER="# claude-workspace-alias:$(ALIAS_NAME)"; \
	LINE="alias $(ALIAS_NAME)='make -C \"$(ROOT_DIR)\" --no-print-directory' $$MARKER"; \
	UPDATED=""; \
	for rc in "$$HOME/.zshrc" "$$HOME/.bashrc"; do \
		if [ -f "$$rc" ] || [ "$$rc" = "$$HOME/.zshrc" ]; then \
			touch "$$rc"; \
			grep -vF "$$MARKER" "$$rc" > "$${rc}.tmp" 2>/dev/null || true; \
			printf '%s\n' "$$LINE" >> "$${rc}.tmp"; \
			mv "$${rc}.tmp" "$$rc"; \
			UPDATED="$$UPDATED $$rc"; \
		fi; \
	done; \
	printf "\n\033[32m✔ Global alias '\033[1m%s\033[0;32m' installed!\033[0m\n" "$(ALIAS_NAME)"; \
	printf "  Target:   \033[36mmake -C \"%s\" --no-print-directory\033[0m\n" "$(ROOT_DIR)"; \
	printf "  Updated: %s\n" "$$UPDATED"; \
	printf "  Activate: \033[1msource ~/.zshrc\033[0m  (or open a new terminal)\n\n"
endif

up: sync-projects ## Sync project mounts and start containers
	$(COMPOSE) up -d --remove-orphans

build: sync-projects ## Rebuild images and start containers
	$(COMPOSE) up -d --build --remove-orphans

down: ## Stop and remove containers
	$(COMPOSE) down

restart: ## Restart containers
	$(COMPOSE) restart

ps: ## Show container status
	$(COMPOSE) ps

update: sync-projects ## Update t3, claude, codex, opencode, agy, playwright-mcp (logins kept)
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

versions: ## Show installed versions of all coding agent CLIs
	@$(COMPOSE) exec -T t3code sh -c '\
		for c in t3 claude codex opencode agy; do \
			printf "%-15s %s  (%s)\n" "$$c" "$$($$c --version 2>/dev/null | head -n1)" "$$(command -v $$c)"; \
		done; \
		printf "%-15s %s\n" "playwright-mcp" "$$(jq -r .version /usr/local/lib/node_modules/@playwright/mcp/package.json 2>/dev/null)"'

##@ Projects & Workspace

projects: ## List configured projects and mount status in t3code
	@python3 scripts/sync-projects.py list

add-project: ## Add & mount host folder(s)  [P=/path[:name][,...]]
ifeq ($(strip $(P)),)
	@printf "\n\033[1;36m▸ make add-project\033[0m — Add host folder(s) to PROJECTS in .env and mount into /workspace\n\n"
	@printf "  \033[1mParameters:\033[0m\n"
	@printf "    \033[36mP\033[0m  (required)  Host path(s), comma-separated. Optional :alias sets /workspace/<alias>\n\n"
	@printf "  \033[1mExamples:\033[0m\n"
	@printf "    make add-project P=~/work/my-app\n"
	@printf "    make add-project P=~/work/my-app:backend\n"
	@printf "    make add-project P=~/work/api,~/work/web:frontend\n\n"
	@printf "  \033[2mNote: Missing host folders are created automatically; t3code is remounted right away.\033[0m\n\n"
else
	@python3 scripts/sync-projects.py add "$(P)"
	@$(MAKE) --no-print-directory up
	@$(MAKE) --no-print-directory projects
endif

remove-project: ## Unmount project(s) from PROJECTS (host folder kept)  [P=name|/path]
ifeq ($(strip $(P)),)
	@printf "\n\033[1;36m▸ make remove-project\033[0m — Remove project(s) from PROJECTS in .env and remount\n\n"
	@printf "  \033[1mParameters:\033[0m\n"
	@printf "    \033[36mP\033[0m  (required)  Mount name, /workspace/<name>, or host path (comma-separated)\n\n"
	@printf "  \033[1mExamples:\033[0m\n"
	@printf "    make remove-project P=my-app\n"
	@printf "    make remove-project P=/workspace/backend\n"
	@printf "    make remove-project P=api,frontend\n\n"
	@printf "  \033[2mNote: Only removes the mount; your host folder and files are never deleted.\033[0m\n\n"
else
	@python3 scripts/sync-projects.py remove "$(P)"
	@$(MAKE) --no-print-directory up
	@$(MAKE) --no-print-directory projects
endif

sync-projects: ## Regenerate docker-compose.override.yaml from .env
	@python3 scripts/sync-projects.py

fix-perms: ## Give container user (node) ownership of /workspace
	docker exec -u 0 t3code chown -R node:node /workspace

##@ Coding Agents & Shell

pair: ## Print a T3 Code web login link  [TTL=1h|30d]
ifeq ($(HELP),1)
	@printf "\n\033[1;36m▸ make pair\033[0m — Issue a T3 Code authentication (pairing) link\n\n"
	@printf "  \033[1mParameters:\033[0m\n"
	@printf "    \033[36mTTL\033[0m  (optional)  Token lifetime (default: T3_PAIRING_TTL from .env, e.g. 1h)\n\n"
	@printf "  \033[1mExamples:\033[0m\n"
	@printf "    make pair\n"
	@printf "    make pair TTL=30d\n\n"
else
	$(COMPOSE) exec t3code t3-pair $(TTL)
endif

claude: ## Run Claude Code inside t3code
	$(COMPOSE) exec -it t3code claude

claude-login: ## Log in to Claude Code (run /login inside)
	$(COMPOSE) exec -it t3code claude

codex-login: ## Log in to Codex with ChatGPT (device auth)
	$(COMPOSE) exec -it t3code codex login --device-auth

opencode: ## Run OpenCode CLI inside t3code
	$(COMPOSE) exec -it t3code opencode

agy: ## Run Antigravity CLI (agy) inside t3code
	$(COMPOSE) exec -it -e SSH_CONNECTION="127.0.0.1 0 127.0.0.1 22" t3code agy

agy-login: ## Log in to Antigravity CLI with Google OAuth
	$(COMPOSE) exec -it -e SSH_CONNECTION="127.0.0.1 0 127.0.0.1 22" t3code agy

shell: ## Open interactive bash shell inside t3code (as node)
	$(COMPOSE) exec -it t3code bash

root-shell: ## Open interactive bash shell inside t3code (as root)
	$(COMPOSE) exec -it -u root t3code bash

##@ Proxy, Panels & Browsers

panel: ## Open Mihomo Rules, Port Forwarding & Monitoring Panel (:9091)
	@open "http://127.0.0.1:$(MIHOMO_PANEL_PORT)"
	@echo "Mihomo Rules & History Panel: http://127.0.0.1:$(MIHOMO_PANEL_PORT)"

dashboard: ## Open Mihomo Clash Dashboard / Zashboard (:9090/ui)
	@open "http://127.0.0.1:$(CLASH_API_PORT)/ui"
	@echo "Clash API / Zashboard: http://127.0.0.1:$(CLASH_API_PORT)/ui"

zashboard: dashboard ## Alias for dashboard

browser: ## Open live container Chromium via noVNC (:6080)  [URL=https://...]
ifeq ($(HELP),1)
	@printf "\n\033[1;36m▸ make browser\033[0m — Open the container's live Chromium screen via noVNC\n\n"
	@printf "  \033[1mParameters:\033[0m\n"
	@printf "    \033[36mURL\033[0m  (optional)  Launch Chromium directly at this URL inside t3code\n\n"
	@printf "  \033[1mExamples:\033[0m\n"
	@printf "    make browser\n"
	@printf "    make browser URL=https://claude.ai\n\n"
	@printf "  \033[2mTip: Always use make browser or make firefox for OAuth logins so the exit IP matches.\033[0m\n\n"
else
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
endif

firefox: ## Launch hardened macOS Firefox over SOCKS5 (:1080, TZ synced)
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

reload-mihomo: ## Restart mihomo in-place to reload .env & rules.yaml
	@$(COMPOSE) restart mihomo

update-mihomo: ## Pull latest metacubex/mihomo & Zashboard UI and rebuild
	$(COMPOSE) build --pull --no-cache mihomo
	$(COMPOSE) up -d mihomo t3code

##@ Diagnostics & Logs

check: ## Run full isolation, kill-switch, exit IP, DNS & endpoint check
	@bash scripts/check.sh

logs: ## Follow logs for all containers  [TAIL=200]
ifeq ($(HELP),1)
	@printf "\n\033[1;36m▸ make logs / logs-mihomo / logs-t3\033[0m — Follow container logs\n\n"
	@printf "  \033[1mParameters:\033[0m\n"
	@printf "    \033[36mTAIL\033[0m  (optional)  Number of recent lines to show (default: 200)\n\n"
	@printf "  \033[1mExamples:\033[0m\n"
	@printf "    make logs\n"
	@printf "    make logs-mihomo TAIL=50\n\n"
else
	$(COMPOSE) logs -f --tail=$(TAIL)
endif

logs-mihomo: ## Follow mihomo container logs  [TAIL=200]
	docker logs -f --tail=$(TAIL) mihomo

logs-t3: ## Follow t3code container logs  [TAIL=200]
	docker logs -f --tail=$(TAIL) t3code
