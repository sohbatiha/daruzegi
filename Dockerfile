FROM node:22-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl ca-certificates openssh-client tzdata locales \
        iproute2 libcap2-bin \
        ripgrep jq less procps vim-tiny \
        xvfb openbox x11vnc novnc websockify dbus-x11 \
    && sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen \
    && setcap cap_net_admin+ep "$(readlink -f "$(command -v ip)")" \
    && rm -rf /var/lib/apt/lists/*

# Auto-connect & scale when visiting http://127.0.0.1:<BROWSER_PORT>/
RUN printf '<!doctype html><meta http-equiv="refresh" content="0; url=vnc.html?autoconnect=true&resize=scale">\n' \
    > /usr/share/novnc/index.html

# t3code + coding agents + Playwright MCP (update to latest with: make update)
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
# Changing this value (make update passes a timestamp) invalidates the cache from here on,
# so t3, claude, codex, opencode, playwright-mcp, agy and Chromium are reinstalled at their latest versions
ARG TOOLS_CACHE_BUST=0
RUN echo "tools build: ${TOOLS_CACHE_BUST}" \
    && npm install -g t3@latest @anthropic-ai/claude-code@latest @openai/codex@latest @opencode/cli@latest @playwright/mcp@latest \
    && npm cache clean --force

# Antigravity CLI (agy) — installed in /usr/local/bin so it persists outside the /home/node volume
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin \
    && rm -rf /root/.cache/antigravity

RUN /usr/local/lib/node_modules/@playwright/mcp/node_modules/.bin/playwright-core install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY t3-pair /usr/local/bin/t3-pair
RUN apt-get update && apt-get install -y --no-install-recommends \
        sudo wget dnsutils netcat-openbsd iputils-ping lsof htop tree unzip zip nano \
    && rm -rf /var/lib/apt/lists/* \
    && printf '#!/bin/sh\nset -e\n[ -n "${GATEWAY_IP:-}" ] && ip route replace default via "$GATEWAY_IP"\nprintf "nameserver 1.1.1.1\\n" > /etc/resolv.conf\n' > /usr/local/bin/init-isolated-net.sh \
    && chmod 755 /usr/local/bin/init-isolated-net.sh \
    && printf 'Defaults:node env_keep += "GATEWAY_IP"\nnode ALL=(root) NOPASSWD: /usr/local/bin/init-isolated-net.sh\n' > /etc/sudoers.d/t3-net \
    && chmod 440 /etc/sudoers.d/t3-net \
    && chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/t3-pair \
    && mkdir -p /tmp/.X11-unix /workspace /home/node/.claude /home/node/.codex /home/node/.gemini/config /home/node/.gemini/antigravity-cli /home/node/.t3/userdata /home/node/.agents /home/node/.local/bin /home/node/.npm-global/bin /home/node/.playwright-profile \
    && chmod 1777 /tmp/.X11-unix \
    && chown -R node:node /workspace /home/node

USER node
ENV HOME=/home/node \
    DISPLAY=:99 \
    NPM_CONFIG_PREFIX=/home/node/.npm-global \
    PATH="/home/node/.npm-global/bin:/home/node/.local/bin:${PATH}"
WORKDIR /workspace
EXPOSE 3773 6080

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["t3", "serve", "--host", "0.0.0.0", "--port", "3773", "/workspace"]
