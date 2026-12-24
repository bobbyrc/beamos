FROM docker.io/library/node:24-bookworm-slim

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright HOME=/tmp NODE_ENV=production npm_config_update_notifier=false

RUN apt-get update && apt-get install -y --no-install-recommends nftables iproute2 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npx playwright install --with-deps --only-shell chromium && npm cache clean --force && rm -rf /var/lib/apt/lists/* /tmp/* && chmod -R a+rX /opt/ms-playwright /app

COPY *.cjs ./
COPY screens/*.ts ./screens/
COPY deploy/entrypoint.sh /usr/local/bin/beamos-entrypoint
RUN chmod 0755 /usr/local/bin/beamos-entrypoint && chmod -R a+rX,go-w /app && useradd --system --uid 10001 --user-group --no-create-home --home-dir /tmp --shell /usr/sbin/nologin beamos && install -d -m 0700 -o 10001 -g 10001 /var/lib/beamos-plugins

# The CI workflow adds org.opencontainers.image.version and .revision at build time.
LABEL org.opencontainers.image.title="beamos" \
      org.opencontainers.image.description="Beamos relay: turns a live web stream into one HLS playlist on your own network" \
      org.opencontainers.image.source="https://github.com/bobbyrc/beamos" \
      org.opencontainers.image.licenses="MIT"

EXPOSE 18763
ENTRYPOINT ["/usr/local/bin/beamos-entrypoint"]
CMD ["node", "/app/service.cjs"]
