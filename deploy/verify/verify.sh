#!/usr/bin/env bash
# Network-isolation and hardening checks for the Beamos image.
# Creates only uniquely named ${RUN_ID}-* resources and removes exactly those.
set -euo pipefail

DIR=$(cd "$(dirname "$0")" && pwd)
PODMAN=${PODMAN:-podman}          # word list, deliberately word-split
REMOTE=${REMOTE:-}
IMAGE=${IMAGE:-localhost/beamos:latest}
PEER_IMAGE=${PEER_IMAGE:-docker.io/library/alpine:3}
RUN_ID=${RUN_ID:-cv$$}
PUBLIC_CHECKS=${PUBLIC_CHECKS:-1}
PUBLISHED_NETWORK=${PUBLISHED_NETWORK:-}
# PUBLIC_NETWORK: extra egress probe on this network (the production one) for DNS and public 443 positive controls.
PUBLIC_NETWORK=${PUBLIC_NETWORK:-}
CLIENT_LOOPBACK_NETWORK=${CLIENT_LOOPBACK_NETWORK:-slirp4netns:allow_host_loopback=true}
CLIENT_LOOPBACK_ADDR=${CLIENT_LOOPBACK_ADDR:-10.0.2.2}
VERIFY_PORT=${VERIFY_PORT:-28763}
# VERIFY_NETWORK: reuse an existing network (Podman 3.4 on Ubuntu 22.04 cannot create CNI 1.0.0 networks).
VERIFY_NETWORK=${VERIFY_NETWORK:-}
NET=${VERIFY_NETWORK:-$RUN_ID-net}
# VERIFY_NO_CPU_LIMIT=1: test on hosts whose user cgroup lacks the cpu controller; the unit still requires it.
VERIFY_NO_CPU_LIMIT=${VERIFY_NO_CPU_LIMIT:-}

case "$RUN_ID" in ""|*[!A-Za-z0-9_-]*) echo "RUN_ID must match [A-Za-z0-9_-]+" >&2; exit 2 ;; esac

SEC=(--init --read-only --tmpfs=/tmp:rw,nosuid,nodev,size=256m --shm-size=256m
     --cap-drop=all --cap-add=NET_ADMIN --cap-add=SETUID --cap-add=SETGID --cap-add=SETPCAP --cap-add=SYS_CHROOT --cap-add=CHOWN --cap-add=KILL
     --security-opt=no-new-privileges --memory=3g --memory-swap=3g --cpus=2 --pids-limit=512)
SEC_FULL=("${SEC[@]}")   # unit-flags checks the full list, including --cpus=2
if [ "$VERIFY_NO_CPU_LIMIT" = 1 ]; then
  SEC_CPU=()
  for f in "${SEC[@]}"; do
    case "$f" in --cpus=2) ;; *) SEC_CPU+=("$f") ;; esac
  done
  SEC=("${SEC_CPU[@]}")
fi
SEC_NOCAP=()
for f in "${SEC[@]}"; do
  case "$f" in --cap-add=*) ;; *) SEC_NOCAP+=("$f") ;; esac
done

PROBE_SRC=$(cat "$DIR/probe.cjs")   # setup failure aborts here
EXTRA=()
if [ "$PUBLIC_CHECKS" = 0 ]; then EXTRA=(-e PROBE_ALLOW_TCP=skip -e PROBE_ALLOW_URL=skip); fi
# EXPECT_CHROME_VERSION: the image is Containerfile.chrome; the probe's sandboxed browser must report exactly this version.
EXPECT_CHROME_VERSION=${EXPECT_CHROME_VERSION:-}
EXPECT_ARGS=()
if [ -n "$EXPECT_CHROME_VERSION" ]; then EXPECT_ARGS=(-e "PROBE_EXPECT_BROWSER_VERSION=$EXPECT_CHROME_VERSION"); fi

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

CONTAINERS=""
NET_MADE=0
NET2_MADE=0
SECRET_MADE=0
VOL_MADE=0
VOL2_MADE=0; VOL3_MADE=0
track() {
  if pm container exists "$1"; then echo "SETUP FAILED: $1 already exists" >&2; exit 1; fi
  CONTAINERS="$CONTAINERS $1"
}
cleanup() {
  local c
  for c in $CONTAINERS; do pm rm -f "$c" >/dev/null 2>&1 || true; done
  if [ "$NET_MADE" = 1 ]; then pm network rm "$NET" >/dev/null 2>&1 || true; fi
  if [ "$NET2_MADE" = 1 ]; then pm network rm "$RUN_ID-cgnat" >/dev/null 2>&1 || true; fi
  if [ "$SECRET_MADE" = 1 ]; then pm secret rm beamos-token >/dev/null 2>&1 || true; fi
  if [ "$VOL_MADE" = 1 ]; then pm volume rm "$RUN_ID-vol" >/dev/null 2>&1 || true; fi
  if [ "$VOL2_MADE" = 1 ]; then pm volume rm "$RUN_ID-vol2" >/dev/null 2>&1 || true; fi
  if [ "$VOL3_MADE" = 1 ]; then pm volume rm "$RUN_ID-vol3" >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT

ip_of() { pm inspect -f "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" "$1" 2>/dev/null || true; }
need_ip() { if [ -z "$2" ]; then echo "SETUP FAILED: no IP for $1" >&2; exit 1; fi; }

# ---- 0 unit-flags
unit=$(grep -v '^[[:space:]]*#' "$DIR/../beamos.service")
missing=0
for f in "${SEC_FULL[@]}"; do
  if ! grep -qF -- "$f" <<<"$unit"; then fail unit-flags "missing in beamos.service: $f"; missing=1; fi
done
for bad in --privileged --network=host --net=host --pid=host --userns=host seccomp=unconfined label=disable; do
  if grep -qF -- "$bad" <<<"$unit"; then fail unit-flags "forbidden in beamos.service: $bad"; missing=1; fi
done
for cap in $(grep -o -- '--cap-add=[^[:space:]]*' <<<"$unit" | sed 's/^--cap-add=//' || true); do
  case $cap in NET_ADMIN|SETUID|SETGID|SETPCAP|SYS_CHROOT|CHOWN|KILL) ;; *) fail unit-flags "forbidden capability in beamos.service: $cap"; missing=1 ;; esac
done
if [ "$missing" = 0 ]; then pass unit-flags; fi

# ---- 1 setup (failures abort)
if [ -z "$VERIFY_NETWORK" ]; then
  pm network create "$NET" >/dev/null
  NET_MADE=1
fi
track "$RUN_ID-bystander"
pm run -d --name "$RUN_ID-bystander" --network "$NET" "$PEER_IMAGE" \
  sh -c 'while true; do printf "HTTP/1.0 200 OK\r\n\r\nbystander-ok\n" | nc -l -p 8080 >/dev/null; done' >/dev/null
for c in client-a client-b; do
  track "$RUN_ID-$c"
  pm run -d --name "$RUN_ID-$c" --network "$NET" "$PEER_IMAGE" sleep 600 >/dev/null
done
BIP=$(ip_of "$RUN_ID-bystander"); need_ip bystander "$BIP"
AIP=$(ip_of "$RUN_ID-client-a"); need_ip client-a "$AIP"
BIPB=$(ip_of "$RUN_ID-client-b"); need_ip client-b "$BIPB"
sleep 2

# ---- 2 control-positive
out=$(pm run --rm --network "$NET" "$PEER_IMAGE" wget -qO- -T 5 "http://$BIP:8080/" 2>&1) || true
case "$out" in *bystander-ok*) pass control-positive ;; *) fail control-positive "bystander unreachable: $out" ;; esac

# ---- 2b ruleset-static (rules installed by the real entrypoint, read without starting the service)
rc=0
rs=$(pm run --rm --network "$NET" "${SEC[@]}" -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 --entrypoint sh "$IMAGE" \
  -c 'sh /usr/local/bin/beamos-entrypoint true >/dev/null 2>&1; true; nft list ruleset; echo GW=$(ip -4 route show default | awk "{print \$3}")' 2>&1) || rc=$?
printf '%s\n' "$rs" | sed 's/^/    /'
rules=$(printf '%s\n' "$rs" | grep -v '^GW=' || true)
gw=$(printf '%s\n' "$rs" | sed -n 's/^GW=//p' | head -n 1)
chains=$(printf '%s\n' "$rules" | awk '/chain (input|output) /{c=$2} /policy drop/{p[c]=1} END{print (p["input"] && p["output"]) ? "yes" : "no"}')
miss=""
for want in '169.254.0.0/16' '10.0.0.0/8' '192.168.0.0/16' 'tcp dport 443 accept'; do
  grep -qF -- "$want" <<<"$rules" || miss="$miss [$want]"
done
case $gw in
  10.*) net=10.0.0.0/8 ;;
  192.168.*) net=192.168.0.0/16 ;;
  172.1[6-9].*|172.2[0-9].*|172.3[01].*) net=172.16.0.0/12 ;;
  100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*) net=100.64.0.0/10 ;;
  *) net= ;;
esac
gw_ok=0
if [ -n "$gw" ] && { grep -qF -- "$gw" <<<"$rules" || { [ -n "$net" ] && grep -qF -- "$net" <<<"$rules"; }; }; then gw_ok=1; fi
if [ "$rc" -eq 0 ] && [ "$chains" = yes ] && [ -z "$miss" ] && [ "$gw_ok" = 1 ]; then
  pass ruleset-static
else
  fail ruleset-static "exit $rc, input+output policy drop: $chains, missing:$miss, gateway '$gw' covered: $gw_ok"
fi

# ---- 2c ruleset-private (BEAMOS_ALLOWED_CLIENTS unset: private ranges admitted, own and gateway addresses dropped first)
rc=0
rs=$(pm run --rm --network "$NET" "${SEC[@]}" --entrypoint sh "$IMAGE" \
  -c 'sh /usr/local/bin/beamos-entrypoint true >/dev/null 2>&1; true; nft list set inet beamos clients4; nft list chain inet beamos input; echo GW=$(ip -4 route show default | awk "{print \$3}"); echo SELF=$(ip -4 -o addr show scope global | awk "{print \$4}" | sed "s|/.*||")' 2>&1) || rc=$?
printf '%s\n' "$rs" | sed 's/^/    /'
gw=$(printf '%s\n' "$rs" | sed -n 's/^GW=//p' | head -n 1)
self=$(printf '%s\n' "$rs" | sed -n 's/^SELF=//p' | head -n 1)
set_text=$(printf '%s\n' "$rs" | awk '/set clients4/{f=1} f{print} f&&/^[[:space:]]*}/{exit}')
miss=""
for want in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16; do grep -qF -- "$want" <<<"$set_text" || miss="$miss [$want]"; done
drop_line=$(printf '%s\n' "$rs" | grep -E 'ip saddr .* drop' | head -n 1 || true)
local_ok=1
for a in $gw $self; do grep -qF -- "$a" <<<"$drop_line" || local_ok=0; done
if [ "$rc" -eq 0 ] && [ -z "$miss" ] && [ -n "$gw" ] && [ -n "$self" ] && [ "$local_ok" = 1 ]; then
  pass ruleset-private
else
  fail ruleset-private "exit $rc, clients4 missing:$miss, gateway '$gw' and self '$self' in drop rule: $local_ok"
fi

# ---- 3 egress-probe
track "$RUN_ID-egress"
rc=0
out=$(pm run --rm --name "$RUN_ID-egress" --network "$NET" "${SEC[@]}" \
  -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 -e PROBE_MODE=egress -e PROBE_SIMULATED_ONLY=1 \
  -e "PROBE_DENY_TCP=$BIP:8080" -e "PROBE_DENY_URLS=http://$BIP:8080/,http://bystander.test:8080/" \
  --add-host "bystander.test:$BIP" ${EXTRA[@]+"${EXTRA[@]}"} ${EXPECT_ARGS[@]+"${EXPECT_ARGS[@]}"} \
  "$IMAGE" node -e "$PROBE_SRC" 2>&1) || rc=$?
printf '%s\n' "$out" | sed 's/^/    /'
if [ "$rc" -eq 0 ]; then pass egress-probe; else fail egress-probe "exit $rc"; fi

# ---- 3b egress-public (positive controls on the production network; public checks always on)
if [ -n "$PUBLIC_NETWORK" ]; then
  track "$RUN_ID-egress-pub"
  rc=0
  out=$(pm run --rm --name "$RUN_ID-egress-pub" --network "$PUBLIC_NETWORK" "${SEC[@]}" \
    -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 -e PROBE_MODE=egress -e PROBE_SIMULATED_ONLY=1 ${EXPECT_ARGS[@]+"${EXPECT_ARGS[@]}"} \
    "$IMAGE" node -e "$PROBE_SRC" 2>&1) || rc=$?
  printf '%s\n' "$out" | sed 's/^/    /'
  if [ "$rc" -eq 0 ]; then pass egress-public; else fail egress-public "exit $rc"; fi
fi

# ---- 4 ingress on the bridge
track "$RUN_ID-ingress"
SIP=""
if pm run -d --name "$RUN_ID-ingress" --network "$NET" "${SEC[@]}" \
  -e "BEAMOS_ALLOWED_CLIENTS=$AIP" -e PROBE_MODE=serve "$IMAGE" node -e "$PROBE_SRC" >/dev/null; then
  sleep 3
  SIP=$(ip_of "$RUN_ID-ingress")
fi
if [ -z "$SIP" ]; then
  fail ingress-allowed-source "ingress container not running or has no IP"
  fail ingress-denied-bystander "ingress container not running or has no IP"
else
  want="\"peer\":\"$AIP\""
  out=$(pm exec "$RUN_ID-client-a" wget -qO- -T 5 "http://$SIP:18763/" 2>&1) || true
  echo "  client-a: $out"
  case "$out" in *"$want"*) pass ingress-allowed-source ;; *) fail ingress-allowed-source "got: $out" ;; esac

  rc=0
  out=$(pm exec "$RUN_ID-client-b" wget -qO- -T 5 "http://$SIP:18763/" 2>&1) || rc=$?
  echo "  client-b (rc=$rc): $out"
  if [ "$rc" -ne 0 ] || [ -z "$out" ]; then pass ingress-denied-bystander
  else fail ingress-denied-bystander "bystander got through: $out"; fi
fi

# ---- 4b ingress with BEAMOS_ALLOWED_CLIENTS unset: any private source on the bridge, never a non-private one
track "$RUN_ID-ingress-priv"
PSIP=""
if pm run -d --name "$RUN_ID-ingress-priv" --network "$NET" "${SEC[@]}" \
  -e PROBE_MODE=serve "$IMAGE" node -e "$PROBE_SRC" >/dev/null; then
  sleep 3
  PSIP=$(ip_of "$RUN_ID-ingress-priv")
fi
case $BIPB in
  10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*) bridge_private=1 ;;
  *) bridge_private=0 ;;
esac
if [ -z "$PSIP" ]; then
  fail ingress-private-allowed "private-mode container not running or has no IP"
elif [ "$bridge_private" != 1 ]; then
  fail ingress-private-allowed "bridge $NET is not in a private range ($BIPB); use a private VERIFY_NETWORK"
else
  out=$(pm exec "$RUN_ID-client-b" wget -qO- -T 5 "http://$PSIP:18763/" 2>&1) || true
  echo "  client-b (private mode): $out"
  case "$out" in *"\"peer\":\"$BIPB\""*) pass ingress-private-allowed ;; *) fail ingress-private-allowed "got: $out" ;; esac
fi

# A second bridge in 100.64.0.0/10 (shared address space, not a private range): its client must be dropped.
PUBNET="$RUN_ID-cgnat"
if pm network create --subnet "100.64.$((RANDOM % 200 + 20)).0/24" "$PUBNET" >/dev/null 2>&1; then
  NET2_MADE=1
  track "$RUN_ID-ingress-cg"; track "$RUN_ID-client-cg"
  pm run -d --name "$RUN_ID-client-cg" --network "$PUBNET" "$PEER_IMAGE" sleep 600 >/dev/null
  CGIP=""
  if pm run -d --name "$RUN_ID-ingress-cg" --network "$PUBNET" "${SEC[@]}" \
    -e PROBE_MODE=serve "$IMAGE" node -e "$PROBE_SRC" >/dev/null; then
    sleep 3
    CGIP=$(pm inspect -f "{{(index .NetworkSettings.Networks \"$PUBNET\").IPAddress}}" "$RUN_ID-ingress-cg" 2>/dev/null || true)
  fi
  running=$(pm inspect -f '{{.State.Running}}' "$RUN_ID-ingress-cg" 2>/dev/null || true)
  if [ -z "$CGIP" ] || [ "$running" != true ]; then
    fail ingress-private-denied-public "subject on $PUBNET not running or has no IP"
  else
    rc=0
    out=$(pm exec "$RUN_ID-client-cg" wget -qO- -T 5 "http://$CGIP:18763/" 2>&1) || rc=$?
    echo "  client-cg (rc=$rc): $out"
    if [ "$rc" -ne 0 ] || [ -z "$out" ]; then pass ingress-private-denied-public
    else fail ingress-private-denied-public "non-private client got through: $out"; fi
  fi
else
  fail ingress-private-denied-public "could not create a 100.64.x.0/24 network"
fi

# ---- 5 limits
line=$(pm inspect -f '{{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.Privileged}} {{.HostConfig.NanoCpus}} {{.HostConfig.CpuQuota}} {{.HostConfig.NetworkMode}}' "$RUN_ID-ingress" 2>&1) || line=""
echo "  memory pids readonly privileged nanocpus cpuquota netmode: $line"
read -r MEM PIDS RO PRIV NANO QUOTA NMODE <<EOF || true
$line
EOF
cpu_ok=0
if [ "$VERIFY_NO_CPU_LIMIT" = 1 ]; then
  echo "NOTE cpu limit disabled by VERIFY_NO_CPU_LIMIT (host lacks cgroup cpu delegation)"
  { [ "${NANO:-}" = 0 ] && [ "${QUOTA:-}" = 0 ]; } && cpu_ok=1
else
  { [ "${NANO:-}" = 2000000000 ] || [ "${QUOTA:-}" = 200000 ]; } && cpu_ok=1
fi
if [ "${MEM:-}" = 2147483648 ] && [ "${PIDS:-}" = 512 ] && [ "${RO:-}" = true ] && [ "${PRIV:-}" = false ] \
  && [ "$cpu_ok" = 1 ] && [ "${NMODE:-host}" != host ]; then
  pass limits
else
  fail limits "unexpected HostConfig: $line"
fi
echo "  capadd capdrop secopt: $(pm inspect -f '{{.HostConfig.CapAdd}} {{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}' "$RUN_ID-ingress" 2>&1 || true)"

# ---- 6 published path
# Source preservation for real remote clients was proven over a VPN; host-local clients appear as the container gateway, which the entrypoint refuses.
if [ -n "$PUBLISHED_NETWORK" ]; then
  track "$RUN_ID-pub"
  if pm run -d --name "$RUN_ID-pub" --network "$PUBLISHED_NETWORK" -p "127.0.0.1:$VERIFY_PORT:18763" "${SEC[@]}" \
    -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 -e PROBE_MODE=serve "$IMAGE" node -e "$PROBE_SRC" >/dev/null; then
    sleep 3
    # A subject that exited at startup would also make wget fail, so require it to be running.
    running=$(pm inspect -f '{{.State.Running}}' "$RUN_ID-pub" 2>/dev/null || true)
    rc=0
    out=$(pm run --rm --network "$CLIENT_LOOPBACK_NETWORK" "$PEER_IMAGE" wget -qO- -T 5 "http://$CLIENT_LOOPBACK_ADDR:$VERIFY_PORT/" 2>&1) || rc=$?
    if [ "$running" != true ]; then fail published-denied-unlisted "published subject is not running"
    elif [ "$rc" -ne 0 ]; then pass published-denied-unlisted
    else fail published-denied-unlisted "unlisted client got: $out"; fi
  else
    fail published-denied-unlisted "published subject failed to start"
  fi
  # Same path with BEAMOS_ALLOWED_CLIENTS unset: host-local clients arrive as the gateway (a private address) and must still be refused.
  track "$RUN_ID-pub-priv"
  if pm run -d --name "$RUN_ID-pub-priv" --network "$PUBLISHED_NETWORK" -p "127.0.0.1:$((VERIFY_PORT + 1)):18763" "${SEC[@]}" \
    -e PROBE_MODE=serve "$IMAGE" node -e "$PROBE_SRC" >/dev/null; then
    sleep 3
    running=$(pm inspect -f '{{.State.Running}}' "$RUN_ID-pub-priv" 2>/dev/null || true)
    rc=0
    out=$(pm run --rm --network "$CLIENT_LOOPBACK_NETWORK" "$PEER_IMAGE" wget -qO- -T 5 "http://$CLIENT_LOOPBACK_ADDR:$((VERIFY_PORT + 1))/" 2>&1) || rc=$?
    if [ "$running" != true ]; then fail published-private-denied-local "published subject is not running"
    elif [ "$rc" -ne 0 ]; then pass published-private-denied-local
    else fail published-private-denied-local "host-local client got: $out"; fi
  else
    fail published-private-denied-local "published subject failed to start"
  fi
else
  echo "SKIP published path (PUBLISHED_NETWORK unset)"
fi

# ---- 7 fail-closed (must exit nonzero and never print RAN)
failclosed() {
  local label="$1" want="$2"; shift 2
  local rc=0 out
  out=$(pm run --rm --network "$NET" "$@" "$IMAGE" node -e "console.log('RAN')" 2>&1) || rc=$?
  if [ "$rc" -eq "$want" ] && ! grep -qx RAN <<<"$out" && grep -q 'beamos-entrypoint:' <<<"$out"; then
    pass "$label"
  else
    fail "$label" "exit $rc (want $want), output: $out"
  fi
}
failclosed failclosed-bad-client 64 "${SEC[@]}" -e BEAMOS_ALLOWED_CLIENTS=999.1.1.1
failclosed failclosed-no-netadmin 70 "${SEC_NOCAP[@]}" -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1
failclosed failclosed-loopback-client 64 "${SEC[@]}" -e BEAMOS_ALLOWED_CLIENTS=127.0.0.1
GW_NET=$(pm run --rm --network "$NET" "$PEER_IMAGE" ip -4 route show default 2>/dev/null | awk '{print $3; exit}') || true
if [ -n "$GW_NET" ]; then
  failclosed failclosed-gateway-client 64 "${SEC[@]}" -e "BEAMOS_ALLOWED_CLIENTS=$GW_NET"
else
  fail failclosed-gateway-client "could not read the gateway of $NET"
fi

# ---- 8 secret
# Production mounts the secret as /run/secrets/beamos-token; the entrypoint loads it.
SECRET_NAMES=$(pm secret ls --format '{{.Name}}')
if printf '%s\n' "$SECRET_NAMES" | grep -qx beamos-token; then
  fail secret-env-delivered "beamos-token secret already exists in this store"
else
  TOKEN=$(openssl rand -hex 32)
  printf %s "$TOKEN" | pm secret create beamos-token - >/dev/null
  SECRET_MADE=1
  has_token() { case "$1" in *"$TOKEN"*) return 0 ;; *) return 1 ;; esac; }

  track "$RUN_ID-secret"
  rc=0
  out=$(pm run --name "$RUN_ID-secret" "${SEC[@]}" --secret beamos-token,type=mount,uid=0,gid=0,mode=0400 \
    -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 "$IMAGE" \
    node -e "console.log(process.env.BEAMOS_TOKEN && process.env.BEAMOS_TOKEN.length===64 ? 'token-present' : 'token-missing')" 2>&1) || rc=$?
  case "$out" in *token-present*) pass secret-env-delivered ;; *) fail secret-env-delivered "exit $rc, output: $out" ;; esac

  if insp=$(pm inspect "$RUN_ID-secret" 2>&1) && [ -n "$insp" ] && ! has_token "$insp"; then
    pass secret-not-in-inspect
  else
    fail secret-not-in-inspect "token found in inspect output, or inspect failed"
  fi
  if logs=$(pm logs "$RUN_ID-secret" 2>&1) && [ -n "$logs" ] && ! has_token "$logs"; then
    pass secret-not-in-logs
  else
    fail secret-not-in-logs "token found in logs, or logs failed"
  fi
  # The entrypoint is root, so the file is root-only: the uid 10001 service must not be able to read it.
  root_out=$(pm run --rm --network "$NET" "${SEC[@]}" --secret beamos-token,type=mount,uid=0,gid=0,mode=0400 \
    -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 "$IMAGE" \
    sh -c 'stat -c "%a %u %g" /run/secrets/beamos-token; cat /run/secrets/beamos-token >/dev/null 2>&1 && echo READABLE || echo DENIED' 2>&1) || true
  case "$root_out" in
    *"400 0 0"*DENIED*) pass secret-root-only ;;
    *) fail secret-root-only "output: $root_out" ;;
  esac
fi

# ---- 9 socket-dir (private control socket volume, mounted rw by the relay)
if pm volume exists "$RUN_ID-vol"; then echo "SETUP FAILED: $RUN_ID-vol already exists" >&2; exit 1; fi
pm volume create "$RUN_ID-vol" >/dev/null
VOL_MADE=1
sockrun() { # $1 = volume name; prints dir state, uid and effective caps as seen by the service user
  pm run --rm --network "$NET" "${SEC[@]}" -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 \
    -e BEAMOS_API_SOCKET=/run/beamos/api.sock -v "$1:/run/beamos:rw,nosuid,nodev,noexec" \
    "$IMAGE" sh -c 'stat -c "%a %u %g" /run/beamos; id -u; grep ^CapEff /proc/self/status; ls -1 /run/beamos' 2>&1
}
socket_prepared() { # $1 = label, $2 = yes if a marker from an earlier start must survive; passes iff dir is 700 owned by 10001 and the user has no capabilities
  local rc=0 out marker=yes
  out=$(sockrun "$RUN_ID-vol") || rc=$?
  if [ "$2" != yes ] || grep -qx 'api.sock' <<<"$out"; then :; else marker=no; fi
  if [ "$rc" -eq 0 ] && grep -qx '700 10001 10001' <<<"$out" && grep -qx '10001' <<<"$out" \
    && grep -Eq '^CapEff:[[:space:]]+0+$' <<<"$out" && [ "$marker" = yes ]; then
    pass "$1"
  else
    fail "$1" "exit $rc, output: $out"
  fi
}
socket_prepared socket-dir no
# Occupy the path so the volume is non-empty on the next mount (an empty volume is re-populated from the image, resetting its owner).
# Podman 3.4 keeps the 0700 uid-10001 owner (root lacks DAC_OVERRIDE); Podman 5+ re-copies an empty volume as root-owned.
if ! pm run --rm -v "$RUN_ID-vol:/run/beamos" --user 10001:10001 --cap-drop=all --entrypoint sh "$IMAGE" -c 'touch /run/beamos/api.sock' >/dev/null 2>&1 \
  && ! pm run --rm -v "$RUN_ID-vol:/run/beamos" --cap-drop=all --entrypoint sh "$IMAGE" -c 'touch /run/beamos/api.sock' >/dev/null 2>&1; then
  fail socket-dir-restart "could not place marker"
fi
socket_prepared socket-dir-restart yes
failclosed socket-wrong-path 64 "${SEC[@]}" -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 -e BEAMOS_API_SOCKET=/tmp/x.sock
failclosed socket-not-mounted 67 "${SEC[@]}" -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 -e BEAMOS_API_SOCKET=/run/beamos/api.sock
# A directory already owned by another uid must make the relay refuse to start.
VOL2_MADE=1
pm volume create "$RUN_ID-vol2" >/dev/null
if pm run --rm -v "$RUN_ID-vol2:/run/beamos" --cap-drop=all --cap-add=CHOWN --entrypoint sh "$IMAGE" -c 'touch /run/beamos/api.sock && chown 10002:10002 /run/beamos' >/dev/null 2>&1; then
  rc=0
  out=$(pm run --rm --network "$NET" "${SEC[@]}" -e BEAMOS_ALLOWED_CLIENTS=192.0.2.1 \
    -e BEAMOS_API_SOCKET=/run/beamos/api.sock -v "$RUN_ID-vol2:/run/beamos:rw,nosuid,nodev,noexec" \
    "$IMAGE" node -e "console.log('RAN')" 2>&1) || rc=$?
  if [ "$rc" -eq 67 ] && ! grep -qx RAN <<<"$out" && grep -q 'beamos-entrypoint:' <<<"$out"; then
    pass socket-dir-foreign
  else
    fail socket-dir-foreign "exit $rc (want 67), output: $out"
  fi
else
  fail socket-dir-foreign "could not chown the second volume to 10002"
fi

# Web started first (Wants= lets it run without the relay): a fresh volume mounted read-only by uid 10001 is 0755 10001.
VOL3_MADE=1
pm volume create "$RUN_ID-vol3" >/dev/null
first=$(pm run --rm --user 10001:10001 --cap-drop=all -v "$RUN_ID-vol3:/run/beamos:ro,nosuid,nodev,noexec" --entrypoint stat "$IMAGE" -c '%a %u %g' /run/beamos 2>&1) || true
rc=0; out=$(sockrun "$RUN_ID-vol3") || rc=$?
if [ "$rc" -eq 0 ] && grep -qx '700 10001 10001' <<<"$out" && grep -Eq '^CapEff:[[:space:]]+0+$' <<<"$out"; then
  pass socket-dir-web-first; echo "  socket-dir-web-first -> after web-first mount: $first; relay: $(head -1 <<<"$out")"
else
  fail socket-dir-web-first "after web-first mount: $first; relay exit $rc, output: $out"
fi

echo "SUMMARY: $FAILS failed"
if [ "$FAILS" -gt 0 ]; then exit 1; fi
