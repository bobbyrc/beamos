#!/usr/bin/env bash
# Smoke test for deploy/compose/compose.yaml: follows the README quick start in an empty temporary
# directory with images that already exist locally, then checks that each protection the file sets is in force.
# Synthetic values only. Creates only ${RUN_ID}-* containers and volumes, a temp dir, and with LAN_CLIENT=1 one
# netns and one veth pair; it removes exactly what it created. The token and password are never printed.
# Docker (Linux, passwordless sudo):  ENGINE=docker VERSION=<tag> bash deploy/verify/compose-smoke.sh
# Podman (Mac):                       ENGINE=podman VERSION=<tag> LAN_CLIENT=0 bash deploy/verify/compose-smoke.sh
set -euo pipefail
# Inherited values would win over the test's own .env.
unset COMPOSE_FILE COMPOSE_PROFILES ${!BEAMOS_@}

ENGINE=${ENGINE:-docker}
VERSION=${VERSION:-}
RUN_ID=${RUN_ID:-cps$$}
LAN_CLIENT=${LAN_CLIENT:-}
PUBLIC_CHECKS=${PUBLIC_CHECKS:-1}
SRC=$(cd "$(dirname "$0")/.." && pwd)
COMPOSE_SRC=$SRC/compose
PROBE=$SRC/verify/probe.cjs
ORIGIN=https://beamos.example.test
BASE=http://127.0.0.1:18764

FAILS=0
FINISHED=0
COMPOSE_USED=0
BYSTANDER=0
NETNS_MADE=0
LINK_MADE=0
TMP=""
TOKEN=""
PW=""
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILS=$((FAILS + 1)); }
skip() { printf 'SKIP %s (%s)\n' "$1" "$2"; }
die() { printf 'compose-smoke: %s\n' "$*" >&2; exit 2; }

case "$ENGINE" in docker|podman) ;; *) die "ENGINE must be docker or podman" ;; esac
case "$VERSION" in
  "") die "VERSION is required: the local tag of ghcr.io/bobbyrc/beamos and beamos-web" ;;
  *[!A-Za-z0-9._-]*) die "VERSION may only contain letters, digits, . _ -" ;;
esac
case "$RUN_ID" in ""|*[!A-Za-z0-9_-]*) die "RUN_ID must match [A-Za-z0-9_-]+" ;; esac
if [ -z "$LAN_CLIENT" ]; then
  if [ "$ENGINE" = podman ]; then LAN_CLIENT=0; else LAN_CLIENT=1; fi
fi
case "$LAN_CLIENT" in 0|1) ;; *) die "LAN_CLIENT must be 0 or 1" ;; esac
case "$PUBLIC_CHECKS" in 0|1) ;; *) die "PUBLIC_CHECKS must be 0 or 1" ;; esac

RELAY_IMG=ghcr.io/bobbyrc/beamos:$VERSION
WEB_IMG=ghcr.io/bobbyrc/beamos-web:$VERSION
QUIET=""
if [ "$ENGINE" = docker ]; then QUIET="--progress quiet"; fi  # word-split on purpose
if [ "$ENGINE" = podman ]; then
  export PODMAN_COMPOSE_WARNING_LOGS=false
fi
export COMPOSE_PROJECT_NAME=$RUN_ID

command -v "$ENGINE" >/dev/null 2>&1 || die "$ENGINE is not installed"
"$ENGINE" compose version >/dev/null 2>&1 || die "$ENGINE compose is not available"
for img in "$RELAY_IMG" "$WEB_IMG"; do
  "$ENGINE" image inspect "$img" >/dev/null 2>&1 || die "$img is not local; this script never pulls or builds images"
done
# cleanup removes this project's volumes, so a project that already exists must never be reused.
for kind in "ps -a" "volume ls"; do
  # shellcheck disable=SC2086
  [ -z "$("$ENGINE" $kind -q --filter "label=com.docker.compose.project=$RUN_ID")" ] || die "a compose project named $RUN_ID already exists"
done
if (exec 3<>/dev/tcp/127.0.0.1/18764) 2>/dev/null; then
  die "127.0.0.1:18764 is already answering; stop that listener first"
fi

LAN_IP=127.0.0.1
VH=""
VC=""
if [ "$LAN_CLIENT" = 1 ]; then
  [ "$(uname -s)" = Linux ] || die "LAN_CLIENT=1 needs Linux (netns); use LAN_CLIENT=0"
  sudo -n true 2>/dev/null || die "LAN_CLIENT=1 needs passwordless sudo"
  if [ -n "$(ip -4 route show | grep '^192\.168\.77\.' || true)" ]; then
    die "192.168.77.0/24 already has a route; the test LAN would clash with it"
  fi
  [ ! -e "/run/netns/$RUN_ID" ] || die "netns $RUN_ID already exists"
  LAN_IP=192.168.77.1
  KEY=$(printf '%s' "$RUN_ID" | cksum | cut -d' ' -f1)
  VH=bh$KEY   # interface names must stay within 15 characters
  VC=bc$KEY
  ip link show "$VH" >/dev/null 2>&1 && die "interface $VH already exists"
fi

cleanup() {
  local rc=$?
  cd / || true
  if [ "$BYSTANDER" = 1 ]; then "$ENGINE" rm -f "$RUN_ID-bystander" >/dev/null 2>&1 || true; fi
  if [ "$COMPOSE_USED" = 1 ] && [ -n "$TMP" ]; then
    (cd "$TMP" && "$ENGINE" compose $QUIET down -v >/dev/null 2>&1) || echo "compose-smoke: compose down failed; check $RUN_ID resources" >&2
  fi
  if [ "$LINK_MADE" = 1 ]; then sudo ip link del "$VH" >/dev/null 2>&1 || true; fi
  if [ "$NETNS_MADE" = 1 ]; then sudo ip netns delete "$RUN_ID" >/dev/null 2>&1 || true; fi
  if [ -n "$TMP" ]; then rm -rf "$TMP"; fi
  # bash 3.2 reports $? as 0 in the EXIT trap after a set -u abort, so status alone cannot be trusted.
  if [ "$FINISHED" = 0 ] && [ "$rc" = 0 ]; then echo "compose-smoke: aborted before the summary" >&2; exit 1; fi
}
trap cleanup EXIT

# subst STRING FROM TO: literal replacement of every FROM in STRING (no glob or regex meaning).
subst() {
  local s=$1 from=$2 to=$3 out=""
  if [ -z "$from" ]; then printf '%s' "$s"; return; fi
  while [ "${s#*"$from"}" != "$s" ]; do
    out="$out${s%%"$from"*}$to"
    s=${s#*"$from"}
  done
  printf '%s%s' "$out" "$s"
}

# Output is redacted so a leaked secret is never printed.
redact() {
  local s=$1
  s=$(subst "$s" "$TOKEN" "[redacted-token]")
  s=$(subst "$s" "$PW" "[redacted-password]")
  printf '%s\n' "$s"
}

dc() { "$ENGINE" compose $QUIET "$@"; }   # $QUIET is empty for podman, so it adds no argument there
ins() { "$ENGINE" inspect -f "$2" "$1" 2>/dev/null || true; }
ip_of() {
  local out
  out=$("$ENGINE" inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$1" 2>/dev/null || true)
  set -- $out   # word-split on purpose: one address per container on the default network
  printf '%s\n' "${1:-}"
}
check() { # NAME WANT GOT
  if [ "$3" = "$2" ]; then pass "$1"; else fail "$1" "want $2, got $3"; fi
}
# norm_caps LIST: sorted, CAP_ prefix dropped, one line.
norm_caps() {
  for c in $1; do printf '%s\n' "${c#CAP_}"; done | sort | tr '\n' ' ' | sed 's/ *$//'
}
# has_opts OPTS WORD...: true when every WORD is one of the comma-separated mount options.
has_opts() {
  local have=$1 w
  shift
  for w in "$@"; do
    case ",$have," in *",$w,"*) ;; *) return 1 ;; esac
  done
}
# Mount options of MOUNTPOINT as seen by the container's own mount table.
MOUNT_SH='while read -r _ _ _ _ m o _; do [ "$m" = "$1" ] && opts=$o; done < /proc/self/mountinfo; printf "%s\n" "${opts:-}"'
mount_opts() { "$ENGINE" exec "$1" sh -c "$MOUNT_SH" sh "$2" 2>/dev/null || true; }
mount_check() { # NAME CID MOUNTPOINT WORD...
  local name=$1 cid=$2 mp=$3 o
  shift 3
  o=$(mount_opts "$cid" "$mp")
  if [ -n "$o" ] && has_opts "$o" "$@"; then pass "$name"; else fail "$name" "$mp options: ${o:-not mounted}; want $*"; fi
}
st() { "$ENGINE" exec "$1" stat -c '%a %u %g' "$2" 2>&1 || true; }

# Finds the service process by a pattern in its command line and prints its uid, caps and no_new_privs.
# $$ is excluded so the shell running this loop never matches itself.
PROC_SH='pat=$1; for d in /proc/[0-9]*; do
  [ "$d" = "/proc/$$" ] && continue
  grep -aq -- "$pat" "$d/cmdline" 2>/dev/null || continue
  grep -q "^Uid:[[:space:]]*10001[[:space:]]" "$d/status" 2>/dev/null || continue
  grep -E "^(Uid|CapEff|CapPrm|CapBnd|NoNewPrivs):" "$d/status"; exit 0
done; echo NO_PROCESS >&2; exit 1'

# abort MSG DETAIL: records the failure, shows redacted logs, and stops the run.
abort() {
  fail "$1" "$2"
  if [ "$COMPOSE_USED" = 1 ]; then
    echo "  compose logs (tail 50, redacted):"
    logs=$(dc logs --tail 50 2>&1 || true)
    redact "$logs" | sed 's/^/    /'
  fi
  FINISHED=1
  echo "SUMMARY: $FAILS failed"
  exit 1
}

# Preparation: a fresh directory holding only the files the README quick start copies.
if [ "$LAN_CLIENT" = 1 ]; then
  sudo ip netns add "$RUN_ID"
  NETNS_MADE=1
  sudo ip link add "$VH" type veth peer name "$VC"
  LINK_MADE=1
  sudo ip link set "$VC" netns "$RUN_ID"
  sudo ip addr add 192.168.77.1/24 dev "$VH"
  sudo ip link set "$VH" up
  sudo ip netns exec "$RUN_ID" ip addr add 192.168.77.2/24 dev "$VC"
  sudo ip netns exec "$RUN_ID" ip link set "$VC" up
fi

TMP=$(mktemp -d "${TMPDIR:-/tmp}/compose-smoke.XXXXXX")
cd "$TMP"
cp "$COMPOSE_SRC/compose.yaml" "$COMPOSE_SRC/seccomp.json" .
sed -e "s|^BEAMOS_LAN_IP=.*|BEAMOS_LAN_IP=$LAN_IP|" \
    -e "s|^BEAMOS_WEB_ORIGIN=.*|BEAMOS_WEB_ORIGIN=$ORIGIN|" \
    -e "s|^BEAMOS_VERSION=.*|BEAMOS_VERSION=$VERSION|" "$COMPOSE_SRC/env.example" > .env.new
mv .env.new .env
if [ "$ENGINE" = podman ]; then
  cp "$COMPOSE_SRC/podman.yaml" .
  printf 'COMPOSE_FILE=compose.yaml:podman.yaml\n' >> .env
fi

# Step 2: the web container refuses to start without its secrets, and says which one is missing.
COMPOSE_USED=1
rc=0
out=$(dc run --rm --no-deps -T web 2>&1) || rc=$?
case "$out" in *"secret beamos-token missing"*) named=1 ;; *) named=0 ;; esac
case "$out" in *Traceback*) traceback=1 ;; *) traceback=0 ;; esac
if [ "$rc" = 66 ] && [ "$named" = 1 ] && [ "$traceback" = 0 ]; then
  pass web-failclosed
else
  fail web-failclosed "exit $rc (want 66), missing-secret message $named, traceback $traceback"
fi

# Step 3: setup writes the secrets once. The password is random and synthetic, and is kept out of argv.
PW=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
printf 'chromecast\nTest TV\n192.0.2.50\n%s\n%s\n' "$PW" "$PW" > setup-input
rc=0
out=$(dc run -T --rm setup < setup-input 2>&1) || rc=$?
rm -f setup-input
case "$out" in *"Done. Start Beamos"*) done_ok=1 ;; *) done_ok=0 ;; esac
if [ "$rc" = 0 ] && [ "$done_ok" = 1 ]; then pass setup; else fail setup "exit $rc; output: $(redact "$out" | tr '\n' ' ' | cut -c1-300)"; fi
rc=0
out=$(dc run -T --rm setup < /dev/null 2>&1) || rc=$?
case "$out" in *"Already set up"*) again_ok=1 ;; *) again_ok=0 ;; esac
if [ "$rc" != 0 ] && [ "$again_ok" = 1 ]; then pass setup-refuses-rerun; else fail setup-refuses-rerun "exit $rc, no 'Already set up' message"; fi

# Step 4: start both containers and wait for their health checks.
TO=""
if command -v timeout >/dev/null 2>&1; then TO="timeout 120"; fi
rc=0
out=$($TO "$ENGINE" compose $QUIET up -d --wait 2>&1) || rc=$?
if [ "$rc" != 0 ]; then abort up "compose up exit $rc"; fi
R=$(dc ps -q relay)
W=$(dc ps -q web)
[ -n "$R" ] && [ -n "$W" ] || abort up "relay or web container not found after up"
for pair in "relay:$R" "web:$W"; do
  h=$(ins "${pair#*:}" '{{.State.Health.Status}}')
  check "healthy-${pair%%:*}" healthy "$h"
done

# Step 5: the container settings from inspect.
check relay-readonly-rootfs true "$(ins "$R" '{{.HostConfig.ReadonlyRootfs}}')"
check relay-not-privileged false "$(ins "$R" '{{.HostConfig.Privileged}}')"
check relay-memory 3221225472 "$(ins "$R" '{{.HostConfig.Memory}}')"
check relay-memswap 3221225472 "$(ins "$R" '{{.HostConfig.MemorySwap}}')"
check relay-cpus 2000000000 "$(ins "$R" '{{.HostConfig.NanoCpus}}')"
check relay-pids 512 "$(ins "$R" '{{.HostConfig.PidsLimit}}')"
check relay-shm 268435456 "$(ins "$R" '{{.HostConfig.ShmSize}}')"
relay_net=$(ins "$R" '{{.HostConfig.NetworkMode}}')
if [ "$relay_net" != host ] && [ -n "$relay_net" ]; then pass relay-not-host-network; else fail relay-not-host-network "network mode $relay_net"; fi
relay_so=$(ins "$R" '{{range .HostConfig.SecurityOpt}}{{.}} {{end}}')
case "$relay_so" in *no-new-privileges*) pass relay-no-new-privileges ;; *) fail relay-no-new-privileges "SecurityOpt: $relay_so" ;; esac
if [ "$ENGINE" = docker ]; then
  case "$relay_so" in
    *seccomp=unconfined*) fail relay-seccomp "seccomp is unconfined" ;;
    *seccomp=*) pass relay-seccomp ;;
    *) fail relay-seccomp "no seccomp profile in SecurityOpt" ;;
  esac
  relay_drop=$(norm_caps "$(ins "$R" '{{range .HostConfig.CapDrop}}{{.}} {{end}}')")
  relay_add=$(norm_caps "$(ins "$R" '{{range .HostConfig.CapAdd}}{{.}} {{end}}')")
  check relay-capdrop ALL "$relay_drop"
  check relay-capadd "$(norm_caps 'NET_ADMIN SETUID SETGID SETPCAP SYS_CHROOT CHOWN KILL')" "$relay_add"
else
  skip relay-capdrop-capadd-inspect "podman expands the capability lists; step 6 checks the live capabilities"
fi
relay_port=$("$ENGINE" port "$R" 2>&1 || true)
check relay-port "18763/tcp -> $LAN_IP:18763" "$relay_port"

check web-readonly-rootfs true "$(ins "$W" '{{.HostConfig.ReadonlyRootfs}}')"
check web-memory 536870912 "$(ins "$W" '{{.HostConfig.Memory}}')"
check web-memswap 536870912 "$(ins "$W" '{{.HostConfig.MemorySwap}}')"
check web-cpus 1000000000 "$(ins "$W" '{{.HostConfig.NanoCpus}}')"
check web-pids 256 "$(ins "$W" '{{.HostConfig.PidsLimit}}')"
check web-user 10001:10001 "$(ins "$W" '{{.Config.User}}')"
web_so=$(ins "$W" '{{range .HostConfig.SecurityOpt}}{{.}} {{end}}')
case "$web_so" in *no-new-privileges*) pass web-no-new-privileges ;; *) fail web-no-new-privileges "SecurityOpt: $web_so" ;; esac
if [ "$ENGINE" = docker ]; then
  web_drop=$(norm_caps "$(ins "$W" '{{range .HostConfig.CapDrop}}{{.}} {{end}}')")
  web_add=$(norm_caps "$(ins "$W" '{{range .HostConfig.CapAdd}}{{.}} {{end}}')")
  check web-capdrop ALL "$web_drop"
  check web-no-capadd "" "$web_add"
else
  skip web-capdrop-capadd-inspect "podman expands the capability lists; step 6 checks the live capabilities"
fi
web_port=$("$ENGINE" port "$W" 2>&1 || true)
check web-port "18764/tcp -> 127.0.0.1:18764" "$web_port"

# Step 6: the service processes run as uid 10001 with no capabilities and no_new_privs set.
for pair in "relay:$R:service.cjs" "web:$W:beamos_web"; do
  rest=${pair#*:}
  cid=${rest%%:*}
  pat=${rest#*:}
  proc=$("$ENGINE" exec "$cid" sh -c "$PROC_SH" sh "$pat" 2>&1) || proc="none: $proc"
  zeros=$(printf '%s\n' "$proc" | grep -cE '^Cap(Eff|Prm|Bnd):[[:space:]]*0{16}$' || true)
  uid_ok=$(printf '%s\n' "$proc" | grep -cE '^Uid:[[:space:]]*10001[[:space:]]' || true)
  nnp=$(printf '%s\n' "$proc" | grep -cE '^NoNewPrivs:[[:space:]]*1$' || true)
  if [ "$zeros" = 3 ] && [ "$uid_ok" = 1 ] && [ "$nnp" = 1 ]; then
    pass "${pair%%:*}-process"
  else
    fail "${pair%%:*}-process" "want Uid 10001, CapEff/CapPrm/CapBnd all zero, NoNewPrivs 1"
  fi
done

# Step 7: mounts, owners and modes.
if [ "$ENGINE" = docker ]; then NOEXEC=noexec; else NOEXEC=""; fi   # docker's tmpfs volume adds noexec; podman's does not
mount_check relay-run-beamos "$R" /run/beamos rw nosuid nodev $NOEXEC
check relay-run-beamos-mode "700 10001 10001" "$(st "$R" /run/beamos)"
mount_check web-run-beamos "$W" /run/beamos ro nosuid nodev $NOEXEC
check web-run-beamos-mode "700 10001 10001" "$(st "$W" /run/beamos)"
mount_check relay-plugins "$R" /var/lib/beamos-plugins ro
check relay-plugins-mode "700 10001 10001" "$(st "$R" /var/lib/beamos-plugins)"
mount_check web-plugins "$W" /var/lib/beamos-plugins rw
check web-plugins-mode "700 10001 10001" "$(st "$W" /var/lib/beamos-plugins)"
check web-state-mode "700 10001 10001" "$(st "$W" /var/lib/beamos-web)"
mount_check relay-tmp "$R" /tmp rw nosuid nodev
mount_check web-tmp "$W" /tmp rw nosuid nodev
mount_check relay-secrets "$R" /run/secrets ro
mount_check web-secrets "$W" /run/secrets ro
relay_secrets=$("$ENGINE" exec "$R" ls -A /run/secrets 2>&1 || true)
check relay-secrets-only-token beamos-token "$relay_secrets"
check relay-token-mode "400 0 0" "$(st "$R" /run/secrets/beamos-token)"
if "$ENGINE" exec --user 10001:10001 "$R" cat /run/secrets/beamos-token >/dev/null 2>&1; then
  fail relay-token-unreadable "uid 10001 can read the relay token"
else
  pass relay-token-unreadable
fi
for f in beamos-token beamos-web-password-hash beamos-tvs; do
  check "web-secret-$f-mode" "400 10001 10001" "$(st "$W" "/run/secrets/$f")"
done
ro_out=$("$ENGINE" exec --user 0:0 "$R" sh -c ': > /app/beamos-ro-probe' 2>&1 || true)
case "$ro_out" in *"Read-only file system"*) pass relay-app-readonly ;; *) fail relay-app-readonly "write to /app: $ro_out" ;; esac
ro_out=$("$ENGINE" exec --user 0:0 "$W" sh -c ': > /app/beamos-ro-probe' 2>&1 || true)
case "$ro_out" in *"Read-only file system"*) pass web-app-readonly ;; *) fail web-app-readonly "write to /app: $ro_out" ;; esac

# Step 8: sign-in through the web page. The password and cookie are read from files, never printed.
printf '{"password": "%s"}' "$PW" > "$TMP/login.json"
printf '{"password": "%s"}' "wrong-$PW" > "$TMP/wrong.json"
wrong=$(curl -s -m 10 -o /dev/null -w '%{http_code}' -X POST -H "Origin: $ORIGIN" \
  -H 'Content-Type: application/json' --data-binary "@$TMP/wrong.json" "$BASE/api/login" || true)
check login-wrong-password 401 "$wrong"
code=$(curl -s -m 10 -o /dev/null -D "$TMP/login.hdr" -w '%{http_code}' -X POST -H "Origin: $ORIGIN" \
  -H 'Content-Type: application/json' --data-binary "@$TMP/login.json" "$BASE/api/login" || true)
case "$code" in 2??) pass login-right-password ;; *) fail login-right-password "status $code" ;; esac
ck=$(tr -d '\r' < "$TMP/login.hdr" | sed -n 's/^[Ss]et-[Cc]ookie: __Host-beamos=\([^;]*\).*/\1/p' | head -n 1)
if [ -n "$ck" ]; then pass login-cookie; else fail login-cookie "no __Host-beamos cookie in the response"; fi
body=$(curl -s -m 10 -H "Cookie: __Host-beamos=$ck" "$BASE/api/status" || true)
if grep -Eq '"reachable": ?true' <<<"$body" && grep -Eq '"state": ?"idle"' <<<"$body"; then
  pass status-through-relay
else
  fail status-through-relay "status response lacks reachable true or state idle"
fi
anon=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$BASE/api/status" || true)
check status-without-cookie 401 "$anon"

# Step 9: egress. A bystander on the default network is the target; the relay's own firewall must refuse it.
"$ENGINE" run -d --name "$RUN_ID-bystander" --user 10001:10001 --workdir /tmp "$WEB_IMG" \
  python -m http.server 8080 >/dev/null
BYSTANDER=1
BIP=$(ip_of "$RUN_ID-bystander")
ctl=""
for i in 1 2 3 4 5 6 7 8 9 10; do
  ctl=$("$ENGINE" run --rm --user 10001:10001 "$WEB_IMG" python -c \
    "import urllib.request; print(urllib.request.urlopen('http://$BIP:8080/', timeout=3).status)" 2>/dev/null) && break
  sleep 1
done
check bystander-reachable-from-bridge 200 "${ctl:-}"
pargs=(-e PROBE_MODE=egress "-e" "PROBE_DENY_TCP=$BIP:8080" "-e" "PROBE_DENY_URLS=http://$BIP:8080/")
if [ "$PUBLIC_CHECKS" = 0 ]; then
  pargs=("${pargs[@]}" -e PROBE_ALLOW_TCP=skip -e PROBE_ALLOW_URL=skip)
fi
rc=0
pout=$(dc run --rm -T "${pargs[@]}" relay node -e "$(cat "$PROBE")" 2>&1) || rc=$?
printf '%s\n' "$pout" | { grep '^{' || true; } | cut -c1-200 | sed 's/^/    /'
if [ "$rc" = 0 ]; then pass egress-probe; else fail egress-probe "probe exit $rc"; fi

# Step 10: the live relay firewall: default drop in both chains, and the input drop names the host's address.
GW=$("$ENGINE" exec "$R" ip -4 route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "via") print $(i + 1)}' | head -n 1 || true)
nft_in=$("$ENGINE" exec --user 0:0 "$R" nft list chain inet beamos input 2>&1 || true)
nft_drop=$(printf '%s' "$nft_in" | tr '\n\t' '  ' | grep -oE 'ip saddr \{[^}]*\} drop' || true)
nft_drop=$(printf '%s' "$nft_drop" | tr ',' ' ')
nft_out=$("$ENGINE" exec --user 0:0 "$R" nft list chain inet beamos output 2>&1 || true)
case "$nft_in" in *"policy drop"*) in_policy=1 ;; *) in_policy=0 ;; esac
case "$nft_out" in *"policy drop"*) out_policy=1 ;; *) out_policy=0 ;; esac
if [ "$in_policy" = 1 ] && [ "$out_policy" = 1 ]; then pass relay-firewall-policy-drop; else fail relay-firewall-policy-drop "input $in_policy, output $out_policy"; fi
case "$nft_drop" in *" $LAN_IP "*) lan_named=1 ;; *) lan_named=0 ;; esac
case "$nft_drop" in *" $GW "*) gw_named=1 ;; *) gw_named=0 ;; esac
if [ -n "$GW" ] && [ "$lan_named" = 1 ] && [ "$gw_named" = 1 ]; then
  pass relay-firewall-input-drop
else
  fail relay-firewall-input-drop "input drop rule lacks $LAN_IP or gateway $GW"
fi

# Step 11: ingress. A private client on the default network is answered with 401; without a token it is refused.
RIP=$(ip_of "$R")
rc=0
code=$("$ENGINE" run --rm --user 10001:10001 "$WEB_IMG" python -c "import urllib.request,urllib.error as e
try:
 print(urllib.request.urlopen('http://$RIP:18763/streams/current', timeout=5).status)
except e.HTTPError as x:
 print(x.code)" 2>/dev/null) || rc=$?
check ingress-bridge-client-answered 401 "${code:-}"
if [ "$LAN_CLIENT" = 1 ]; then
  rc=0
  code=$(sudo ip netns exec "$RUN_ID" curl -s -m 4 -o /dev/null -w '%{http_code}' \
    http://192.168.77.1:18763/streams/current) || rc=$?
  if [ "$rc" = 0 ]; then check ingress-lan-tv-answered 401 "$code"; else fail ingress-lan-tv-answered "curl exit $rc"; fi
  rc=0
  curl -s -m 4 -o /dev/null http://192.168.77.1:18763/streams/current || rc=$?
  check ingress-host-blocked 28 "$rc"
else
  skip ingress-lan-tv-answered "LAN_CLIENT=0"
  skip ingress-host-blocked "LAN_CLIENT=0"
fi

# Step 12: the token and the password appear in neither inspect nor logs. The token is read here, never printed.
TOKEN=$("$ENGINE" exec "$R" cat /run/secrets/beamos-token 2>/dev/null || true)
if [ -z "$TOKEN" ]; then
  fail no-secret-leaks "relay token unreadable"
else
  all=$({ "$ENGINE" inspect "$R" "$W"; "$ENGINE" logs "$R"; "$ENGINE" logs "$W"; } 2>&1 || true)
  case "$all" in
    *"$TOKEN"*|*"$PW"*) fail no-secret-leaks "a synthetic secret appears in inspect or logs (not printed)" ;;
    *) pass no-secret-leaks ;;
  esac
fi

# Step 13: the relay ends by itself on the stop signal. 137 means the engine had to kill it after 10 seconds.
label=$("$ENGINE" exec "$R" cat /proc/1/attr/current 2>/dev/null | tr -d '\0' || true)
"$ENGINE" stop -t 10 "$R" >/dev/null 2>&1 || true
code=$(ins "$R" '{{.State.ExitCode}}')
if [ "$code" = 0 ]; then pass relay-stops-on-sigterm; else fail relay-stops-on-sigterm "want exit 0, got: $code; AppArmor label: ${label:-none}"; fi

FINISHED=1
echo "SUMMARY: $FAILS failed"
if [ "$FAILS" -gt 0 ]; then exit 1; fi
