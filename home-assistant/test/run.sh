#!/usr/bin/env bash
# Offline integration test: a real Home Assistant container loads beamos.yaml
# and talks to fake-relay.cjs on the host. Config is copied to a temp dir each run.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
HA_DIR="$(cd "$DIR/.." && pwd)"
IMAGE=ghcr.io/home-assistant/home-assistant:stable
HA_PORT=18123
RELAY_PORT=18799
CONTAINER="beamos-ha-test-$$-$RANDOM"
CONTAINER_ID=""
RELAY_PID=""
TMP=""

cleanup() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ -f "$TMP/home-assistant.log" ]; then
    echo "--- last 200 lines of home-assistant.log ---" >&2
    tail -n 200 "$TMP/home-assistant.log" >&2 || true
  fi
  # Only touch what this run created.
  if [ -n "$CONTAINER_ID" ]; then podman stop -t 5 "$CONTAINER_ID" >/dev/null 2>&1 || true; fi
  if [ -n "$RELAY_PID" ]; then { kill "$RELAY_PID"; wait "$RELAY_PID"; } 2>/dev/null || true; fi
  if [ -n "$TMP" ]; then rm -rf "$TMP"; fi
  exit "$rc"
}
trap cleanup EXIT

# Fail closed if another process holds a test port: bind-test locally, never connect.
for port in "$HA_PORT" "$RELAY_PORT"; do
  if ! node -e '
    const net = require("node:net");
    const port = Number(process.argv[1]);
    const probe = (host, next) => {
      const s = net.createServer().once("error", () => process.exit(1));
      s.listen(port, host, () => s.close(next));
    };
    probe("127.0.0.1", () => probe(undefined, () => process.exit(0)));
  ' "$port"; then
    echo "port $port is already in use; stop whatever holds it and re-run" >&2
    exit 1
  fi
done

TMP="$(mktemp -d)"
mkdir -p "$TMP/packages"
cp "$DIR/config/configuration.yaml" "$DIR/config/secrets.yaml" "$TMP/"
cp "$HA_DIR/beamos.yaml" "$TMP/packages/beamos.yaml"

echo "== config check"
CHECK_RC=0
CHECK_OUT="$(podman run --rm -v "$TMP:/config:Z" --entrypoint python3 "$IMAGE" \
  -m homeassistant --script check_config -c /config 2>&1)" || CHECK_RC=$?
echo "$CHECK_OUT"
if [ "$CHECK_RC" -ne 0 ] || grep -Eq "Failed config|General Errors" <<<"$CHECK_OUT"; then
  echo "config check reported errors" >&2
  exit 1
fi

echo "== fake relay"
node "$DIR/fake-relay.cjs" >"$TMP/relay.out" 2>&1 &
RELAY_PID=$!
RELAY_UP=0
for _ in $(seq 1 50); do
  kill -0 "$RELAY_PID" 2>/dev/null || break
  grep -q "fake relay listening on $RELAY_PORT" "$TMP/relay.out" 2>/dev/null && { RELAY_UP=1; break; }
  sleep 0.2
done
if [ "$RELAY_UP" -ne 1 ] || ! kill -0 "$RELAY_PID" 2>/dev/null; then
  echo "fake relay did not start:" >&2
  cat "$TMP/relay.out" >&2 || true
  exit 1
fi

echo "== home assistant container"
CONTAINER_ID="$(podman run -d --rm --name "$CONTAINER" -p "127.0.0.1:$HA_PORT:8123" -v "$TMP:/config:Z" "$IMAGE")"
UP=0
for _ in $(seq 1 300); do
  if curl -fsS "http://127.0.0.1:$HA_PORT/api/onboarding" >/dev/null 2>&1; then UP=1; break; fi
  sleep 1
done
if [ "$UP" -ne 1 ]; then
  echo "Home Assistant did not answer on /api/onboarding within 300 s" >&2
  exit 1
fi

echo "== tests"
BEAMOS_HA_CONTAINER="$CONTAINER_ID" node "$DIR/ha.test.cjs"
