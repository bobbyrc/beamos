#!/usr/bin/env bash
# Smoke test for the relay's private Unix socket API on a named volume.
# The relay serves the same bearer-authenticated API as TCP, on /run/beamos/api.sock.
# Peers stand in for the web controller: only a container that mounts the volume can reach the socket.
# Synthetic token only. Creates only uniquely named ${RUN_ID}-* resources and removes exactly those.
set -euo pipefail

PODMAN=${PODMAN:-podman}          # word list, deliberately word-split
REMOTE=${REMOTE:-}
IMAGE=${IMAGE:-localhost/beamos:latest}
RUN_ID=${RUN_ID:-ss$$}
# RELAY_NETWORK: the entrypoint needs an IPv4 nameserver in /etc/resolv.conf, which --network none may not write.
# Peers always use --network none; only relays get this network.
RELAY_NETWORK=${RELAY_NETWORK:-slirp4netns:enable_ipv6=false,allow_host_loopback=false,cidr=10.41.0.0/24}
# VERIFY_NO_CPU_LIMIT=1: test on hosts whose user cgroup lacks the cpu controller; the unit still requires it.
VERIFY_NO_CPU_LIMIT=${VERIFY_NO_CPU_LIMIT:-}

case "$RUN_ID" in ""|*[!A-Za-z0-9_-]*) echo "RUN_ID must match [A-Za-z0-9_-]+" >&2; exit 2 ;; esac

SEC=(--init --read-only --tmpfs=/tmp:rw,nosuid,nodev,size=256m --shm-size=256m
     --cap-drop=all --cap-add=NET_ADMIN --cap-add=SETUID --cap-add=SETGID --cap-add=SETPCAP --cap-add=SYS_CHROOT --cap-add=CHOWN --cap-add=KILL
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
VOLUME_MADE=0
VOLUME2_MADE=0
SECRET_MADE=0
TOKEN=""
track() {
  if pm container exists "$1"; then echo "SETUP FAILED: $1 already exists" >&2; exit 1; fi
  CONTAINERS="$CONTAINERS $1"
}
track_volume() {
  if pm volume exists "$1"; then echo "SETUP FAILED: volume $1 already exists" >&2; exit 1; fi
}
cleanup() {
  local c
  for c in $CONTAINERS; do pm rm -f "$c" >/dev/null 2>&1 || true; done
  if [ "$VOLUME_MADE" = 1 ]; then pm volume rm -f "$RUN_ID-vol" >/dev/null 2>&1 || true; fi
  if [ "$VOLUME2_MADE" = 1 ]; then pm volume rm -f "$RUN_ID-vol2" >/dev/null 2>&1 || true; fi
  if [ "$SECRET_MADE" = 1 ]; then pm secret rm beamos-token >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT

# Logs are redacted so a leaked token is never printed.
show_logs() {
  local logs
  logs=$(pm logs "$1" 2>&1 || true)
  printf '%s\n' "$logs" | sed -e "s/$TOKEN/[redacted-token]/g" | sed 's/^/    /'
}

# start_relay NAME VOLUME: detached relay with the socket contract.
start_relay() {
  track "$1"
  pm run -d --name "$1" --network "$RELAY_NETWORK" "${SEC[@]}" \
    --secret beamos-token,type=mount,uid=0,gid=0,mode=0400 -e BEAMOS_HOST=0.0.0.0 -e BEAMOS_BASE_URL=http://192.0.2.10:18763 \
    -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 -e BEAMOS_API_SOCKET=/run/beamos/api.sock \
    -v "$2:/run/beamos:rw,nosuid,nodev,noexec" "$IMAGE" >/dev/null
}

# wait_listening NAME SECS: succeeds once the container logs a 'listening' line.
wait_listening() {
  local i=0 l
  while [ "$i" -lt "$2" ]; do
    l=$(pm logs "$1" 2>&1 || true)
    case "$l" in *listening*) return 0 ;; esac
    i=$((i + 1)); sleep 1
  done
  return 1
}

count_listening() {
  local n
  n=$(pm logs "$1" 2>&1 | grep -c listening || true)
  printf '%s' "${n:-0}"
}

# ---- 1 setup (failures abort)
track_volume "$RUN_ID-vol"
pm volume create "$RUN_ID-vol" >/dev/null
VOLUME_MADE=1

# Production mounts the secret as /run/secrets/beamos-token; the entrypoint loads it.
SECRET_NAMES=$(pm secret ls --format '{{.Name}}')
case $'\n'"$SECRET_NAMES"$'\n' in
  *$'\n'beamos-token$'\n'*)
    fail relay-listening "beamos-token secret already exists in this store"
    exit 1 ;;
esac
TOKEN=$(openssl rand -hex 32)
printf %s "$TOKEN" | pm secret create beamos-token - >/dev/null
SECRET_MADE=1

RELAY_STARTED=0
if start_relay "$RUN_ID-relay" "$RUN_ID-vol"; then RELAY_STARTED=1; fi

listening=0
if [ "$RELAY_STARTED" = 1 ] && wait_listening "$RUN_ID-relay" 30; then listening=1; fi
if [ "$listening" = 1 ]; then
  pass relay-listening
else
  fail relay-listening "no 'listening' log line within 30 s (container started: $RELAY_STARTED)"
  show_logs "$RUN_ID-relay"
fi

# ---- 2 helpers (peer = the beamos image run as the web controller stand-in)
EXPECT_PERMS=$'/run/beamos 700 10001 10001 directory\n/run/beamos/api.sock 600 10001 10001 socket'

# socket_perms NAME: directory and socket owner, mode and type inside the relay.
socket_perms() {
  local out
  # Container root lacks DAC_OVERRIDE and cannot enter the 0700 directory; stat as its owner.
  out=$(pm exec --user 10001:10001 "$RUN_ID-relay" stat -c '%n %a %u %g %F' /run/beamos /run/beamos/api.sock 2>&1) || out="stat failed: $out"
  printf '  %s -> %s\n' "$1" "$(printf '%s' "$out" | tr '\n' ';')"
  if [ "$out" = "$EXPECT_PERMS" ]; then pass "$1"; else fail "$1" "want $(printf '%s' "$EXPECT_PERMS" | tr '\n' ';'), got $(printf '%s' "$out" | tr '\n' ';')"; fi
}

# Node script run in the peer: prints "STATUS <code> <body>" or "ERROR <code>".
# Token only reaches the peer when A=yes (env T); A=wrong sends a literal wrong token.
PEER_JS='const h={};const a=process.env.A;if(a==="yes")h.Authorization="Bearer "+process.env.T;else if(a==="wrong")h.Authorization="Bearer wrong";const r=require("http").request({socketPath:"/run/beamos/api.sock",method:process.env.M,path:process.env.P,headers:h},s=>{let b="";s.on("data",c=>b+=c);s.on("end",()=>console.log("STATUS "+s.statusCode+" "+b))});r.on("error",e=>console.log("ERROR "+e.code));r.end();'

# peer_req NAME METHOD PATH AUTH(yes|no|wrong) [extra podman args...]: sets PEER_OUT (STATUS/ERROR line) and PEER_RAW.
peer_req() {
  local name=$1 method=$2 path=$3 auth=$4 rc=0
  shift 4
  local tenv=()
  if [ "$auth" = yes ]; then tenv=(-e "T=$TOKEN"); fi
  track "$RUN_ID-peer-$name"
  PEER_RAW=$(pm run --rm --name "$RUN_ID-peer-$name" --user 10001:10001 --read-only --cap-drop=all \
    --security-opt=no-new-privileges --network none ${@+"$@"} ${tenv[@]+"${tenv[@]}"} \
    -e "A=$auth" -e "M=$method" -e "P=$path" --entrypoint node "$IMAGE" -e "$PEER_JS" 2>&1) || rc=$?
  PEER_OUT=$(printf '%s\n' "$PEER_RAW" | grep -E '^(STATUS|ERROR) ' | head -n 1 || true)
  if [ -z "$PEER_OUT" ]; then PEER_OUT="no STATUS/ERROR line (exit ${rc:-0})"; fi
}

# expect_peer NAME WANT_STATUS [BODY_SUBSTRING]
expect_peer() {
  printf '  %s -> %s\n' "$1" "$PEER_OUT"
  case "$PEER_OUT" in
    "STATUS $2 "*"${3:-}"*) pass "$1" ;;
    *) fail "$1" "want STATUS $2 with '${3:-}', got: $PEER_OUT" ;;
  esac
}

# expect_peer_err NAME CODE
expect_peer_err() {
  printf '  %s -> %s\n' "$1" "$PEER_OUT"
  if [ "$PEER_OUT" = "ERROR $2" ]; then pass "$1"; else fail "$1" "want ERROR $2, got: $PEER_OUT"; fi
}

# Scans /proc for the node process running as uid 10001 and prints its capability sets.
# Matched by command line, because Node 24 names its main thread MainThread.
CAPS_SH='for d in /proc/[0-9]*; do
  s=$d/status; [ -r "$s" ] || continue
  tr "\0" " " < "$d/cmdline" 2>/dev/null | grep -q "^node " || continue
  grep -q "^Uid:[[:space:]]*10001[[:space:]]" "$s" 2>/dev/null || continue
  grep -E "^Cap(Eff|Prm|Bnd):" "$s"; exit 0
done; echo NO_NODE_10001 >&2; exit 1'

run_checks() {
  local before after i logs zeros caps

  socket_perms socket-perms

  # relay-no-caps: the uid 10001 process must hold no capabilities (CHOWN is not retained)
  caps=$(pm exec "$RUN_ID-relay" sh -c "$CAPS_SH" 2>&1) || caps="none: $caps"
  printf '  relay-no-caps -> %s\n' "$(printf '%s' "$caps" | tr '\n\t' '; ')"
  zeros=$(printf '%s\n' "$caps" | grep -cE '^Cap(Eff|Prm|Bnd):[[:space:]]*0{16}$' || true)
  if [ "$zeros" = 3 ]; then pass relay-no-caps; else fail relay-no-caps "want CapEff, CapPrm, CapBnd all zero for uid 10001 node"; fi

  # 3 authenticated request through the read-only mount
  peer_req auth-ok GET /streams/current yes -v "$RUN_ID-vol:/run/beamos:ro"
  expect_peer socket-auth-ok 200 '"state":"idle"'

  # 4 unauthorized rejections
  peer_req unauth GET /streams/current no -v "$RUN_ID-vol:/run/beamos:ro"
  expect_peer socket-unauth 401
  peer_req wrong-token GET /streams/current wrong -v "$RUN_ID-vol:/run/beamos:ro"
  expect_peer socket-wrong-token 401

  # 5 delete
  peer_req delete DELETE /streams/current yes -v "$RUN_ID-vol:/run/beamos:ro"
  expect_peer socket-delete 200

  # 5b reload on a relay with no plugin store: an empty plugin list
  peer_req reload POST /plugins/reload yes -v "$RUN_ID-vol:/run/beamos:ro"
  expect_peer socket-plugins-reload 200 '"plugins":[]'

  # 6 no mount, no access
  peer_req no-mount GET /streams/current yes
  expect_peer_err socket-no-mount ENOENT

  # 7 mounted but a different UID (directory is 0700 owned by 10001)
  peer_req other-uid GET /streams/current yes -v "$RUN_ID-vol:/run/beamos:ro" --user 10002:10002
  expect_peer_err socket-other-uid EACCES

  # live-preserved: a second relay on the same volume must not take over the live socket
  if start_relay "$RUN_ID-relay2" "$RUN_ID-vol"; then
    if wait_listening "$RUN_ID-relay2" 20; then
      fail socket-live-preserved "second relay reached listening on the live socket path"
    else
      pass socket-live-preserved
    fi
  else
    fail socket-live-preserved "second relay container could not be started"
  fi
  pm rm -f "$RUN_ID-relay2" >/dev/null 2>&1 || true
  peer_req live-auth GET /streams/current yes -v "$RUN_ID-vol:/run/beamos:ro"
  expect_peer socket-live-auth 200 '"state":"idle"'

  # 8 restart: wait for a new listening line, then repeat the authenticated request and permissions
  before=$(count_listening "$RUN_ID-relay")
  pm restart "$RUN_ID-relay" >/dev/null
  i=0
  after=$before
  while [ "$i" -lt 30 ]; do
    after=$(count_listening "$RUN_ID-relay")
    if [ "$after" -gt "$before" ]; then break; fi
    i=$((i + 1)); sleep 1
  done
  if [ "$after" -gt "$before" ]; then
    pass socket-restart-listening
  else
    fail socket-restart-listening "no new 'listening' line within 30 s after restart"
    show_logs "$RUN_ID-relay"
  fi
  peer_req restart-auth GET /streams/current yes -v "$RUN_ID-vol:/run/beamos:ro"
  expect_peer socket-restart-auth 200 '"state":"idle"'
  socket_perms socket-restart-perms

  # 9 the token must not appear in relay logs
  logs=$(pm logs "$RUN_ID-relay" 2>&1 || true)
  logs2=$(pm logs "$RUN_ID-relay2" 2>&1 || true)
  if case "$logs$logs2" in *"$TOKEN"*) true ;; *) false ;; esac; then
    fail socket-logs-no-token "token found in relay logs"
  else
    pass socket-logs-no-token
  fi

  # occupied-preserved: a regular file on api.sock must survive and keep the relay from listening
  track_volume "$RUN_ID-vol2"
  pm volume create "$RUN_ID-vol2" >/dev/null
  VOLUME2_MADE=1
  if start_relay "$RUN_ID-prep" "$RUN_ID-vol2" && wait_listening "$RUN_ID-prep" 30; then
    pass socket-occupied-prep
  else
    fail socket-occupied-prep "preparation relay on $RUN_ID-vol2 did not reach listening"
  fi
  pm stop "$RUN_ID-prep" >/dev/null 2>&1 || true
  track "$RUN_ID-put"
  if pm run --rm --name "$RUN_ID-put" --user 10001:10001 --network none \
    -v "$RUN_ID-vol2:/run/beamos:rw,nosuid,nodev,noexec" --entrypoint sh "$IMAGE" \
    -c 'rm -f /run/beamos/api.sock; echo keep > /run/beamos/api.sock' >/dev/null 2>&1; then
    pass socket-occupied-put
  else
    fail socket-occupied-put "could not place a regular file at api.sock as uid 10001"
  fi
  if start_relay "$RUN_ID-occ" "$RUN_ID-vol2" && wait_listening "$RUN_ID-occ" 20; then
    fail socket-occupied-not-listening "relay reached listening with an occupied api.sock"
  else
    pass socket-occupied-not-listening
  fi
  track "$RUN_ID-cat"
  got=$(pm run --rm --name "$RUN_ID-cat" --user 10001:10001 --network none \
    -v "$RUN_ID-vol2:/run/beamos:ro" --entrypoint cat "$IMAGE" /run/beamos/api.sock 2>&1) || got="read failed: $got"
  if [ "$got" = keep ]; then pass socket-occupied-preserved; else fail socket-occupied-preserved "want content 'keep', got: $got"; fi
}

if [ "$listening" = 1 ]; then run_checks; fi

echo "SUMMARY: $FAILS failed"
if [ "$FAILS" -gt 0 ]; then exit 1; fi
