#!/usr/bin/env bash
# Smoke test for deploy/beamos-web.service and the relay unit: runs each unit's real ExecStart
# (rendered with test values) against synthetic secrets, then checks the web controller's startup,
# secret permissions, loopback port, socket access and fail-closed behaviour.
# Synthetic values only. Creates only ${RUN_ID}-* resources and the three beamos-* secrets below, and removes exactly what it created.
# The token, password hash and TV credential are never printed.
set -euo pipefail

PODMAN=${PODMAN:-podman}          # word list, deliberately word-split
REMOTE=${REMOTE:-}
IMAGE=${IMAGE:-localhost/beamos:latest}
WEB_IMAGE=${WEB_IMAGE:-localhost/beamos-web:latest}
PEER_IMAGE=${PEER_IMAGE:-$WEB_IMAGE}   # image for the one-off password-hash run
RUN_ID=${RUN_ID:-ws$$}
RELAY_NETWORK=${RELAY_NETWORK:-slirp4netns:port_handler=slirp4netns,enable_ipv6=false,allow_host_loopback=false,cidr=10.41.0.0/24}
WEB_NETWORK=${WEB_NETWORK:-slirp4netns:port_handler=slirp4netns,enable_ipv6=false,allow_host_loopback=false,cidr=10.42.0.0/24}
RELAY_PORT=${RELAY_PORT:-28763}
WEB_PORT=${WEB_PORT:-28764}
# VERIFY_NO_CPU_LIMIT=1: test on hosts whose user cgroup lacks the cpu controller; the units still require it.
VERIFY_NO_CPU_LIMIT=${VERIFY_NO_CPU_LIMIT:-}
# WEB_EXTRA_ARGS: podman arguments the web drop-in adds (deploy/README.md, optional API keys); empty by default.
WEB_EXTRA_ARGS=${WEB_EXTRA_ARGS:-}
UNIT_DIR=${UNIT_DIR:-$(cd "$(dirname "$0")/.." && pwd)}

case "$RUN_ID" in ""|*[!A-Za-z0-9_-]*) echo "RUN_ID must match [A-Za-z0-9_-]+" >&2; exit 2 ;; esac

# shellcheck disable=SC2086
pm() {
  if [ -n "$REMOTE" ]; then
    ssh "$REMOTE" "$(printf '%q ' $PODMAN "$@")"
  else
    $PODMAN "$@"
  fi
}

FAILS=0
FINISHED=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILS=$((FAILS + 1)); }
skip() { printf 'SKIP %s (%s)\n' "$1" "$2"; }

CONTAINERS=""
VOLUME_MADE=0
SECRETS_MADE=""
TOKEN=""
PWHASH=""
CRED=""
ARGS=()
cleanup() {
  local rc=$? c s
  for c in $CONTAINERS; do pm rm -f "$c" >/dev/null 2>&1 || true; done
  if [ "$VOLUME_MADE" = 1 ]; then for v in "$RUN_ID-vol" "$RUN_ID-state" "$RUN_ID-plugins" "$RUN_ID-pf-relay" "$RUN_ID-pf-web"; do pm volume rm -f "$v" >/dev/null 2>&1 || true; done; fi
  for s in $SECRETS_MADE; do pm secret rm "$s" >/dev/null 2>&1 || true; done
  # bash 3.2 reports $? as 0 in the EXIT trap after a set -u abort, so status alone cannot be trusted.
  if [ "$FINISHED" = 0 ] && [ "$rc" = 0 ]; then echo "web-smoke: aborted before the summary" >&2; exit 1; fi
}
trap cleanup EXIT

track() {
  if pm container exists "$1"; then echo "SETUP FAILED: $1 already exists" >&2; exit 1; fi
  CONTAINERS="$CONTAINERS $1"
}
track_volume() {
  if pm volume exists "$1"; then echo "SETUP FAILED: volume $1 already exists" >&2; exit 1; fi
}

# subst STRING FROM TO: literal replacement of every FROM in STRING (no glob or regex meaning).
subst() {
  local s=$1 from=$2 to=$3 out=""
  while [ "${s#*"$from"}" != "$s" ]; do
    out="$out${s%%"$from"*}$to"
    s=${s#*"$from"}
  done
  printf '%s%s' "$out" "$s"
}

# Logs are redacted so a leaked secret is never printed.
show_logs() {
  local logs
  logs=$(pm logs "$1" 2>&1 || true)
  logs=$(subst "$logs" "$TOKEN" "[redacted-token]")
  logs=$(subst "$logs" "$PWHASH" "[redacted-hash]")
  logs=$(subst "$logs" "$CRED" "[redacted-cred]")
  printf '%s\n' "$logs" | sed 's/^/    /'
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

# wait_web NAME: up to 30 s until the container runs and its /healthz answers 200.
wait_web() {
  local i=0 running out
  while [ "$i" -lt 30 ]; do
    running=$(pm container inspect --format '{{.State.Running}}' "$1" 2>/dev/null || true)
    if [ "$running" = true ]; then
      out=$(pm exec "$1" python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:18764/healthz',timeout=5).status)" 2>/dev/null || true)
      if [ "$out" = 200 ]; then return 0; fi
    fi
    i=$((i + 1)); sleep 1
  done
  return 1
}

# unit_cmd FILE KIND [TVS_SECRET]: the unit's ExecStart as a podman argument string, with test values substituted.
# Only the unit's own ExecStart is read; the test-only changes are the ones listed in the checks below.
unit_cmd() {
  local s="" line on=0
  while IFS= read -r line; do
    if [ "$on" = 0 ]; then
      case "$line" in ExecStart=*) on=1; line=${line#ExecStart=} ;; *) continue ;; esac
    fi
    case "$line" in
      *\\) s="$s ${line%\\}" ;;
      *) s="$s $line"; break ;;
    esac
  done < "$1"
  s=${s# /usr/bin/podman }
  s=${s#run }   # callers run `pm run "${ARGS[@]}"`
  s=$(subst "$s" '--cidfile=%t/%n.ctr-id' '')
  s=$(subst "$s" '--sdnotify=conmon' '')
  s=$(subst "$s" '$$' '$')
  s=$(subst "$s" '${BEAMOS_TOKEN_SECRET}' 'beamos-token')
  if [ "$2" = relay ]; then
    s=$(subst "$s" '${BEAMOS_PODMAN_NETWORK}' "$RELAY_NETWORK")
    s=$(subst "$s" '${BEAMOS_LAN_IP}' '127.0.0.1')
    s=$(subst "$s" '${BEAMOS_ALLOWED_CLIENTS}' '192.0.2.1')
    s=$(subst "$s" '${BEAMOS_EGRESS_DENY}' '')
    s=$(subst "$s" '${BEAMOS_HLS_LOG}' '')
    s=$(subst "$s" '--name beamos ' "--name $RUN_ID-relay ")
    s=$(subst "$s" '127.0.0.1:18763:18763' "127.0.0.1:$RELAY_PORT:18763")
    s=$(subst "$s" 'localhost/beamos:latest' "$IMAGE")
  else
    s=$(subst "$s" '${BEAMOS_WEB_PASSWORD_HASH_SECRET}' 'beamos-web-password-hash')
    s=$(subst "$s" '${BEAMOS_TVS_SECRET}' "${3:-beamos-tvs}")
    s=$(subst "$s" '$BEAMOS_WEB_EXTRA_ARGS' "$WEB_EXTRA_ARGS")
    s=$(subst "$s" '${BEAMOS_WEB_PODMAN_NETWORK}' "$WEB_NETWORK")
    s=$(subst "$s" '${BEAMOS_WEB_ORIGIN}' 'https://beamos.example.test')
    s=$(subst "$s" '--name beamos-web ' "--name $RUN_ID-web ")
    s=$(subst "$s" '127.0.0.1:18764:18764' "127.0.0.1:$WEB_PORT:18764")
    s=$(subst "$s" 'localhost/beamos-web:latest' "$WEB_IMAGE")
  fi
  s=$(subst "$s" 'beamos-control:' "$RUN_ID-vol:")
  s=$(subst "$s" 'beamos-web-state:' "$RUN_ID-state:")
  s=$(subst "$s" '--volume=beamos-plugins:' "--volume=$RUN_ID-plugins:")
  printf '%s' "$s"
}

# to_args STRING: sets ARGS to the words of a podman argument string (quoted script kept whole).
to_args() {
  local a kept=()
  eval "ARGS=($1)"
  if [ "$VERIFY_NO_CPU_LIMIT" = 1 ]; then
    for a in "${ARGS[@]}"; do
      case "$a" in --cpus=*) ;; *) kept+=("$a") ;; esac
    done
    ARGS=("${kept[@]}")
  fi
}

# mksecret NAME VALUE: creates a podman secret from stdin and records it for cleanup.
mksecret() {
  printf %s "$2" | pm secret create "$1" - >/dev/null
  SECRETS_MADE="$SECRETS_MADE $1"
}

# fresh_side SIDE VOL SCRIPT [USER]: one-off run of SCRIPT with VOL as the plugin store, mounted by the relay or web image.
# The web side runs as 10001 and writes; the relay side is ro and runs as the image default unless USER is given.
fresh_side() {
  local side=$1 vol=$2 script=$3 user=${4:-} img=$IMAGE mode=ro u=()
  if [ "$side" = web ]; then img=$WEB_IMAGE; mode=rw; user=${user:-10001:10001}; fi
  if [ -n "$user" ]; then u=(--user "$user"); fi
  pm run --rm --network none --cap-drop=all --security-opt=no-new-privileges --read-only ${u[@]+"${u[@]}"} \
    -v "$vol:/var/lib/beamos-plugins:$mode,nosuid,nodev,noexec" --entrypoint sh "$img" -c "$script"
}

# fresh_plugins NAME FIRST VOL: a new empty volume mounted first by FIRST (relay or web) must show 700 10001 10001 from both
# images; the web side writes a file that the relay side, as uid 10001, must read back.
fresh_plugins() {
  local name=$1 first=$2 vol=$3 second got1 got2 back stat_sh='stat -c "%a %u %g" /var/lib/beamos-plugins'
  second=relay
  if [ "$first" = relay ]; then second=web; fi
  got1=$(fresh_side "$first" "$vol" "$stat_sh" 2>&1) || got1="run failed: $got1"
  got2=$(fresh_side "$second" "$vol" "$stat_sh" 2>&1) || got2="run failed: $got2"
  fresh_side web "$vol" 'printf fresh > /var/lib/beamos-plugins/fresh.txt' >/dev/null 2>&1 || true
  back=$(fresh_side relay "$vol" 'cat /var/lib/beamos-plugins/fresh.txt' 10001:10001 2>&1) || back="read failed: $back"
  if [ "$got1" = "700 10001 10001" ] && [ "$got2" = "700 10001 10001" ] && [ "$back" = fresh ]; then
    pass "$name"
  else
    fail "$name" "first mount by $first: $got1; second mount: $got2; read back: $back"
  fi
}

# ---- 0 static: the units name the documented secrets with the expected owners and modes
WEB_UNIT="$UNIT_DIR/beamos-web.service"
RELAY_UNIT="$UNIT_DIR/beamos.service"
web_secret_lines=$(grep -cE '^  --secret=\$\{BEAMOS_[A-Z_]+_SECRET\},type=mount,target=(beamos-token|beamos-web-password-hash|beamos-tvs),uid=10001,gid=10001,mode=0400 \\$' "$WEB_UNIT" || true)
if [ "$web_secret_lines" = 3 ]; then pass web-unit-secrets; else fail web-unit-secrets "want 3 web secret lines (uid/gid 10001, mode 0400, target=), got $web_secret_lines"; fi
relay_secret_lines=$(grep -cE '^  --secret=\$\{BEAMOS_TOKEN_SECRET\},type=mount,target=beamos-token,uid=0,gid=0,mode=0400 \\$' "$RELAY_UNIT" || true)
if [ "$relay_secret_lines" = 1 ]; then pass relay-unit-secret; else fail relay-unit-secret "want beamos-token root-only line in $RELAY_UNIT"; fi

# ---- 1 setup (failures abort)
SECRET_NAMES=$(pm secret ls --format '{{.Name}}')
for n in beamos-token beamos-web-password-hash beamos-tvs; do
  case $'\n'"$SECRET_NAMES"$'\n' in
    *$'\n'"$n"$'\n'*) echo "SETUP FAILED: secret $n already exists in this store" >&2; exit 1 ;;
  esac
done
track_volume "$RUN_ID-vol"
track_volume "$RUN_ID-state"
track_volume "$RUN_ID-plugins"
track_volume "$RUN_ID-pf-relay"
track_volume "$RUN_ID-pf-web"
pm volume create "$RUN_ID-vol" >/dev/null
pm volume create "$RUN_ID-state" >/dev/null
pm volume create "$RUN_ID-plugins" >/dev/null
VOLUME_MADE=1

TOKEN=$(openssl rand -hex 32)
PWHASH=$(pm run --rm --network none "$PEER_IMAGE" python -c "from beamos_web.auth import hash_password; print(hash_password('synthetic-password'), end='')") \
  || { echo "SETUP FAILED: password hash generation" >&2; exit 1; }
CRED="synthetic-cred-$(openssl rand -hex 8)"
TVS="[{\"id\":\"test-tv\",\"name\":\"Test TV\",\"host\":\"192.0.2.50\",\"identifier\":\"synthetic-id\",\"credentials\":\"$CRED\"}]"
mksecret beamos-token "$TOKEN"
mksecret beamos-web-password-hash "$PWHASH"
mksecret beamos-tvs "$TVS"

# ---- 2 relay unit
RELAY_CMD=$(unit_cmd "$RELAY_UNIT" relay)
echo "rendered relay: $RELAY_CMD"
to_args "$RELAY_CMD"
track "$RUN_ID-relay"
rc=0; out=$(pm run "${ARGS[@]}" 2>&1) || rc=$?
if [ "$rc" = 0 ] && wait_listening "$RUN_ID-relay" 40; then
  pass relay-unit-start
else
  fail relay-unit-start "run exit $rc, no 'listening' line within 40 s; run output: $out"
  show_logs "$RUN_ID-relay"
fi

# ---- 3 web unit
WEB_CMD=$(unit_cmd "$WEB_UNIT" web)
echo "rendered web: $WEB_CMD"
to_args "$WEB_CMD"
track "$RUN_ID-web"
rc=0; out=$(pm run "${ARGS[@]}" 2>&1) || rc=$?
if [ "$rc" = 0 ] && wait_web "$RUN_ID-web"; then
  pass web-unit-start
else
  fail web-unit-start "run exit $rc, container not running or /healthz not 200 within 30 s; run output: $out"
  show_logs "$RUN_ID-web"
fi

# ---- 4 checks on the running web container
WEB_NAME="$RUN_ID-web"
WANT_PERMS=$'/run/secrets/beamos-token 400 10001 10001\n/run/secrets/beamos-web-password-hash 400 10001 10001\n/run/secrets/beamos-tvs 400 10001 10001'
got=$(pm exec "$WEB_NAME" stat -c '%n %a %u %g' /run/secrets/beamos-token /run/secrets/beamos-web-password-hash /run/secrets/beamos-tvs 2>&1) || got="stat failed: $got"
if [ "$got" = "$WANT_PERMS" ]; then pass web-secret-perms; else fail web-secret-perms "got: $(printf '%s' "$got" | tr '\n' ';')"; fi

got=$(pm exec "$RUN_ID-relay" stat -c '%a %u %g' /run/secrets/beamos-token 2>&1) || got="stat failed: $got"
denied=$(pm exec --user 10001:10001 "$RUN_ID-relay" sh -c 'cat /run/secrets/beamos-token >/dev/null 2>&1 && echo READABLE || echo DENIED' 2>&1) || denied="exec failed: $denied"
if [ "$got" = "400 0 0" ] && [ "$denied" = DENIED ]; then
  pass relay-secret-root-only
else
  fail relay-secret-root-only "stat: $got; uid 10001 read: $denied"
fi

# Python run inside the web container: argv[1]=yes sends the bearer token read from the secret file.
SOCK_PY='import socket,sys
h=b""
if sys.argv[1]=="yes": h=b"Authorization: Bearer "+open("/run/secrets/beamos-token").read().strip().encode()+b"\r\n"
s=socket.socket(socket.AF_UNIX); s.connect("/run/beamos/api.sock")
m=sys.argv[2] if len(sys.argv)>2 else "GET"; p=sys.argv[3] if len(sys.argv)>3 else "/streams/current"
s.sendall(m.encode()+b" "+p.encode()+b" HTTP/1.0\r\n"+h+b"\r\n")
d=b""
while True:
    c=s.recv(65536)
    if not c: break
    d+=c
head,_,body=d.partition(b"\r\n\r\n")
print(head.split(b"\r\n")[0].decode())
print(body.decode(errors="replace"))'

auth_out=$(pm exec "$WEB_NAME" python -c "$SOCK_PY" yes 2>&1) || auth_out="exec failed: $auth_out"
printf '  web-socket-auth -> %s\n' "$(printf '%s' "$auth_out" | tr '\n' ';')"
case "$auth_out" in
  *" 200 "*'"state":"idle"'*) pass web-socket-auth ;;
  *) fail web-socket-auth "want status 200 and \"state\":\"idle\"" ;;
esac

unauth_out=$(pm exec "$WEB_NAME" python -c "$SOCK_PY" no 2>&1) || unauth_out="exec failed: $unauth_out"
printf '  web-socket-unauth -> %s\n' "$(printf '%s' "$unauth_out" | tr '\n' ';')"
case "$unauth_out" in
  *" 401 "*) pass web-socket-unauth ;;
  *) fail web-socket-unauth "want status 401" ;;
esac

if pm exec "$WEB_NAME" touch /run/beamos/x >/dev/null 2>&1; then
  fail web-volume-ro "write to /run/beamos succeeded"
else
  pass web-volume-ro
fi

# Plugin store: the image's directory (700, uid and gid 10001) is copied into the empty volume on first mount.
got=$(pm exec "$WEB_NAME" stat -c '%a %u %g' /var/lib/beamos-plugins 2>&1) || got="stat failed: $got"
relay_got=$(pm exec "$RUN_ID-relay" stat -c '%a %u %g' /var/lib/beamos-plugins 2>&1) || relay_got="stat failed: $relay_got"
if [ "$got" = "700 10001 10001" ] && [ "$relay_got" = "700 10001 10001" ]; then pass plugins-perms; else fail plugins-perms "web: $got; relay: $relay_got"; fi

# The relay mounts the store read-only: the write must fail with EROFS, not a permission error.
rc=0; ro_out=$(pm exec --user 10001:10001 "$RUN_ID-relay" touch /var/lib/beamos-plugins/x 2>&1) || rc=$?
if [ "$rc" != 0 ] && case "$ro_out" in *"Read-only file system"*) true ;; *) false ;; esac; then
  pass relay-plugins-ro
else
  fail relay-plugins-ro "want a failed touch with 'Read-only file system', exit $rc: $ro_out"
fi

# The web container installs a synthetic plugin, the relay reloads and serves it, then the web container removes it.
HELLO_JS="module.exports = { apiVersion: 1, create: () => ({ routes: [{ method: 'GET', path: '/hello', handler: () => ({ json: { hello: 1 } }) }] }) };"
rc=0; pm exec "$WEB_NAME" sh -c 'mkdir -p /var/lib/beamos-plugins/installed/hello && printf "%s\n" "$1" > /var/lib/beamos-plugins/installed/hello/relay.cjs' sh "$HELLO_JS" >/dev/null 2>&1 || rc=$?
reload=$(pm exec "$WEB_NAME" python -c "$SOCK_PY" yes POST /plugins/reload 2>&1) || reload="exec failed: $reload"
hello=$(pm exec "$WEB_NAME" python -c "$SOCK_PY" yes GET /hello 2>&1) || hello="exec failed: $hello"
reload_ok=0; hello_ok=0
case "$reload" in *" 200 "*'"name":"hello","source":"installed","loaded":true,"error":null'*) reload_ok=1 ;; esac
case "$hello" in *" 200 "*'{"hello":1}'*) hello_ok=1 ;; esac
if [ "$rc" = 0 ] && [ "$reload_ok" = 1 ] && [ "$hello_ok" = 1 ]; then pass plugins-reload-add; else fail plugins-reload-add "write exit $rc; reload: $(printf '%s' "$reload" | tr '\n' ';'); GET /hello: $(printf '%s' "$hello" | tr '\n' ';')"; fi

rc=0; pm exec "$WEB_NAME" rm -r /var/lib/beamos-plugins/installed/hello >/dev/null 2>&1 || rc=$?
gone=$(pm exec "$WEB_NAME" python -c "$SOCK_PY" yes POST /plugins/reload 2>&1) || gone="exec failed: $gone"
gone_hello=$(pm exec "$WEB_NAME" python -c "$SOCK_PY" yes GET /hello 2>&1) || gone_hello="exec failed: $gone_hello"
gone_ok=0; hello_404=0
case "$gone" in *" 200 "*) gone_ok=1 ;; esac
case "$gone" in *'"hello"'*) gone_ok=0 ;; esac
case "$gone_hello" in *" 404 "*) hello_404=1 ;; esac
if [ "$rc" = 0 ] && [ "$gone_ok" = 1 ] && [ "$hello_404" = 1 ]; then pass plugins-reload-remove; else fail plugins-reload-remove "rm exit $rc; reload: $(printf '%s' "$gone" | tr '\n' ';'); GET /hello: $(printf '%s' "$gone_hello" | tr '\n' ';')"; fi

unauth_reload=$(pm exec "$WEB_NAME" python -c "$SOCK_PY" no POST /plugins/reload 2>&1) || unauth_reload="exec failed: $unauth_reload"
case "$unauth_reload" in *" 401 "*) pass plugins-reload-unauth ;; *) fail plugins-reload-unauth "want status 401" ;; esac

# Fresh volumes: the first mount by either image must leave the same directory for the other.
fresh_plugins plugins-fresh-relay-first relay "$RUN_ID-pf-relay"
fresh_plugins plugins-fresh-web-first web "$RUN_ID-pf-web"

# Saved settings: the state directory and both files are 0700/0600 owned by uid 10001.
got=$(pm exec "$WEB_NAME" stat -c '%a %u' /var/lib/beamos-web /var/lib/beamos-web/password-hash /var/lib/beamos-web/tvs.json 2>&1 | tr '\n' ' ') || got="stat failed: $got"
if [ "$got" = "700 10001 600 10001 600 10001 " ]; then pass web-state-perms; else fail web-state-perms "got: $got"; fi

# The root filesystem stays read-only; only the state volume is writable.
if pm exec "$WEB_NAME" touch /app/x >/dev/null 2>&1; then
  fail web-rootfs-ro "write to /app succeeded"
else
  pass web-rootfs-ro
fi

# The seeded TV list holds the synthetic TV id. The grep is silent, so the content is never printed.
if pm exec "$WEB_NAME" python -c 'import json;json.load(open("/var/lib/beamos-web/tvs.json"))' >/dev/null 2>&1 \
  && pm exec "$WEB_NAME" grep -q '"test-tv"' /var/lib/beamos-web/tvs.json >/dev/null 2>&1; then
  pass web-state-seeded
else
  fail web-state-seeded "tvs.json is missing, does not parse, or lacks the synthetic TV"
fi

# Finds the web process by its command line and prints its uid and capability sets.
WEB_PROC_SH='for d in /proc/[0-9]*; do
  [ "$d" = "/proc/$$" ] && continue
  grep -aq beamos_web "$d/cmdline" 2>/dev/null || continue
  grep -q "^Uid:[[:space:]]*10001[[:space:]]" "$d/status" 2>/dev/null || continue
  grep -E "^(Uid|CapEff|CapPrm|CapBnd):" "$d/status"; exit 0
done; echo NO_PROCESS >&2; exit 1'
proc=$(pm exec "$WEB_NAME" sh -c "$WEB_PROC_SH" 2>&1) || proc="none: $proc"
printf '  web-process -> %s\n' "$(printf '%s' "$proc" | tr '\n\t' '; ')"
zeros=$(printf '%s\n' "$proc" | grep -cE '^Cap(Eff|Prm|Bnd):[[:space:]]*0{16}$' || true)
uid_ok=$(printf '%s\n' "$proc" | grep -cE '^Uid:[[:space:]]*10001[[:space:]]' || true)
if [ "$zeros" = 3 ] && [ "$uid_ok" = 1 ]; then pass web-process; else fail web-process "want Uid 10001 and CapEff/CapPrm/CapBnd all zero"; fi

port=$(pm port "$WEB_NAME" 2>&1) || port="port failed: $port"
if [ "$port" = "18764/tcp -> 127.0.0.1:$WEB_PORT" ]; then pass web-port-loopback; else fail web-port-loopback "got: $port"; fi

# web-rotation-target: a new TVS secret name mounted at the same in-container path serves the web unit.
mksecret "$RUN_ID-tvs-v2" "$TVS"
ROT_CMD=$(unit_cmd "$WEB_UNIT" web "$RUN_ID-tvs-v2")
ROT_CMD=$(subst "$ROT_CMD" "--name $RUN_ID-web " "--name $RUN_ID-web2 ")
ROT_CMD=$(subst "$ROT_CMD" "--publish=127.0.0.1:$WEB_PORT:18764" '')
to_args "$ROT_CMD"
track "$RUN_ID-web2"
rc=0; out=$(pm run "${ARGS[@]}" 2>&1) || rc=$?
if [ "$rc" = 0 ] && wait_web "$RUN_ID-web2"; then
  got=$(pm exec "$RUN_ID-web2" stat -c '%a %u %g' /run/secrets/beamos-tvs 2>&1) || got="stat failed: $got"
  if [ "$got" = "400 10001 10001" ]; then pass web-rotation-target; else fail web-rotation-target "got: $got"; fi
else
  fail web-rotation-target "run exit $rc, no healthz 200 within 30 s; run output: $out"
  show_logs "$RUN_ID-web2"
fi
pm rm -f "$RUN_ID-web2" >/dev/null 2>&1 || true
pm secret rm "$RUN_ID-tvs-v2" >/dev/null 2>&1 || true

# web-failclosed-missing: no beamos-tvs secret. Foreground, no -d, own name.
MISS_CMD=$(subst "$WEB_CMD" ' -d ' ' ')
MISS_CMD=$(subst "$MISS_CMD" "--name $RUN_ID-web " "--name $RUN_ID-web-miss ")
MISS_CMD=$(subst "$MISS_CMD" '--secret=beamos-tvs,type=mount,target=beamos-tvs,uid=10001,gid=10001,mode=0400' '')
MISS_CMD=$(subst "$MISS_CMD" "--publish=127.0.0.1:$WEB_PORT:18764" '')   # the running web container holds this port
to_args "$MISS_CMD"
track "$RUN_ID-web-miss"
rc=0; out=$(pm run "${ARGS[@]}" 2>&1) || rc=$?
msg=no; case "$out" in *"beamos-web: secret beamos-tvs missing or empty"*) msg=yes ;; esac
tb=no; case "$out" in *Traceback*) tb=yes ;; esac
if [ "$rc" = 66 ] && [ "$msg" = yes ] && [ "$tb" = no ]; then
  pass web-failclosed-missing
else
  fail web-failclosed-missing "want exit 66 with the missing-secret message and no Traceback; exit $rc, output: $out"
fi

# web-failclosed-empty: an empty secret is mounted as beamos-tvs; the -s guard must reject it.
src=0; serr=$(printf '' | pm secret create "$RUN_ID-empty" - 2>&1) || src=$?
if [ "$src" = 0 ]; then
  SECRETS_MADE="$SECRETS_MADE $RUN_ID-empty"
  EMPTY_CMD=$(subst "$WEB_CMD" ' -d ' ' ')
  EMPTY_CMD=$(subst "$EMPTY_CMD" "--name $RUN_ID-web " "--name $RUN_ID-web-empty ")
  EMPTY_CMD=$(subst "$EMPTY_CMD" '--secret=beamos-tvs,type=mount,target=beamos-tvs,uid=10001,gid=10001,mode=0400' "--secret=$RUN_ID-empty,type=mount,target=beamos-tvs,uid=10001,gid=10001,mode=0400")
  EMPTY_CMD=$(subst "$EMPTY_CMD" "--publish=127.0.0.1:$WEB_PORT:18764" '')
  to_args "$EMPTY_CMD"
  track "$RUN_ID-web-empty"
  rc=0; out=$(pm run "${ARGS[@]}" 2>&1) || rc=$?
  msg=no; case "$out" in *"beamos-web: secret beamos-tvs missing or empty"*) msg=yes ;; esac
  tgt=no; case "$out" in *target*) tgt=yes ;; esac
  if [ "$rc" != 66 ] && [ "$tgt" = yes ]; then
    skip web-failclosed-empty "podman rejects target= for mount secrets: $out"
  elif [ "$rc" = 66 ] && [ "$msg" = yes ]; then
    pass web-failclosed-empty
  else
    fail web-failclosed-empty "want exit 66 with the missing-secret message; exit $rc, output: $out"
  fi
else
  skip web-failclosed-empty "podman secret create exit $src: $(printf '%s' "$serr" | head -c 200); the -s guard is defence in depth"
fi

# no-secret-leaks: the running containers' inspect and logs contain none of the synthetic values.
leak=no
for c in "$RUN_ID-relay" "$WEB_NAME"; do
  all=$(pm inspect "$c" 2>&1 || true; pm logs "$c" 2>&1 || true)
  for v in "$TOKEN" "$PWHASH" "$CRED"; do
    case "$all" in *"$v"*) leak=yes ;; esac
  done
done
if [ "$leak" = no ]; then pass no-secret-leaks; else fail no-secret-leaks "a synthetic secret value appears in inspect or logs (not printed)"; fi

# relay-stops-on-sigterm: the signal must reach node through the init process, while the web container is connected.
# 137 means podman had to kill it. The unit runs with --rm, so the exit code comes from a wait begun before the stop.
# Rootful Podman on Ubuntu 24.04 cannot pass: AppArmor labels the container "<podman's profile>//&crun", and that profile
# only allows signals to its own plain name, so the kernel denies the init process's signal (deploy/README.md, section 2).
label=$(pm exec --user 0:0 "$RUN_ID-relay" cat /proc/1/attr/current 2>/dev/null | tr -d '\0' || true)
code=$({ pm wait "$RUN_ID-relay" & sleep 2; pm stop -t 10 "$RUN_ID-relay" >/dev/null 2>&1 || true; wait; } 2>&1 | head -1)
case "$code $label" in
  "0 "*) pass relay-stops-on-sigterm ;;
  "137 containers-default-"*"//&"*) skip relay-stops-on-sigterm "AppArmor blocks signals inside this container: $label" ;;
  *) fail relay-stops-on-sigterm "want exit 0, got: $code; AppArmor label: ${label:-none}" ;;
esac

FINISHED=1
echo "SUMMARY: $FAILS failed"
if [ "$FAILS" -gt 0 ]; then exit 1; fi
