#!/bin/sh
# Cluster allow-list and worker outbound SSRF firewall for phdownloader.
#
# 1. INPUT (PHD_CLUSTER / PHD_CLUSTER6):
#    Internal ports (Redis, HTTP API, GlusterFS) accept connections only from
#    /etc/phdownloader/cluster-ips (or deploy/phd-cluster-ips fallback),
#    localhost and the Docker networks.
#
# 2. OUTPUT (PHD_WORKER_EGRESS / PHD_WORKER_EGRESS6):
#    When the unprivileged "phdownloader" user exists, restrict its outbound
#    connections so even external binaries (curl_cffi, aria2c, ffmpeg, deno)
#    cannot reach cloud metadata, RFC1918 private networks, or unrelated
#    localhost services.
#
# 3. Temporary nodes: an allow-list line may carry a retire date,
#      57.131.195.41   retire=2027-01-10   # ovh-pl-01
#    Once the date (00:00 UTC for a bare date) plus a grace window
#    (PHD_FIREWALL_RETIRE_GRACE_SECONDS, default 3600) has passed, the address
#    leaves the allow-list and its already established connections to these
#    ports are dropped too (PHD_RETIRED). phd-firewall-refresh.timer re-runs
#    this script, so the node leaves on time without anybody touching the cluster.
#
# Re-running is safe: chains are rebuilt and a single jump rule is installed.
set -eu

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PHD_DIR=${PHD_DIR:-$(dirname "$SELF_DIR")}
ENV_FILE="$PHD_DIR/.env"
IPS_FILE="${PHD_CLUSTER_IPS_FILE:-/etc/phdownloader/cluster-ips}"
if [ ! -r "$IPS_FILE" ] && [ -r "$PHD_DIR/deploy/phd-cluster-ips" ]; then
  IPS_FILE="$PHD_DIR/deploy/phd-cluster-ips"
fi

env_value() {
  [ -r "$ENV_FILE" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" | tail -n 1 | sed -e 's/^"//' -e 's/"$//'
}

APP_PORT=$(env_value PORT)
APP_PORT=${APP_PORT:-5008}
ALLOW_PUBLIC_APP=$(env_value PHD_PUBLIC_APP_PORT)
case "$ALLOW_PUBLIC_APP" in
  1|true|TRUE|yes|YES) PORTS="6380,24007,24008,49152:60999" ;;
  *) PORTS="6380,24007,24008,49152:60999,$APP_PORT" ;;
esac

REDIS_URL_VALUE=$(env_value REDIS_URL)
REDIS_PORT=""
if [ -n "$REDIS_URL_VALUE" ]; then
  REDIS_ADDR=$(printf '%s' "$REDIS_URL_VALUE" | sed -E 's#^rediss?://##; s#/.*$##; s#^.*@##')
  case "$REDIS_ADDR" in
    *:*) REDIS_PORT=${REDIS_ADDR##*:} ;;
  esac
fi

TUNNEL_BASE=$(env_value YT_TUNNEL_BASE_PORT)
TUNNEL_BASE=${TUNNEL_BASE:-1080}
TUNNEL_END=$((TUNNEL_BASE + 15))
ALLOW_PRIVATE=$(env_value PHD_EGRESS_ALLOW_PRIVATE)

CLUSTER_IPS=""
RETIRED_IPS=""
RETIRE_GRACE_SECONDS=${PHD_FIREWALL_RETIRE_GRACE_SECONDS:-3600}
NOW=$(date -u +%s)
if [ -r "$IPS_FILE" ]; then
  while read -r ip rest || [ -n "$ip" ]; do
    case "$ip" in ''|'#'*) continue ;; esac
    retire=$(printf '%s\n' "${rest%%#*}" | tr -d '\r' | sed -n 's/.*retire=\([^[:space:]]*\).*/\1/p')
    if [ -n "$retire" ]; then
      if ts=$(date -u -d "$retire" +%s 2>/dev/null); then
        if [ "$NOW" -ge $((ts + RETIRE_GRACE_SECONDS)) ]; then
          RETIRED_IPS="$RETIRED_IPS $ip"
          continue
        fi
      else
        # Keep a live node reachable when its date is mistyped.
        echo "phd-firewall: invalid retire date '$retire' for $ip, keeping it" >&2
      fi
    fi
    CLUSTER_IPS="$CLUSTER_IPS $ip"
  done <"$IPS_FILE"
fi

remove_jumps() {
  cmd=$1
  hook=$2
  chain=$3
  while "$cmd" -w 5 -S "$hook" | grep -q -- "-j $chain"; do
    spec=$("$cmd" -w 5 -S "$hook" | grep -- "-j $chain" | head -1 | sed "s/^-A $hook //")
    # shellcheck disable=SC2086
    "$cmd" -w 5 -D "$hook" $spec
  done
}

apply_family() {
  cmd=$1
  chain=$2
  allowed=$3

  "$cmd" -w 5 -N "$chain" 2>/dev/null || "$cmd" -w 5 -F "$chain"
  for ip in $allowed; do
    "$cmd" -w 5 -A "$chain" -s "$ip" -j RETURN
  done
  "$cmd" -w 5 -A "$chain" -j DROP

  remove_jumps "$cmd" INPUT "$chain"
  "$cmd" -w 5 -I INPUT 1 -p tcp -m conntrack --ctstate NEW \
    -m multiport --dports "$PORTS" -j "$chain"
}

apply_worker_egress_v4() {
  uid=$1
  chain="PHD_WORKER_EGRESS"
  local_ports="6379,6380,$APP_PORT,${TUNNEL_BASE}:${TUNNEL_END}"
  if [ -n "$REDIS_PORT" ] && [ "$REDIS_PORT" != "6379" ] && [ "$REDIS_PORT" != "6380" ]; then
    local_ports="$local_ports,$REDIS_PORT"
  fi

  iptables -w 5 -N "$chain" 2>/dev/null || iptables -w 5 -F "$chain"
  iptables -w 5 -A "$chain" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  # Allow DNS resolution.
  iptables -w 5 -A "$chain" -p udp --dport 53 -j RETURN
  iptables -w 5 -A "$chain" -p tcp --dport 53 -j RETURN
  # Allow loopback ONLY to Redis, API, and configured SOCKS tunnel ports.
  iptables -w 5 -A "$chain" -d 127.0.0.0/8 -p tcp -m multiport --dports "$local_ports" -j RETURN
  iptables -w 5 -A "$chain" -d 127.0.0.0/8 -j DROP
  # Allow explicitly listed cluster peers (e.g. central Redis).
  for ip in $CLUSTER_IPS; do
    iptables -w 5 -A "$chain" -d "$ip" -j RETURN
  done
  if [ -n "$ALLOW_PRIVATE" ]; then
    for net in $(printf '%s' "$ALLOW_PRIVATE" | tr ',' ' '); do
      [ -n "$net" ] && iptables -w 5 -A "$chain" -d "$net" -j RETURN
    done
  fi
  # Block cloud metadata, link-local, private, CGNAT and unspecified networks.
  for net in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16; do
    iptables -w 5 -A "$chain" -d "$net" -j DROP
  done
  iptables -w 5 -A "$chain" -j RETURN

  remove_jumps iptables OUTPUT "$chain"
  iptables -w 5 -I OUTPUT 1 -m owner --uid-owner "$uid" -j "$chain"
}

apply_worker_egress_v6() {
  uid=$1
  chain="PHD_WORKER_EGRESS6"
  local_ports="6379,6380,$APP_PORT,${TUNNEL_BASE}:${TUNNEL_END}"
  if [ -n "$REDIS_PORT" ] && [ "$REDIS_PORT" != "6379" ] && [ "$REDIS_PORT" != "6380" ]; then
    local_ports="$local_ports,$REDIS_PORT"
  fi

  ip6tables -w 5 -N "$chain" 2>/dev/null || ip6tables -w 5 -F "$chain"
  ip6tables -w 5 -A "$chain" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  ip6tables -w 5 -A "$chain" -p udp --dport 53 -j RETURN
  ip6tables -w 5 -A "$chain" -p tcp --dport 53 -j RETURN
  ip6tables -w 5 -A "$chain" -d ::1/128 -p tcp -m multiport --dports "$local_ports" -j RETURN
  ip6tables -w 5 -A "$chain" -d ::1/128 -j DROP
  for net in ::/128 fc00::/7 fe80::/10 ::ffff:127.0.0.0/104 ::ffff:10.0.0.0/104 ::ffff:169.254.0.0/112 ::ffff:172.16.0.0/108 ::ffff:192.168.0.0/112; do
    ip6tables -w 5 -A "$chain" -d "$net" -j DROP
  done
  ip6tables -w 5 -A "$chain" -j RETURN

  remove_jumps ip6tables OUTPUT "$chain"
  ip6tables -w 5 -I OUTPUT 1 -m owner --uid-owner "$uid" -j "$chain"
}

if ! command -v iptables >/dev/null 2>&1; then
  echo "phd-firewall: iptables is not installed" >&2
  exit 1
fi

apply_family iptables PHD_CLUSTER "127.0.0.1 172.16.0.0/12 $CLUSTER_IPS"

# Retired nodes: drop every packet to the internal ports, not only new
# connections, so a still-mounted GlusterFS client or a connected worker is cut.
iptables -w 5 -N PHD_RETIRED 2>/dev/null || iptables -w 5 -F PHD_RETIRED
for ip in $RETIRED_IPS; do
  iptables -w 5 -A PHD_RETIRED -s "$ip" -j DROP
done
remove_jumps iptables INPUT PHD_RETIRED
if [ -n "$RETIRED_IPS" ]; then
  iptables -w 5 -I INPUT 1 -p tcp -m multiport --dports "$PORTS" -j PHD_RETIRED
  echo "phd-firewall: retired (past their date):$RETIRED_IPS"
fi

# The components are IPv4-only; close the same ports on IPv6 as well so that a
# future listener cannot bypass the allow-list.
if command -v ip6tables >/dev/null 2>&1; then
  apply_family ip6tables PHD_CLUSTER6 "::1"
fi

if id -u phdownloader >/dev/null 2>&1; then
  PHD_UID=$(id -u phdownloader)
  apply_worker_egress_v4 "$PHD_UID"
  if command -v ip6tables >/dev/null 2>&1; then
    apply_worker_egress_v6 "$PHD_UID"
  fi
  echo "phd-firewall: outbound SSRF firewall applied for uid=$PHD_UID (phdownloader)"
fi

echo "phd-firewall: Redis/API/Gluster ports ($PORTS) are limited to: 127.0.0.1 172.16.0.0/12 $CLUSTER_IPS"
