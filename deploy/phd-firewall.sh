#!/bin/sh
# Cluster allow-list for phd's internal ports.
#
# The web UI is public through the reverse proxy (80/443) and SSH is managed
# separately. Everything the components use to talk to each other -- Redis,
# the HTTP API and GlusterFS -- is reachable from the addresses in
# deploy/phd-cluster-ips, localhost and the Docker networks only.
#
# Re-running is safe: the PHD_CLUSTER chain is rebuilt and a single INPUT jump
# is installed.
set -eu

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PHD_DIR=${PHD_DIR:-$(dirname "$SELF_DIR")}
IPS_FILE="$PHD_DIR/deploy/phd-cluster-ips"
PORTS="6380,24007,24008,49152:60999,5008"

CLUSTER_IPS=""
if [ -r "$IPS_FILE" ]; then
  CLUSTER_IPS=$(grep -vE '^[[:space:]]*(#|$)' "$IPS_FILE" | tr '\n' ' ')
fi

apply_family() {
  cmd=$1
  chain=$2
  allowed=$3

  "$cmd" -w 5 -N "$chain" 2>/dev/null || "$cmd" -w 5 -F "$chain"
  for ip in $allowed; do
    "$cmd" -w 5 -A "$chain" -s "$ip" -j RETURN
  done
  "$cmd" -w 5 -A "$chain" -j DROP

  while "$cmd" -w 5 -S INPUT | grep -q -- "-j $chain"; do
    spec=$("$cmd" -w 5 -S INPUT | grep -- "-j $chain" | head -1 | sed 's/^-A INPUT //')
    # shellcheck disable=SC2086
    "$cmd" -w 5 -D INPUT $spec
  done
  "$cmd" -w 5 -I INPUT 1 -p tcp -m conntrack --ctstate NEW \
    -m multiport --dports "$PORTS" -j "$chain"
}

if ! command -v iptables >/dev/null 2>&1; then
  echo "phd-firewall: iptables is not installed" >&2
  exit 1
fi

apply_family iptables PHD_CLUSTER "127.0.0.1 172.16.0.0/12 $CLUSTER_IPS"

# The components are IPv4-only; close the same ports on IPv6 as well so that a
# future listener cannot bypass the allow-list.
if command -v ip6tables >/dev/null 2>&1; then
  apply_family ip6tables PHD_CLUSTER6 "::1"
fi

echo "phd-firewall: Redis/API/Gluster ports are limited to: 127.0.0.1 172.16.0.0/12 $CLUSTER_IPS"
