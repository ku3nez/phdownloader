#!/bin/bash
# Retire date for temporary (already paid, not renewed) cluster nodes.
#
# The date lives in the cluster allow-list, next to the node's address:
#
#   57.131.195.41   retire=2027-01-10   # ovh-pl-01, paid until 2027-01-11
#
# (/etc/phdownloader/cluster-ips, or deploy/phd-cluster-ips in the checkout).
# PHD_RETIRE_AT in .env overrides it for this node. A bare date means 00:00 UTC
# of that day; "2027-01-10T18:00Z" style timestamps are accepted too.
#
# Two sides act on the same line:
#   * this script, run by phdownloader-retire.timer on the node itself, drains
#     its workers (running jobs finish, no new ones are taken), disables the
#     phdownloader units and unmounts the shared storage;
#   * phd-firewall.sh on every other node drops the address from the Redis /
#     API / GlusterFS allow-list once the date has passed.
#
# Usage: phd-retire.sh status | expired | run
#   expired  exit 0 when this node's date has passed, 1 otherwise
#   run      retire now if the date has passed (idempotent)
# PHD_RETIRE_DRY_RUN=1 prints the actions instead of running them.
set -euo pipefail

SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PHD_DIR=${PHD_DIR:-$(dirname "$SELF_DIR")}
ENV_FILE="$PHD_DIR/.env"
IPS_FILE="${PHD_CLUSTER_IPS_FILE:-/etc/phdownloader/cluster-ips}"
if [ ! -r "$IPS_FILE" ] && [ -r "$PHD_DIR/deploy/phd-cluster-ips" ]; then
  IPS_FILE="$PHD_DIR/deploy/phd-cluster-ips"
fi
STATE_FILE=${PHD_RETIRE_STATE_FILE:-/var/lib/phdownloader/retired}
DRAIN_TIMEOUT=${PHD_RETIRE_DRAIN_TIMEOUT:-45min}
DRY_RUN=${PHD_RETIRE_DRY_RUN:-}

log() { echo "phd-retire: $*"; }
run() {
  if [ -n "$DRY_RUN" ]; then echo "  would run: $*"; else "$@"; fi
}

env_value() {
  [ -r "$ENV_FILE" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" | tail -n 1 | sed -e 's/^"//' -e 's/"$//'
}

local_ipv4s() {
  if [ -n "${PHD_LOCAL_IPS:-}" ]; then
    printf '%s\n' $PHD_LOCAL_IPS
  else
    ip -4 -o addr show 2>/dev/null | awk '{split($4, a, "/"); print a[1]}'
    # Behind 1:1 NAT the public address is not on an interface.
    curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || true
  fi
}

# Retire date of this node: .env first, then the allow-list line of any local address.
retire_at() {
  local value
  value=$(env_value PHD_RETIRE_AT)
  if [ -n "$value" ]; then
    printf '%s\n' "$value"
    return
  fi
  [ -r "$IPS_FILE" ] || return 0
  local ips
  ips=$(local_ipv4s | sort -u)
  awk -v ips="$ips" '
    BEGIN { n = split(ips, list, "\n"); for (i = 1; i <= n; i++) mine[list[i]] = 1 }
    /^[[:space:]]*(#|$)/ { next }
    {
      sub(/\r$/, "")
      sub(/#.*/, "")
      if (!($1 in mine)) next
      for (i = 2; i <= NF; i++) if ($i ~ /^retire=/) { sub(/^retire=/, "", $i); print $i; exit }
    }' "$IPS_FILE"
}

to_epoch() { date -u -d "$1" +%s 2>/dev/null; }

RETIRE_AT=$(retire_at)
RETIRE_TS=""
if [ -n "$RETIRE_AT" ]; then
  RETIRE_TS=$(to_epoch "$RETIRE_AT") || { log "invalid retire date '$RETIRE_AT' (use YYYY-MM-DD)" >&2; exit 2; }
fi
NOW=$(date -u +%s)

is_expired() { [ -n "$RETIRE_TS" ] && [ "$NOW" -ge "$RETIRE_TS" ]; }

retire_now() {
  local storage
  storage=$(env_value SHARED_STORAGE_ROOT)
  log "retire date $RETIRE_AT reached; leaving the cluster"

  # Nothing may bring the services back after a reboot in the middle of the drain.
  run systemctl disable phdownloader-worker phdownloader-api phdownloader-ytdlp-update.timer \
    phdownloader-yt-tunnel phdownloader-yt-tunnel-health.timer phdownloader-updates-check.timer \
    phd-mount-guard.timer 2>/dev/null || true
  run systemctl stop phdownloader-api 2>/dev/null || true

  # Warm shutdown: every rq worker finishes its current job and takes no new one.
  # Allow a long chunk to finish instead of the default 90 s stop timeout.
  run mkdir -p /run/systemd/system/phdownloader-worker.service.d
  if [ -z "$DRY_RUN" ]; then
    printf '[Service]\nTimeoutStopSec=%s\n' "$DRAIN_TIMEOUT" \
      >/run/systemd/system/phdownloader-worker.service.d/retire.conf
  fi
  run systemctl daemon-reload
  log "draining phdownloader-worker (up to $DRAIN_TIMEOUT)"
  run systemctl stop phdownloader-worker || true
  run rm -f /run/systemd/system/phdownloader-worker.service.d/retire.conf
  run systemctl daemon-reload

  run systemctl stop phdownloader-yt-tunnel phdownloader-yt-tunnel-health.timer \
    phdownloader-ytdlp-update.timer phdownloader-updates-check.timer phd-mount-guard.timer 2>/dev/null || true

  if [ -n "$storage" ] && [ "$storage" != "/" ]; then
    if grep -qE "^[^#][^[:space:]]*[[:space:]]+${storage//\//\\/}[[:space:]]" /etc/fstab 2>/dev/null; then
      log "commenting out the $storage entry in /etc/fstab"
      run cp -a /etc/fstab "/etc/fstab.phd-retire.$(date -u +%Y%m%d%H%M%S)"
      run sed -i -E "s#^([^#][^[:space:]]*[[:space:]]+${storage}[[:space:]].*)#\# phd-retired $(date -u +%F): \1#" /etc/fstab
    fi
    if findmnt -rn "$storage" >/dev/null 2>&1; then
      log "unmounting $storage"
      run umount "$storage" || run umount -l "$storage" || true
    fi
  fi

  if [ -z "$DRY_RUN" ]; then
    mkdir -p "$(dirname "$STATE_FILE")"
    printf 'retired_at=%s retire_date=%s\n' "$(date -u +%FT%TZ)" "$RETIRE_AT" >"$STATE_FILE"
  fi
  run systemctl disable phdownloader-retire.timer 2>/dev/null || true
  log "done: services disabled, storage unmounted; other nodes drop $RETIRE_AT-expired addresses from their firewall"
}

case "${1:-status}" in
  status)
    if [ -z "$RETIRE_AT" ]; then
      echo "no retire date (permanent node)"
    elif [ -f "$STATE_FILE" ]; then
      echo "retired: $(cat "$STATE_FILE")"
    elif is_expired; then
      echo "retire date $RETIRE_AT has passed; retirement pending"
    else
      left=$(( (RETIRE_TS - NOW) / 3600 ))
      echo "retire at $RETIRE_AT ($(date -u -d "@$RETIRE_TS" +%FT%TZ)), $((left / 24)) d $((left % 24)) h left"
    fi
    ;;
  expired)
    is_expired
    ;;
  run)
    if ! is_expired; then
      [ -n "$RETIRE_AT" ] && log "retire at $RETIRE_AT; nothing to do yet"
      exit 0
    fi
    if [ -f "$STATE_FILE" ] && [ -z "$DRY_RUN" ]; then
      log "already retired: $(cat "$STATE_FILE")"
      exit 0
    fi
    retire_now
    ;;
  *)
    echo "usage: $0 status|expired|run" >&2
    exit 2
    ;;
esac
