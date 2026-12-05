#!/bin/bash
# YouTube exits for one PHD node: one SSH SOCKS tunnel per peer in
# YT_TUNNEL_PEERS.  A node must list at least two peers on different hosts and
# must never list itself.
#
#   phd-yt-tunnel.sh start   # run the tunnels (systemd ExecStart)
#   phd-yt-tunnel.sh check   # probe every tunnel through YouTube (timer)
#   phd-yt-tunnel.sh key     # create/print this node's tunnel public key
#
# The peer side accepts the key in /home/phdtunnel/.ssh/authorized_keys with:
#   restrict,port-forwarding,command="/usr/sbin/nologin" <key>
# so the account cannot open a shell and cannot forward remote ports; the
# SOCKS listener stays on 127.0.0.1 of this node.
set -uo pipefail

PROJECT_DIR="${PHD_DIR:-/opt/phdownloader}"
ENV_FILE="$PROJECT_DIR/.env"
KEY=/root/.ssh/phd_yt_tunnel
KNOWN=/root/.ssh/phd_yt_tunnel_known_hosts
env_value() {
  [ -r "$ENV_FILE" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" | tail -n 1 | sed -e 's/^"//' -e 's/"$//'
}

PEERS="$(env_value YT_TUNNEL_PEERS)"
BASE_PORT="${BASE_PORT:-$(env_value YT_TUNNEL_BASE_PORT)}"
BASE_PORT="${BASE_PORT:-1080}"

log() { printf '%s phd-yt-tunnel: %s\n' "$(date -u +%FT%TZ)" "$*"; }

ensure_key() {
  install -d -m 700 /root/.ssh
  if [ ! -f "$KEY" ]; then
    ssh-keygen -q -t ed25519 -N '' -C "phd-yt-tunnel-$(hostname)" -f "$KEY"
    log "generated $KEY"
  fi
  chmod 600 "$KEY"
  cat "$KEY.pub"
}

ensure_known_host() {
  local host=$1
  touch "$KNOWN"
  chmod 600 "$KNOWN"
  if ! ssh-keygen -F "$host" -f "$KNOWN" >/dev/null 2>&1; then
    ssh-keyscan -T 10 -H "$host" >>"$KNOWN" 2>/dev/null || true
  fi
}

start() {
  if [ -z "$PEERS" ]; then
    log "YT_TUNNEL_PEERS is empty; nothing to run"
    exit 1
  fi
  [ -f "$KEY" ] || { log "missing $KEY (run: $0 key)"; exit 1; }
  local pids=() port=$BASE_PORT peer name host
  for peer in $PEERS; do
    name=${peer%%=*}
    host=${peer#*=}
    if [ "$host" = "$(hostname)" ] || [ "$host" = "$(hostname -I | awk '{print $1}')" ]; then
      log "peer $name=$host is this node; a node must not tunnel into itself"
      exit 1
    fi
    ensure_known_host "$host"
    log "tunnel $name -> phdtunnel@$host on 127.0.0.1:$port"
    (
      while :; do
        ssh -N -D "127.0.0.1:$port" -i "$KEY" \
          -o UserKnownHostsFile="$KNOWN" -o StrictHostKeyChecking=yes \
          -o BatchMode=yes -o ExitOnForwardFailure=yes -o ConnectTimeout=10 \
          -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
          "phdtunnel@$host" || true
        log "tunnel $name ($host) closed; reconnecting in 5s"
        sleep 5
      done
    ) &
    pids+=("$!")
    port=$((port + 1))
  done
  trap 'kill "${pids[@]}" 2>/dev/null; wait; exit 0' TERM INT
  wait -n "${pids[@]}"
  kill "${pids[@]}" 2>/dev/null
  wait
  exit 1
}

check() {
  if [ -z "$PEERS" ]; then
    log "YT_TUNNEL_PEERS is empty"
    exit 1
  fi
  local port=$BASE_PORT peer name host url code egress rc=0
  for peer in $PEERS; do
    name=${peer%%=*}
    host=${peer#*=}
    url="socks5h://127.0.0.1:$port"
    code=$(curl -s -o /dev/null -m 12 -w '%{http_code}' -x "$url" https://www.youtube.com/generate_204 2>/dev/null)
    if [ "$code" = 204 ] || [ "$code" = 200 ]; then
      egress=$(curl -s -m 8 -x "$url" https://ifconfig.me 2>/dev/null)
      log "OK tunnel $name ($host) port $port egress=${egress:-unknown}"
    else
      log "FAIL tunnel $name ($host) port $port http=${code:-none}"
      rc=1
    fi
    port=$((port + 1))
  done
  return $rc
}

case "${1:-}" in
  start) start ;;
  check) check ;;
  key) ensure_key ;;
  *) echo "usage: $0 start|check|key" >&2; exit 2 ;;
esac
