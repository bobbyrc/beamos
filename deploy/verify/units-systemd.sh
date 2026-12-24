#!/bin/bash
# Runs the real deploy/*.service units under systemd --user in a DISPOSABLE Podman 5+ user session
# (for example the podman machine VM's core user), with synthetic secrets only. Copy this script and
# both unit files to the target, then: UNIT_SRC=<dir with the two units> RELAY_IMAGE=... WEB_IMAGE=... bash units-systemd.sh
# It aborts before changing anything if any unit, drop-in, config dir, container, volume or secret it uses already exists
# (or if inventory fails), and on exit removes only what this run created.
# Network is pasta and the relay publishes on 127.0.0.1; slirp4netns settings are covered by the other scripts.
set -u
: "${UNIT_SRC:?}" "${RELAY_IMAGE:?}" "${WEB_IMAGE:?}"
U=~/.config/systemd/user; C=~/.config/beamos; T=
UNITS="beamos.service beamos-web.service"
SECRETS="beamos-token beamos-web-password-hash beamos-tvs beamos-tvs-v2 beamos-api-keys beamos-api-keys-v2 beamos-api-keys-v3"
fail=0; ok(){ echo "PASS $1"; }; bad(){ echo "FAIL $1: $2"; fail=$((fail+1)); }
abort(){ echo "ABORT: $*" >&2; exit 2; }
# Preflight, before any trap: refuse to touch anything that already exists, and fail closed if inventory fails.
for p in $U/beamos.service $U/beamos-web.service $U/beamos.service.d $U/beamos-web.service.d $C; do
  { [ -e "$p" ] || [ -L "$p" ]; } && abort "$p already exists"
done
systemctl --user show-environment >/dev/null 2>&1 || abort "no reachable systemd user manager"
for u in $UNITS; do
  systemctl --user cat "$u" >/dev/null 2>&1 && abort "unit $u is already known to systemd"
done
names=$(podman ps -a --format '{{.Names}}') || abort "podman ps failed"
vols=$(podman volume ls -q) || abort "podman volume ls failed"
secs=$(podman secret ls --format '{{.Name}}') || abort "podman secret ls failed"
for n in beamos beamos-web; do grep -qxF "$n" <<<"$names" && abort "container $n exists"; done
grep -qxF beamos-control <<<"$vols" && abort "volume beamos-control exists"
grep -qxF beamos-web-state <<<"$vols" && abort "volume beamos-web-state exists"
grep -qxF beamos-plugins <<<"$vols" && abort "volume beamos-plugins exists"
for n in $SECRETS; do grep -qxF "$n" <<<"$secs" && abort "secret $n exists"; done
# Everything below is created by this run; cleanup removes only what was recorded here.
OWN_PATHS=(); OWN_SECRETS=(); OWN_RUNTIME=0; UNITS_WRITTEN=0
cleanup(){
  if [ "$OWN_RUNTIME" = 1 ]; then
    systemctl --user stop beamos-web.service beamos.service 2>/dev/null
  fi
  for p in "${OWN_PATHS[@]}"; do rm -rf -- "$p"; done
  [ "$UNITS_WRITTEN" = 1 ] && systemctl --user daemon-reload
  if [ "$OWN_RUNTIME" = 1 ]; then
    systemctl --user reset-failed $UNITS 2>/dev/null
    podman rm -f beamos beamos-web >/dev/null 2>&1
    podman volume rm beamos-control beamos-web-state >/dev/null 2>&1
    podman volume rm beamos-plugins >/dev/null 2>&1
  fi
  for s in "${OWN_SECRETS[@]}"; do podman secret rm "$s" >/dev/null 2>&1; done
}
absent(){ podman exec "$1" test -e "$2"; [ $? = 1 ]; }  # 1 = file absent; any other status (container down) is not proof
mksecret(){ podman secret create "$1" "$2" >/dev/null && OWN_SECRETS+=("$1"); }
trap cleanup EXIT
T=$(mktemp -d /tmp/bwvm.XXXXXX) || abort "mktemp failed"; OWN_PATHS+=("$T")
[ -d $U ] || { mkdir -p $U && OWN_PATHS+=("$U"); } || abort "cannot create $U"
mkdir -m 700 $C || abort "cannot create $C"; OWN_PATHS+=("$C")
OWN_PATHS+=("$U/beamos.service" "$U/beamos-web.service" "$U/beamos-web.service.d")
UNITS_WRITTEN=1
for f in beamos beamos-web; do [ -s "$UNIT_SRC/$f.service" ] || abort "missing $UNIT_SRC/$f.service"; done
sed "s#localhost/beamos:latest#$RELAY_IMAGE#" "$UNIT_SRC/beamos.service" > $U/beamos.service || abort "cannot write unit"
sed "s#localhost/beamos-web:latest#$WEB_IMAGE#" "$UNIT_SRC/beamos-web.service" > $U/beamos-web.service || abort "cannot write unit"
cat > $C/beamos.env <<E2
BEAMOS_LAN_IP=127.0.0.1
BEAMOS_ALLOWED_CLIENTS=192.0.2.20
BEAMOS_PODMAN_NETWORK=pasta
BEAMOS_EGRESS_DENY=
BEAMOS_TOKEN_SECRET=beamos-token
E2
cat > $C/beamos-web.env <<E2
BEAMOS_WEB_ORIGIN=https://beamos.example.com
BEAMOS_WEB_PODMAN_NETWORK=pasta
BEAMOS_TOKEN_SECRET=beamos-token
BEAMOS_WEB_PASSWORD_HASH_SECRET=beamos-web-password-hash
BEAMOS_TVS_SECRET=beamos-tvs
E2
umask 077
head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > $T/token
podman run --rm --log-driver=none --network none "$WEB_IMAGE" python -c "from beamos_web.auth import hash_password; print(hash_password('synthetic-password'), end='')" > $T/hash && [ -s $T/hash ] || abort "password hash generation failed"
CRED=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
printf '[{"id":"test-tv","name":"Test TV","host":"192.0.2.50","identifier":"synthetic-id","credentials":"%s"}]' "$CRED" > $T/tvs1
printf '[{"id":"test-tv2","name":"Test TV 2","host":"192.0.2.51","identifier":"synthetic-id2","credentials":"%s"}]' "$CRED" > $T/tvs2
head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > $T/k1; head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > $T/k2
printf '{"synthetic-project":"%s"}' "$(printf %s "$(cat $T/k1)" | sha256sum | cut -d' ' -f1)" > $T/keys1
printf '{"synthetic-project":"%s"}' "$(printf %s "$(cat $T/k2)" | sha256sum | cut -d' ' -f1)" > $T/keys2
printf '{}' > $T/keys3
api(){ curl -s -o /dev/null -w '%{http_code}' ${1:+-H "Authorization: Bearer $1"} http://127.0.0.1:18764/api/v1/tvs; }
mksecret beamos-token $T/token || abort "cannot create secret beamos-token"
mksecret beamos-web-password-hash $T/hash || abort "cannot create secret beamos-web-password-hash"
mksecret beamos-tvs $T/tvs1 || abort "cannot create secret beamos-tvs"
OWN_RUNTIME=1
systemctl --user daemon-reload
systemd-analyze --user verify $U/beamos.service $U/beamos-web.service 2>&1 | grep -v 'network-online' | sed 's/^/  analyze: /'
healthy(){ for i in $(seq 1 60); do curl -fsS -o /dev/null http://127.0.0.1:18764/healthz 2>/dev/null && return 0; sleep 1; done; return 1; }
# 1 default start: ordering + expansions
systemctl --user start beamos-web.service
sleep 5
systemctl --user is-active -q beamos.service && ok relay-pulled-in-and-active || bad relay-pulled-in-and-active "$(systemctl --user is-active beamos.service)"
systemctl --user is-active -q beamos-web.service && healthy && ok web-default-start || bad web-default-start "$(systemctl --user is-active beamos-web.service)"
argv=$(podman inspect beamos-web --format '{{json .Config.CreateCommand}}')
case "$argv" in *'""'*) bad extra-args-empty "empty argument in argv";; *) ok extra-args-empty-zero-words;; esac
case "$argv" in *'$f'*|*'$(cat'*) ok dollar-escape-literal;; *) bad dollar-escape-literal "no literal \$f in argv";; esac
case "$argv" in *api-keys*) bad no-api-keys-default "api-keys present";; *) ok no-api-keys-default;; esac
absent beamos-web /run/secrets/beamos-api-keys && ok no-api-keys-mount || bad no-api-keys-mount "present or container down"
got=$(podman exec beamos-web stat -c '%a %u' /run/secrets/beamos-token /run/secrets/beamos-web-password-hash /run/secrets/beamos-tvs | tr '\n' ' ')
[ "$got" = "400 10001 400 10001 400 10001 " ] && ok web-secret-perms || bad web-secret-perms "$got"
got=$(podman exec beamos-web stat -c '%a %u' /var/lib/beamos-web /var/lib/beamos-web/password-hash /var/lib/beamos-web/tvs.json | tr '\n' ' ')
[ "$got" = "700 10001 600 10001 600 10001 " ] && ok web-state-perms || bad web-state-perms "$got"
podman exec beamos-web touch /app/x >/dev/null 2>&1 && bad web-rootfs-ro "write to /app succeeded" || ok web-rootfs-ro
[ "$(podman exec beamos stat -c '%a %u' /run/secrets/beamos-token)" = "400 0" ] && ok relay-secret-root-only || bad relay-secret-root-only x
[ "$(api "$(cat $T/k1)")" = 401 ] && ok api-default-off-401 || bad api-default-off-401 "$(api "$(cat $T/k1)")"
O=https://beamos.example.com
c=$(curl -s -o /dev/null -w '%{http_code}' -H "Origin: $O" -H 'Content-Type: application/json' -d '{"password":"wrong"}' http://127.0.0.1:18764/api/login); [ "$c" = 401 ] && ok web-login-wrong-401 || bad web-login-wrong-401 "$c"
[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18764/api/status)" = 401 ] && ok web-status-no-session-401 || bad web-status-no-session-401 x
ck=$(curl -s -D - -o /dev/null -H "Origin: $O" -H 'Content-Type: application/json' -d '{"password":"synthetic-password"}' http://127.0.0.1:18764/api/login | tr -d '\r' | sed -n 's/^[Ss]et-[Cc]ookie: \([^;]*\).*/\1/p' | head -1)
st=$(curl -s -H "Cookie: $ck" http://127.0.0.1:18764/api/status)
case "$st" in *'"state": "idle"'*|*'"state":"idle"'*) ok web-login-status-relay-idle;; *) bad web-login-status-relay-idle "$(echo "$st" | head -c 200)";; esac
start1=$(podman inspect beamos-web --format '{{.State.StartedAt}}')
# socket via web container (python stdlib) with token from mounted secret
code=$(podman exec beamos-web python -c "
import http.client,socket
class C(http.client.HTTPConnection):
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX); self.sock.connect('/run/beamos/api.sock')
c=C('x'); c.request('GET','/streams/current',headers={'Authorization':'Bearer '+open('/run/secrets/beamos-token').read().strip()}); r=c.getresponse(); print(r.status, r.read().decode())")
case "$code" in '200 '*idle*) ok web-socket-auth;; *) bad web-socket-auth "$code";; esac
# plugins-perms: the image's plugin directory (700, uid and gid 10001) as the web container sees it.
got=$(podman exec beamos-web stat -c '%a %u %g' /var/lib/beamos-plugins 2>&1); [ "$got" = "700 10001 10001" ] && ok plugins-perms || bad plugins-perms "$got"
# relay-plugins-ro: the relay mounts the store read-only, so a write fails with EROFS rather than a permission error.
ro=$(podman exec --user 10001:10001 beamos touch /var/lib/beamos-plugins/x 2>&1); ro_rc=$?
case "$ro" in *"Read-only file system"*) [ "$ro_rc" != 0 ] && ok relay-plugins-ro || bad relay-plugins-ro "$ro" ;; *) bad relay-plugins-ro "exit $ro_rc: $ro" ;; esac
# plugins-reload: the web container installs a synthetic hello plugin, the relay reloads and serves it, then it is removed and reloaded.
HELLO_JS="module.exports = { apiVersion: 1, create: () => ({ routes: [{ method: 'GET', path: '/hello', handler: () => ({ json: { hello: 1 } }) }] }) };"
PLUG_PY='import http.client,os,shutil,socket,sys
class C(http.client.HTTPConnection):
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX); self.sock.connect("/run/beamos/api.sock")
def call(m,p):
    c=C("x"); c.request(m,p,headers={"Authorization":"Bearer "+open("/run/secrets/beamos-token").read().strip()}); r=c.getresponse(); return r.status, r.read().decode()
d="/var/lib/beamos-plugins/installed/hello"
os.makedirs(d,exist_ok=True)
open(d+"/relay.cjs","w").write(sys.argv[1])
rs,rb=call("POST","/plugins/reload"); g1=call("GET","/hello")[0]
shutil.rmtree(d)
rs2,rb2=call("POST","/plugins/reload"); g2=call("GET","/hello")[0]
print(rs, "\"name\":\"hello\"" in rb, g1, rs2, "\"hello\"" in rb2, g2)'
plug=$(podman exec beamos-web python -c "$PLUG_PY" "$HELLO_JS" 2>&1)
case "$plug" in "200 True 200 200 False 404") ok plugins-reload ;; *) bad plugins-reload "$plug" ;; esac
# 2 API key drop-in
mksecret beamos-api-keys $T/keys1
mkdir -p $U/beamos-web.service.d
printf '[Service]\nEnvironment="BEAMOS_WEB_EXTRA_ARGS=--secret=beamos-api-keys,type=mount,target=beamos-api-keys,uid=10001,gid=10001,mode=0400"\n' > $U/beamos-web.service.d/api-keys.conf
systemctl --user daemon-reload; systemctl --user reset-failed beamos-web.service 2>/dev/null; systemctl --user restart beamos-web.service
healthy && [ "$(podman exec beamos-web stat -c '%a %u %g' /run/secrets/beamos-api-keys)" = "400 10001 10001" ] && ok api-keys-dropin-mount || bad api-keys-dropin-mount "$(systemctl --user is-active beamos-web.service)"
podman exec beamos-web sh -c 'cat /run/secrets/beamos-api-keys' | cmp -s - $T/keys1 && ok api-keys-content || bad api-keys-content differs
absent beamos /run/secrets/beamos-api-keys && ok api-keys-not-in-relay || bad api-keys-not-in-relay "present or container down"
[ "$(api "$(cat $T/k1)")" = 200 ] && ok api-enabled-200 || bad api-enabled-200 "$(api "$(cat $T/k1)")"
[ "$(api "$(cat $T/k2)")" = 401 ] && ok api-wrong-key-401 || bad api-wrong-key-401 x
[ "$(api "$(cat $T/token)")" = 401 ] && ok api-relay-token-401 || bad api-relay-token-401 x
[ "$(api)" = 401 ] && ok api-no-header-401 || bad api-no-header-401 x
curl -s -H "Authorization: Bearer $(cat $T/k1)" http://127.0.0.1:18764/api/v1/tvs | grep -q test-tv && ok api-tvs-body || bad api-tvs-body x
# 3 revoke via new dated secret
mksecret beamos-api-keys-v2 $T/keys2
sed -i 's/--secret=beamos-api-keys,/--secret=beamos-api-keys-v2,/' $U/beamos-web.service.d/api-keys.conf
systemctl --user daemon-reload; systemctl --user reset-failed beamos-web.service 2>/dev/null; systemctl --user restart beamos-web.service
healthy && podman exec beamos-web cat /run/secrets/beamos-api-keys | cmp -s - $T/keys2 && [ "$(api "$(cat $T/k1)")" = 401 ] && [ "$(api "$(cat $T/k2)")" = 200 ] && ok api-key-rotated-old-401-new-200 || bad api-key-rotated-old-401-new-200 x
mksecret beamos-api-keys-v3 $T/keys3
sed -i 's/--secret=beamos-api-keys-v2,/--secret=beamos-api-keys-v3,/' $U/beamos-web.service.d/api-keys.conf
systemctl --user daemon-reload; systemctl --user reset-failed beamos-web.service 2>/dev/null; systemctl --user restart beamos-web.service
healthy && [ "$(api "$(cat $T/k2)")" = 401 ] && ok api-key-revoked-401 || bad api-key-revoked-401 x
podman secret rm beamos-api-keys >/dev/null && ok api-keys-old-removable || bad api-keys-old-removable x
# 4 disable drop-in
rm -rf $U/beamos-web.service.d; systemctl --user daemon-reload; systemctl --user reset-failed beamos-web.service 2>/dev/null; systemctl --user restart beamos-web.service
healthy && absent beamos-web /run/secrets/beamos-api-keys && ok api-keys-disable || bad api-keys-disable x
# 5 TV rotation and rollback via env file
mksecret beamos-tvs-v2 $T/tvs2
sed -i 's/^BEAMOS_TVS_SECRET=.*/BEAMOS_TVS_SECRET=beamos-tvs-v2/' $C/beamos-web.env
systemctl --user reset-failed beamos-web.service 2>/dev/null; systemctl --user restart beamos-web.service
healthy && podman exec beamos-web cat /run/secrets/beamos-tvs | cmp -s - $T/tvs2 && ok tvs-rotate || bad tvs-rotate x
# with the v2 secret active, the saved TV list (from the first start) still wins over it
podman exec beamos-web grep -q '"test-tv"' /var/lib/beamos-web/tvs.json && ! podman exec beamos-web grep -q '"test-tv2"' /var/lib/beamos-web/tvs.json && ok state-wins-over-rotated-secret || bad state-wins-over-rotated-secret x
# deleting the state volume re-seeds from the secret that is active now (v2)
systemctl --user stop beamos-web.service && podman volume rm beamos-web-state >/dev/null && systemctl --user start beamos-web.service
healthy && podman exec beamos-web grep -q '"test-tv2"' /var/lib/beamos-web/tvs.json && ! podman exec beamos-web grep -q '"test-tv"' /var/lib/beamos-web/tvs.json && ok state-reset-reseeds || bad state-reset-reseeds x
sed -i 's/^BEAMOS_TVS_SECRET=.*/BEAMOS_TVS_SECRET=beamos-tvs/' $C/beamos-web.env
systemctl --user reset-failed beamos-web.service 2>/dev/null; systemctl --user restart beamos-web.service
healthy && podman exec beamos-web cat /run/secrets/beamos-tvs | cmp -s - $T/tvs1 && ok tvs-rollback || bad tvs-rollback x
# 6 restart on failure
p=$(podman inspect beamos-web --format '{{.State.Pid}}'); podman kill -s KILL beamos-web >/dev/null
sleep 15; healthy && [ "$(podman inspect beamos-web --format '{{.State.Pid}}')" != "$p" ] && ok web-restart-on-failure || bad web-restart-on-failure "$(systemctl --user is-active beamos-web.service)"
p=$(podman inspect beamos --format '{{.State.Pid}}'); podman kill -s KILL beamos >/dev/null
sleep 15; systemctl --user is-active -q beamos.service && [ "$(podman inspect beamos --format '{{.State.Pid}}')" != "$p" ] && ok relay-restart-on-failure || bad relay-restart-on-failure "$(systemctl --user is-active beamos.service)"
# 7 missing secret -> unit fails, no restart loop leaking values
sed -i 's/^BEAMOS_TVS_SECRET=.*/BEAMOS_TVS_SECRET=beamos-tvs-missing/' $C/beamos-web.env
systemctl --user reset-failed beamos-web.service 2>/dev/null; systemctl --user restart beamos-web.service 2>/dev/null; sleep 3
if ! systemctl --user is-active -q beamos-web.service && journalctl --user -u beamos-web.service --since "-2min" --no-pager | grep -q 'beamos-tvs-missing'; then ok web-missing-secret-fails; else bad web-missing-secret-fails "unit active or no missing-secret error in its journal"; fi
# leaks
JR=$(journalctl --user --since "-15min" --no-pager) && [ -n "$JR" ] || bad journal-readable "journalctl failed or empty"
J="$JR$(podman logs beamos 2>&1; podman logs beamos-web 2>&1)"
leak=no; for f in token hash tvs1 tvs2 k1 k2; do grep -qF -- "$(cat $T/$f)" <<<"$J" && leak="yes:$f"; done; grep -qF "$CRED" <<<"$J" && leak=yes:cred
[ $leak = no ] && ok no-secret-in-journal-or-logs || bad no-secret-in-journal-or-logs $leak
echo "SUMMARY: $fail failed"
