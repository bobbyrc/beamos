#!/bin/sh
# Installs an nftables egress policy as root, then drops to uid 10001 and execs the service.
set -eu
set -f

die() { echo "beamos-entrypoint: $2" >&2; exit "$1"; }

# True for a dotted quad with every octet 0-255.
valid_ipv4() {
  printf '%s\n' "$1" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || return 1
  for o in $(printf '%s\n' "$1" | tr . ' '); do
    [ "$o" -le 255 ] || return 1
  done
}

# Split comma/space separated input into one unique item per line.
split_items() { printf '%s\n' "$1" | tr ', ' '\n\n' | sed '/^$/d' | sort -u; }

# Print each IPv4 item of the list (one per line).
keep_ipv4() {
  for x in $1; do
    if valid_ipv4 "$x"; then echo "$x"; fi
  done
}

# Unset or empty: any private IPv4 source may connect (TVs change address); the local drop rule below still applies.
CLIENTS=$(split_items "${BEAMOS_ALLOWED_CLIENTS:-}")
for ip in $CLIENTS; do
  valid_ipv4 "$ip" || die 64 "invalid client address: $ip"
done
if [ -n "$CLIENTS" ]; then
  CLIENTS_CSV=$(printf '%s\n' "$CLIENTS" | paste -sd, - | sed 's/,/, /g')
else
  CLIENTS_CSV="10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16"
fi

EXTRA=$(split_items "${BEAMOS_EGRESS_DENY:-}")
for item in $EXTRA; do
  addr=${item%/*}
  valid_ipv4 "$addr" || die 64 "invalid BEAMOS_EGRESS_DENY item: $item"
  case $item in
    */*)
      prefix=${item#*/}
      case $prefix in
        ''|*[!0-9]*) die 64 "invalid BEAMOS_EGRESS_DENY prefix: $item" ;;
      esac
      [ "${#prefix}" -le 2 ] && [ "$prefix" -le 32 ] || die 64 "invalid BEAMOS_EGRESS_DENY prefix: $item"
      ;;
  esac
done

RESOLVERS=$(keep_ipv4 "$(awk '$1 == "nameserver" {print $2}' /etc/resolv.conf 2>/dev/null)" | sort -u)
[ -n "$RESOLVERS" ] || die 65 "no IPv4 nameserver found in /etc/resolv.conf"
RESOLVERS_CSV=$(printf '%s\n' "$RESOLVERS" | paste -sd, - | sed 's/,/, /g')

ADDRS=$(ip -4 -o addr show scope global) || die 70 "cannot read interface addresses"
ROUTES=$(ip -4 route show default) || die 70 "cannot read default routes"
LOCAL=$(keep_ipv4 "$(printf '%s\n' "$ADDRS" | awk '{print $4}' | sed 's|/.*||')
  $(printf '%s\n' "$ROUTES" | awk '{for (i = 1; i < NF; i++) if ($i == "via") print $(i + 1)}')" | sort -u)
# Docker shows a connection from the host to its own published address with that address as the source,
# so with no client list the advertised address is dropped like the gateway. A client list may still name it.
if [ -z "$CLIENTS" ]; then
  ADVERTISED=$(printf '%s\n' "${BEAMOS_BASE_URL:-}" | sed -n 's|^https\{0,1\}://\([0-9.]*\).*|\1|p')
  LOCAL=$(keep_ipv4 "$LOCAL $ADVERTISED" | sort -u)
fi
# The container gateway is how slirp4netns presents host-local connections; allowing it would admit every local process.
for ip in $CLIENTS; do
  case $ip in
    0.*|127.*|169.254.*) die 64 "client address not allowed: $ip" ;;
  esac
  [ "${ip%%.*}" -lt 224 ] || die 64 "client address not allowed: $ip"
  if printf '%s\n' "$LOCAL" | grep -qxF -- "$ip"; then die 64 "client address not allowed: $ip"; fi
done

# Deny set extras: local addresses and gateways, plus BEAMOS_EGRESS_DENY items. No trailing comma when empty.
DENY_DYN=$(printf '%s\n%s\n' "$LOCAL" "$EXTRA" | sed '/^$/d' | sort -u | paste -sd, - | sed 's/,/, /g')
# The container's own and gateway addresses never open a connection, even when they fall in an allowed range.
LOCAL_CSV=$(printf '%s\n' "$LOCAL" | sed '/^$/d' | paste -sd, - | sed 's/,/, /g')
LOCAL_DROP=""
if [ -n "$LOCAL_CSV" ]; then LOCAL_DROP="ip saddr { $LOCAL_CSV } drop"; fi

nft -f - <<RULESET || die 70 "firewall setup failed"
flush ruleset
table inet beamos {
  set deny4 { type ipv4_addr; flags interval; auto-merge; elements = { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.88.99.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3${DENY_DYN:+, $DENY_DYN} } }
  set resolvers4 { type ipv4_addr; elements = { $RESOLVERS_CSV } }
  set clients4 { type ipv4_addr; flags interval; elements = { $CLIENTS_CSV } }
  chain input {
    type filter hook input priority filter; policy drop;
    ct state established,related accept
    $LOCAL_DROP
    ip saddr @clients4 tcp dport 18763 ct state new accept
  }
  chain output {
    type filter hook output priority filter; policy drop;
    ct state established,related accept
    oifname "lo" reject
    ip daddr @resolvers4 udp dport 53 accept
    ip daddr @resolvers4 tcp dport 53 accept
      ip daddr @deny4 reject
    meta nfproto ipv4 tcp dport 443 accept
    reject
  }
}
RULESET

nft list chain inet beamos output 2>/dev/null | grep -q 'policy drop' || die 70 "firewall setup failed"

# Private control socket directory shared with the web controller (volume beamos-control).
if [ -n "${BEAMOS_API_SOCKET:-}" ]; then
  [ "$BEAMOS_API_SOCKET" = /run/beamos/api.sock ] || die 64 "BEAMOS_API_SOCKET must be /run/beamos/api.sock"
  [ -d /run/beamos ] || die 67 "/run/beamos is not mounted"
  state=$(stat -c '%a %u %g' /run/beamos) || die 67 "cannot stat /run/beamos"
  case $state in
    '700 10001 10001') ;; # already prepared on an earlier start
    *' 0 0') chmod 0700 /run/beamos && chown 10001:10001 /run/beamos || die 67 "cannot prepare /run/beamos" ;; # chmod must run while root still owns it
    *' 10001 10001') # a fresh volume first mounted by the web container (uid 10001) is created 0755; only its owner may tighten it
      setpriv --reuid=10001 --regid=10001 --clear-groups --inh-caps=-all chmod 0700 /run/beamos || die 67 "cannot tighten /run/beamos" ;;
    *) die 67 "/run/beamos has unexpected owner or mode: $state" ;;
  esac
fi

# Podman 3.4 shows type=env secrets in `podman inspect`, so the token arrives as a mounted file.
if [ -z "${BEAMOS_TOKEN:-}" ] && [ -f /run/secrets/beamos-token ]; then
  BEAMOS_TOKEN=$(cat /run/secrets/beamos-token) || die 66 "cannot read /run/secrets/beamos-token"
  export BEAMOS_TOKEN
fi

echo "beamos-entrypoint: egress policy active" >&2
exec setpriv --reuid=10001 --regid=10001 --clear-groups --inh-caps=-all --ambient-caps=-all --bounding-set=-all --no-new-privs -- "$@"
