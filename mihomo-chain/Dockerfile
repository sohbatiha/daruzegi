FROM metacubex/mihomo:latest AS mihomo

FROM python:3.12-alpine

# mihomo binary from official image
COPY --from=mihomo /mihomo /usr/local/bin/mihomo

RUN apk add --no-cache wget curl jq tzdata ca-certificates iptables iproute2 && \
    pip install --no-cache-dir PyYAML

# Built-in Clash dashboard (Zashboard) served at http://127.0.0.1:9090/ui
RUN mkdir -p /etc/mihomo/ui /etc/mihomo/cache /etc/mihomo/history && \
    if wget -qO /tmp/zashboard.zip https://github.com/Zephyruso/zashboard/releases/latest/download/dist.zip; then \
      python3 -c "import pathlib, shutil, zipfile; \
        zipfile.ZipFile('/tmp/zashboard.zip').extractall('/tmp/zashboard'); \
        src = pathlib.Path('/tmp/zashboard/dist'); \
        src = src if src.is_dir() else pathlib.Path('/tmp/zashboard'); \
        [shutil.move(str(p), '/etc/mihomo/ui/' + p.name) for p in src.iterdir()]; \
        shutil.rmtree('/tmp/zashboard')" && \
      rm -f /tmp/zashboard.zip; \
    else \
      echo "⚠️  Could not download Zashboard UI (external dashboards still work via Clash API)"; \
      rm -f /tmp/zashboard.zip; \
    fi

COPY convert.py /convert.py
COPY build_config.py /build_config.py
COPY port_forward.py /port_forward.py
COPY panel.py /panel.py
COPY entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]
