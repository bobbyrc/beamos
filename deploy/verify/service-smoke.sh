#!/usr/bin/env bash
# Smoke test for the real Beamos service image, in the hardened container.
# Synthetic fixtures only: every host in STREAM_HOSTS and smoke.example point at a private bystander.
# Creates only uniquely named ${RUN_ID}-* resources and removes exactly those.
# Runs the service twice: default mode, then BEAMOS_PUBLIC_HTTPS=1.
# Environment (all optional):
#   STREAM_URL      https link a plugin claims, containing the slug cvsmoke; its host must be in STREAM_HOSTS.
#                   Empty = a core image without plugins. All three are enforced before any podman call.
#   STREAM_HOSTS    space separated host names pointed at the bystander.
#   PLUGIN_GET      path a plugin in the image serves in public mode (default empty: an unknown path must give 404).
#                   Only [A-Za-z0-9/_.-], starting with /. Default mode must give 404 for it.
#   PLUGIN_GET_STATUS  wanted status of PLUGIN_GET with BEAMOS_PUBLIC_HTTPS=1 (three digits, default 200).
#                   With STREAM_URL empty, the image must have no /app/plugins (checked before anything is created).
set -euo pipefail

PODMAN=${PODMAN:-podman}          # word list, deliberately word-split
REMOTE=${REMOTE:-}
IMAGE=${IMAGE:-localhost/beamos:latest}
PEER_IMAGE=${PEER_IMAGE:-docker.io/library/alpine:3}
RUN_ID=${RUN_ID:-cs$$}
# VERIFY_NETWORK: reuse an existing network (Podman 3.4 on Ubuntu 22.04 cannot create CNI 1.0.0 networks).
VERIFY_NETWORK=${VERIFY_NETWORK:-}
NET=${VERIFY_NETWORK:-$RUN_ID-net}
# VERIFY_NO_CPU_LIMIT=1: test on hosts whose user cgroup lacks the cpu controller; the unit still requires it.
VERIFY_NO_CPU_LIMIT=${VERIFY_NO_CPU_LIMIT:-}
# EXPECT_CHROME_VERSION: the image is Containerfile.chrome; service-browser-launch must run Google Chrome of exactly this version.
EXPECT_CHROME_VERSION=${EXPECT_CHROME_VERSION:-}
STREAM_URL=${STREAM_URL:-}
STREAM_HOSTS=${STREAM_HOSTS:-}
PLUGIN_GET=${PLUGIN_GET:-}
PLUGIN_GET_STATUS=${PLUGIN_GET_STATUS:-200}

case "$RUN_ID" in ""|*[!A-Za-z0-9_-]*) echo "RUN_ID must match [A-Za-z0-9_-]+" >&2; exit 2 ;; esac
for h in $STREAM_HOSTS; do
  case "$h" in *[!a-z0-9.-]*) echo "STREAM_HOSTS word must match [a-z0-9.-]+: $h" >&2; exit 2 ;; esac
done
case "$PLUGIN_GET" in ""|/*) ;; *) echo "PLUGIN_GET must be empty or start with /: $PLUGIN_GET" >&2; exit 2 ;; esac
case "$PLUGIN_GET" in *[!A-Za-z0-9/_.-]*) echo "PLUGIN_GET may contain only A-Za-z0-9/_.-: $PLUGIN_GET" >&2; exit 2 ;; esac
case "$PLUGIN_GET_STATUS" in [0-9][0-9][0-9]) ;; *) echo "PLUGIN_GET_STATUS must be three digits: $PLUGIN_GET_STATUS" >&2; exit 2 ;; esac
if [ -n "$STREAM_URL" ]; then
  stream_host=${STREAM_URL#https://}; stream_host=${stream_host%%/*}
  stream_listed=0
  for h in $STREAM_HOSTS; do if [ "$h" = "$stream_host" ]; then stream_listed=1; fi; done
  case "$STREAM_URL" in https://*) ;; *) echo "STREAM_URL must start with https://: $STREAM_URL" >&2; exit 2 ;; esac
  case "$STREAM_URL" in *cvsmoke*) ;; *) echo "STREAM_URL must contain the slug cvsmoke: $STREAM_URL" >&2; exit 2 ;; esac
  if [ "$stream_listed" = 0 ]; then echo "STREAM_URL host $stream_host must be listed in STREAM_HOSTS" >&2; exit 2; fi
fi

SEC=(--init --read-only --tmpfs=/tmp:rw,nosuid,nodev,size=256m --shm-size=256m
     --cap-drop=all --cap-add=NET_ADMIN --cap-add=SETUID --cap-add=SETGID --cap-add=SETPCAP --cap-add=SYS_CHROOT --cap-add=KILL
     --security-opt=no-new-privileges --memory=3g --memory-swap=3g --cpus=2 --pids-limit=512)
if [ "$VERIFY_NO_CPU_LIMIT" = 1 ]; then
  SEC_CPU=()
  for f in "${SEC[@]}"; do
    case "$f" in --cpus=2) ;; *) SEC_CPU+=("$f") ;; esac
  done
  SEC=("${SEC_CPU[@]}")
fi

# shellcheck disable=SC2086
pm() {
  if [ -n "$REMOTE" ]; then
    ssh "$REMOTE" "$(printf '%q ' $PODMAN "$@")"
  else
    $PODMAN "$@"
  fi
}

FAILS=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILS=$((FAILS + 1)); }
skip() { printf 'SKIP %s (%s)\n' "$1" "$2"; }

CONTAINERS=""
NET_MADE=0
SECRET_MADE=0
track() {
  if pm container exists "$1"; then echo "SETUP FAILED: $1 already exists" >&2; exit 1; fi
  CONTAINERS="$CONTAINERS $1"
}
cleanup() {
  local c
  for c in $CONTAINERS; do pm rm -f "$c" >/dev/null 2>&1 || true; done
  if [ "$NET_MADE" = 1 ]; then pm network rm "$NET" >/dev/null 2>&1 || true; fi
  if [ "$SECRET_MADE" = 1 ]; then pm secret rm beamos-token >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT

ip_of() { pm inspect -f "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" "$1" 2>/dev/null || true; }
need_ip() { if [ -z "$2" ]; then echo "SETUP FAILED: no IP for $1" >&2; exit 1; fi; }

# An image with a plugin would contact its real sites on a public-mode plugin route, so refuse it before anything is created.
if [ -z "$STREAM_URL" ] && ! pm run --rm --network none --entrypoint sh "$IMAGE" -c 'test ! -e /app/plugins' >/dev/null 2>&1; then
  echo "$IMAGE contains a plugin (or could not be started); run that plugin's own verify/service-smoke.sh instead" >&2
  exit 2
fi

# ---- 1 setup (failures abort)
if [ -z "$VERIFY_NETWORK" ]; then
  pm network create "$NET" >/dev/null
  NET_MADE=1
fi
track "$RUN_ID-bystander"
pm run -d --name "$RUN_ID-bystander" --network "$NET" "$PEER_IMAGE" \
  sh -c 'while true; do printf "x" | nc -l -p 443 >/dev/null; done' >/dev/null
track "$RUN_ID-client"
pm run -d --name "$RUN_ID-client" --network "$NET" "$PEER_IMAGE" sleep 900 >/dev/null
BIP=$(ip_of "$RUN_ID-bystander"); need_ip bystander "$BIP"
CIP=$(ip_of "$RUN_ID-client"); need_ip client "$CIP"
HOST_ARGS=(--add-host "smoke.example:$BIP")
for h in $STREAM_HOSTS; do HOST_ARGS+=(--add-host "$h:$BIP"); done
sleep 2

# Production mounts the secret as /run/secrets/beamos-token; the entrypoint loads it.
SECRET_NAMES=$(pm secret ls --format '{{.Name}}')
case $'\n'"$SECRET_NAMES"$'\n' in
  *$'\n'beamos-token$'\n'*)
    fail service-listening "beamos-token secret already exists in this store"
    exit 1 ;;
esac
TOKEN=$(openssl rand -hex 32)
printf %s "$TOKEN" | pm secret create beamos-token - >/dev/null
SECRET_MADE=1

# ---- 2 control-positive
if pm run --rm --network "$NET" "$PEER_IMAGE" nc -z -w 3 "$BIP" 443 >/dev/null 2>&1; then
  pass control-positive
else
  fail control-positive "bystander unreachable on $BIP:443"
fi

# Logs are redacted so a leaked token is never printed.
show_logs() {
  local logs
  logs=$(pm logs "$1" 2>&1 || true)
  printf '%s\n' "$logs" | sed -e "s/$TOKEN/[redacted-token]/g" | sed 's/^/    /'
}

# ---- 3 service start: start_service NAME [podman run args]. Sets LISTENING=1 once the service logs listening.
LISTENING=0
start_service() {
  local name=$1 label started=0 logs i
  shift
  case "$name" in "$RUN_ID-svc") label=service ;; *) label="service-${name#"$RUN_ID"-}" ;; esac
  track "$name"
  if pm run -d --name "$name" --network "$NET" "${SEC[@]}" \
    --secret beamos-token,type=mount,uid=0,gid=0,mode=0400 \
    -e BEAMOS_HOST=0.0.0.0 -e BEAMOS_BASE_URL=http://192.0.2.10:18763 \
    -e "BEAMOS_ALLOWED_CLIENTS=$CIP" ${HOST_ARGS[@]+"${HOST_ARGS[@]}"} ${@+"$@"} "$IMAGE" >/dev/null; then
    started=1
  fi
  LISTENING=0
  if [ "$started" = 1 ]; then
    i=0
    while [ "$i" -lt 30 ]; do
      logs=$(pm logs "$name" 2>&1 || true)
      case "$logs" in *listening*) LISTENING=1; break ;; esac
      i=$((i + 1)); sleep 1
    done
  fi
  if [ "$LISTENING" = 1 ]; then
    pass "$label-listening"
  else
    fail "$label-listening" "no 'listening' log line within 30 s (container started: $started)"
    show_logs "$name"
  fi
}

# ---- 4 API checks (only when the service is listening). mode: default or public.
# req METHOD PATH [BODY] [auth]: sets REQ_STATUS and REQ_BODY. Pass "auth" as the 4th argument to send the bearer token.
REQ_STATUS=""
REQ_BODY=""
req() {
  local method=$1 path=$2 body=${3:-} auth=${4:-} out args
  args=()
  if [ "$auth" = auth ]; then args+=(--header "Authorization: Bearer $TOKEN"); fi
  if [ -n "$body" ]; then args+=(--header "Content-Type: application/json" --post-data "$body"); fi
  case "$method" in GET|POST) ;; *) echo "req: unsupported method $method" >&2; return 1 ;; esac
  out=$(pm exec "$RUN_ID-client" sh -c 'wget -S -q -O /tmp/b "$@" 2>&1; echo __BODY__; cat /tmp/b 2>/dev/null; rm -f /tmp/b' sh ${args[@]+"${args[@]}"} "http://$SIP:18763$path" 2>&1 || true)
  out=$(printf '%s\n' "$out" | tr -d '\r')
  REQ_STATUS=$(printf '%s\n' "$out" | sed '/^__BODY__$/,$d' | sed -n 's/.*HTTP\/[0-9.]* \([0-9][0-9][0-9]\).*/\1/p' | head -n 1)
  REQ_BODY=$(printf '%s\n' "$out" | awk 'f{print} /^__BODY__$/{f=1}')
}

# expect NAME WANT_STATUS: prints the status and body, then passes or fails on the status.
expect() {
  printf '  %s -> %s %s\n' "$1" "${REQ_STATUS:-none}" "$REQ_BODY"
  if [ "$REQ_STATUS" = "$2" ]; then pass "$1"; else fail "$1" "want $2, got ${REQ_STATUS:-none}: $REQ_BODY"; fi
}

# DELETE is not available in busybox wget, so send a raw HTTP/1.0 request with nc.
raw_delete() {
  local out
  out=$(pm exec "$RUN_ID-client" sh -c \
    '{ printf "DELETE /streams/current HTTP/1.0\r\nAuthorization: Bearer %s\r\n\r\n" "$1"; sleep 1; } | nc -w 5 "$2" 18763 2>&1' \
    sh "$TOKEN" "$SIP" 2>&1 || true)
  out=$(printf '%s\n' "$out" | tr -d '\r')
  REQ_STATUS=$(printf '%s\n' "$out" | sed -n 's/.*HTTP\/[0-9.]* \([0-9][0-9][0-9]\).*/\1/p' | head -n 1)
  REQ_BODY=$(printf '%s\n' "$out" | awk 'hdr && NF {print} /^[[:space:]]*$/ {hdr=1}')
}

api_checks() {
  local name=$1 mode=$2 ZEROS
  SIP=$(ip_of "$name")
  if [ -z "$SIP" ]; then fail service-ip "no IP for $name"; return 0; fi
  ZEROS=$(printf '%064d' 0)

  req GET /streams/current "" noauth
  expect api-unauth 401

  req GET /streams/current "" auth
  expect api-status-idle 200
  case "$REQ_BODY" in *'"state":"idle"'*) ;; *) fail api-status-idle "body lacks \"state\":\"idle\"" ;; esac

  req POST /streams '{"url":"http://10.0.0.1/"}' auth
  expect api-reject-private-url 400

  # Public mode would accept example.com and start a real fetch, so this check is default mode only.
  if [ "$mode" = default ]; then
    req POST /streams '{"url":"https://example.com/live.m3u8"}' auth
    expect api-reject-public-https-default 400
  fi

  req GET "/$ZEROS/live.m3u8" "" noauth
  expect api-hls-unknown-404 404

  # A plugin route: default mode never serves it. Public mode serves PLUGIN_GET; empty means an unknown path, which must give 404.
  req GET "${PLUGIN_GET:-/hello}" "" auth
  if [ "$mode" = default ]; then
    expect api-plugin-get-default-404 404
  elif [ -n "$PLUGIN_GET" ]; then
    expect api-plugin-get-public "$PLUGIN_GET_STATUS"
  else
    expect api-plugin-get-public 404
  fi
}

# The stream lifecycle against one service: start, busy, status polling, delete, and the log leak check.
stream_checks() {
  local name=$1 url=$2 body host seen st er i logs ps rc chrome_lines failed_before
  body="{\"url\":\"$url\"}"
  host=${url#*://}; host=${host%%/*}

  req POST /streams "$body" auth
  if [ "$REQ_STATUS" = 202 ]; then
    pass api-start
  else
    fail api-start "want 202, got ${REQ_STATUS:-none}: $REQ_BODY"
  fi
  printf '  api-start -> %s %s\n' "${REQ_STATUS:-none}" "$REQ_BODY"

  # A synthetic source that already failed frees the slot, so a 202 is a race, not a defect, only if the
  # service logged the first stream's failure before it logged the second stream_requested.
  req POST /streams "$body" auth
  failed_before=$(pm logs "$name" 2>&1 | awk '/"event":"stream_requested"/ { n++ }
    n == 1 && /"event":"state"/ && /"state":"failed"/ { f = 1 } END { print (n >= 2 && f) ? 1 : 0 }' || true)
  if [ "$REQ_STATUS" = 202 ] && [ "$failed_before" = 1 ]; then
    printf '  api-busy-409 -> 202 %s\n' "$REQ_BODY"
    skip api-busy-409 "synthetic source failed before the second request; race, not a defect"
  else
    expect api-busy-409 409
  fi

  req GET /streams/current "" auth
  printf '  api-start-state -> %s %s\n' "${REQ_STATUS:-none}" "$REQ_BODY"
  if [ "$REQ_STATUS" = 200 ] && case "$REQ_BODY" in *'"state":"starting"'*|*'"state":"failed"'*) true ;; *) false ;; esac; then
    pass api-start-state
  else
    fail api-start-state "want 200 with starting or failed, got ${REQ_STATUS:-none}: $REQ_BODY"
  fi

  # Still starting here: inspect the Chromium processes the service launched.
  rc=0
  ps=$(pm exec "$name" sh -c 'for f in /proc/[0-9]*/cmdline; do tr "\0" " " < "$f" 2>/dev/null; echo; done' 2>&1) || rc=$?
  chrome_lines=$(printf '%s\n' "$ps" | grep -c chrome || true)
  echo "  lines containing chrome: $chrome_lines (0 is acceptable if the stream already failed)"
  if [ "$rc" -ne 0 ]; then
    fail sandbox-process "could not list processes in $name (exit $rc)"
  elif [ "$chrome_lines" -eq 0 ]; then
    skip sandbox-process "Chromium not launched by the service before the synthetic source failed; sandboxed launch is covered by verify.sh chromium-sandbox-launch"
  else
    case "$ps" in
      *--no-sandbox*) fail sandbox-process "a process was started with --no-sandbox" ;;
      *) pass sandbox-process ;;
    esac
  fi

  # Poll every 3 s for up to 120 s; stop early once the stream reports failed.
  seen=""
  st=""
  er=""
  i=0
  while [ "$i" -lt 40 ]; do
    req GET /streams/current "" auth
    st=$(printf '%s' "$REQ_BODY" | sed -n 's/.*"state":"\([^"]*\)".*/\1/p')
    er=$(printf '%s' "$REQ_BODY" | sed -n 's/.*"error":"\([^"]*\)".*/\1/p')
    st=${st:-HTTP$REQ_STATUS}
    case " $seen " in *" $st "*) ;; *) seen="$seen $st" ;; esac
    if [ "$st" = failed ]; then break; fi
    i=$((i + 1)); sleep 3
  done
  echo "  states seen:$seen"
  echo "  final state: $st, error: ${er:-none}"
  if case " $seen " in *" ready "*) true ;; *) false ;; esac; then
    fail no-premature-ready "state ready was observed"
  elif [ "$st" = failed ] && [ -n "$er" ] && [ "$er" != null ]; then
    pass no-premature-ready
  else
    fail no-premature-ready "final state $st, error ${er:-none}"
  fi

  raw_delete
  expect api-delete 200
  case "$REQ_BODY" in *'"state":"idle"'*) ;; *) fail api-delete "body lacks \"state\":\"idle\"" ;; esac

  raw_delete
  expect api-delete-idempotent 200

  logs=$(pm logs "$name" 2>&1 || true)
  echo "  service logs (token redacted):"
  show_logs "$name"
  if case "$logs" in *"$TOKEN"*) true ;; *) false ;; esac; then
    fail logs-no-secrets "token found in service logs"
  elif case "$logs" in *cvsmoke*) true ;; *) false ;; esac; then
    fail logs-no-secrets "source URL slug found in service logs"
  elif case "$logs" in *"$host"*) true ;; *) false ;; esac; then
    fail logs-no-secrets "$host found in service logs"
  else
    pass logs-no-secrets
  fi
}

# Default mode first; stop it before the public-mode run so only one service is up at a time.
SVC=$RUN_ID-svc
start_service "$SVC"
if [ "$LISTENING" = 1 ]; then
  api_checks "$SVC" default
  if [ -n "$STREAM_URL" ]; then stream_checks "$SVC" "$STREAM_URL"; fi
fi
pm rm -f "$SVC" >/dev/null 2>&1 || true

PUB=$RUN_ID-pub
start_service "$PUB" -e BEAMOS_PUBLIC_HTTPS=1
if [ "$LISTENING" = 1 ]; then
  api_checks "$PUB" public
  if [ -z "$STREAM_URL" ]; then stream_checks "$PUB" https://smoke.example/watch/cvsmoke; fi
fi

# ---- 5 service-browser-launch: the service's own launchGuarded, as uid 10001 behind the firewall, with no page load.
# Deterministic, unlike sandbox-process above, which races the synthetic source failing.
LAUNCH_SRC='const fs = require("fs"); const r = require("module").createRequire("/app/package.json");
(async () => {
  const g = await r("./relay-browser.cjs").launchGuarded({ chromium: r("playwright").chromium });
  try {
    // Match on argv[0] only: this script and its init process carry these strings in their own arguments. Chrome children rewrite their title into one space-joined string.
    const argvs = fs.readdirSync("/proc").filter((p) => /^[0-9]+$/.test(p)).map((p) => { try { return fs.readFileSync("/proc/" + p + "/cmdline", "utf8").split("\0"); } catch (e) { return [""]; } });
    const google = argvs.filter((a) => a[0].startsWith("/opt/google/chrome/"));
    const bundled = argvs.filter((a) => a[0].startsWith("/opt/ms-playwright/"));
    console.log(JSON.stringify({ version: g.browser.version(), google: google.length > 0, bundled: bundled.length > 0, nosandbox: google.concat(bundled).some((a) => a.join(" ").split(" ").includes("--no-sandbox")) }));
  } finally { await g.close(); }
})().catch((e) => { console.log("LAUNCH-ERROR " + (e.code || e.message)); process.exit(1); });'
track "$RUN_ID-launch"
rc=0
out=$(pm run --rm --name "$RUN_ID-launch" --network "$NET" "${SEC[@]}" -e "BEAMOS_ALLOWED_CLIENTS=$CIP" \
  "$IMAGE" node -e "$LAUNCH_SRC" 2>&1) || rc=$?
echo "  service-browser-launch: $(printf '%s\n' "$out" | grep -v '^beamos-entrypoint:' | tail -n 1)"
if [ -n "$EXPECT_CHROME_VERSION" ]; then
  want_browser="\"version\":\"$EXPECT_CHROME_VERSION\",\"google\":true,\"bundled\":false,\"nosandbox\":false"
else
  want_browser='"google":false,"bundled":true,"nosandbox":false'
fi
if [ "$rc" -eq 0 ] && grep -qF -- "$want_browser" <<<"$out"; then
  pass service-browser-launch
else
  fail service-browser-launch "exit $rc, want $want_browser, got: $out"
fi

echo "SUMMARY: $FAILS failed"
if [ "$FAILS" -gt 0 ]; then exit 1; fi
