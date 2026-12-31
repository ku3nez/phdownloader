#!/bin/bash
# Installs phdownloader on a fresh Debian/Ubuntu or AlmaLinux/RHEL 10 server:
# system packages, a Python virtual environment, a private Redis instance, the
# configuration file and the systemd services. Run from the repository:
#
#   sudo ./deploy/setup.sh                # API + worker
#   sudo ./deploy/setup.sh --worker-only  # worker only (cluster nodes)
#
# Re-running is safe: existing .env values, the virtual environment and the
# Redis password are kept.
set -euo pipefail

ROLE=full
for arg in "$@"; do
  case "$arg" in
    --worker-only) ROLE=worker ;;
    --api-only) ROLE=api ;;
    -h|--help) echo "usage: $0 [--worker-only|--api-only]"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "Error: run as root, e.g. sudo ./deploy/setup.sh" >&2
  exit 1
fi

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$PROJECT_DIR/.env"
VENV_DIR="$PROJECT_DIR/venv"
REDIS_CONF=/etc/redis/phdownloader.conf
REDIS_DATA=/var/lib/redis-phdownloader
DEFAULT_REDIS_PORT=6380

log() { printf '\n=== %s ===\n' "$*"; }
die() { echo "Error: $*" >&2; exit 1; }
env_value() { grep -E "^$1=" "$ENV_FILE" | head -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' || true; }
install_unit() { sed "s#/opt/phdownloader#${PROJECT_DIR}#g" "$PROJECT_DIR/deploy/$1" >"/etc/systemd/system/$1"; chmod 644 "/etc/systemd/system/$1"; }

# ---------------------------------------------------------------------------
# 1. Configuration file
# ---------------------------------------------------------------------------
log "Configuration"

if [ ! -f "$ENV_FILE" ]; then
  cp "$PROJECT_DIR/.env.example" "$ENV_FILE"
  # The example points at /opt/phdownloader; keep the install relocatable.
  sed -i "s#/opt/phdownloader#${PROJECT_DIR}#g" "$ENV_FILE"
  echo "Created $ENV_FILE from .env.example"
fi
grep -qE '^REDIS_URL=' "$ENV_FILE" || echo "REDIS_URL=redis://127.0.0.1:${DEFAULT_REDIS_PORT}/7" >>"$ENV_FILE"
grep -qE '^RQ_WORKER_QUEUES=' "$ENV_FILE" || echo 'RQ_WORKER_QUEUES="phdownloader-default phdownloader-transcript phdownloader-pornhub phdownloader-youtube"' >>"$ENV_FILE"

REDIS_URL_VALUE="$(env_value REDIS_URL)"
APP_PORT="$(env_value PORT)"; APP_PORT="${APP_PORT:-5008}"

# A node past its retire date (deploy/phd-cluster-ips "retire=", or
# PHD_RETIRE_AT) has left the cluster; do not bring its services back.
if PHD_DIR="$PROJECT_DIR" bash "$PROJECT_DIR/deploy/phd-retire.sh" expired 2>/dev/null; then
  die "this node is past its retire date: $(PHD_DIR="$PROJECT_DIR" bash "$PROJECT_DIR/deploy/phd-retire.sh" status)"
fi

# Address part of the URL: "redis://auth@host:port/db".
REDIS_ADDRESS="$(printf '%s' "$REDIS_URL_VALUE" | sed -E 's#^rediss?://##; s#/.*$##; s#^.*@##')"
REDIS_HOST="${REDIS_ADDRESS%:*}"
REDIS_PORT="${REDIS_ADDRESS##*:}"
# Only our own default address is managed here; anything else is an external
# Redis the administrator already runs.
LOCAL_REDIS=no
if [[ "$REDIS_HOST" =~ ^(127\.0\.0\.1|localhost|::1)$ && "$REDIS_PORT" =~ ^[0-9]+$ && "$REDIS_PORT" != "6379" ]]; then
  LOCAL_REDIS=yes
fi

# Password from "redis://:pass@host:port/db"; generated for a fresh local instance.
REDIS_PASS=""
case "$REDIS_URL_VALUE" in
  *"@"*) REDIS_PASS="${REDIS_URL_VALUE#redis://}"; REDIS_PASS="${REDIS_PASS%%@*}"; REDIS_PASS="${REDIS_PASS#*:}" ;;
esac
if [ "$LOCAL_REDIS" = yes ] && [ -z "$REDIS_PASS" ]; then
  REDIS_PASS="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  sed -i "s#^REDIS_URL=.*#REDIS_URL=redis://default:${REDIS_PASS}@127.0.0.1:${REDIS_PORT}/7#" "$ENV_FILE"
  REDIS_URL_VALUE="$(env_value REDIS_URL)"
  echo "Generated a Redis password in $ENV_FILE"
fi
if [ "$LOCAL_REDIS" = yes ]; then
  # Redis 6 (RHEL 9) rejects AUTH with an empty username; name the default user.
  sed -i -E 's#^REDIS_URL=redis://:([^@]+)@#REDIS_URL=redis://default:\1@#' "$ENV_FILE"
  REDIS_URL_VALUE="$(env_value REDIS_URL)"
fi
if [ "$LOCAL_REDIS" = yes ]; then
  echo "Queue: local Redis on 127.0.0.1:${REDIS_PORT}"
else
  echo "Queue: external Redis ($REDIS_ADDRESS)"
fi

# ---------------------------------------------------------------------------
# 2. System packages
# ---------------------------------------------------------------------------
log "System packages"

if command -v apt-get >/dev/null 2>&1; then
  PKGS="python3 python3-venv python3-pip ffmpeg curl aria2 nodejs fail2ban git"
  if [ "$LOCAL_REDIS" = yes ]; then PKGS="$PKGS redis-server"; fi
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $PKGS
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y -q epel-release dnf-plugins-core || true
  # EPEL packages (ffmpeg-free, aria2) pull build-time libraries from CRB.
  dnf config-manager --set-enabled crb >/dev/null 2>&1 \
    || dnf config-manager --set-enabled powertools >/dev/null 2>&1 || true
  RHEL_MAJOR="$(rpm -E %rhel 2>/dev/null || true)"
  if [ -n "$RHEL_MAJOR" ] && [ "$RHEL_MAJOR" != "%rhel" ]; then
    dnf install -y -q "https://mirrors.rpmfusion.org/free/el/rpmfusion-free-release-${RHEL_MAJOR}.noarch.rpm" || true
  fi
  if rpm -q ffmpeg-free >/dev/null 2>&1; then
    # RPM Fusion has the full build; EPEL's ffmpeg-free is an acceptable fallback.
    dnf swap -y -q ffmpeg-free ffmpeg --allowerasing || true
  fi
  # RHEL 8/9 ship Python 3.9 as python3; the app needs 3.11 or newer.
  # RHEL 10 ships 3.12 as python3 and has no python3.11 package.
  if [ -n "$RHEL_MAJOR" ] && [ "$RHEL_MAJOR" != "%rhel" ] && [ "$RHEL_MAJOR" -ge 10 ] 2>/dev/null; then
    PKGS="python3 python3-pip curl aria2 nodejs fail2ban git policycoreutils-python-utils"
  else
    PKGS="python3.11 python3.11-pip python3-pip curl aria2 nodejs fail2ban git policycoreutils-python-utils"
  fi
  dnf install -y -q $PKGS
  if ! command -v ffmpeg >/dev/null 2>&1; then
    # RPM Fusion's full build first, EPEL's ffmpeg-free when that repo is absent.
    dnf install -y -q ffmpeg || dnf install -y -q ffmpeg-free || true
  fi
  if [ "$LOCAL_REDIS" = yes ]; then
    # RHEL 10 ships valkey instead of redis; either binary satisfies the unit.
    dnf install -y -q redis || dnf install -y -q valkey || true
    if ! command -v redis-server >/dev/null 2>&1 && command -v valkey-server >/dev/null 2>&1; then
      ln -sf "$(command -v valkey-server)" /usr/bin/redis-server
      ln -sf "$(command -v valkey-cli)" /usr/bin/redis-cli
    fi
  fi
else
  die "neither apt-get nor dnf found; install python3, ffmpeg, curl, aria2 and redis by hand"
fi

command -v ffmpeg >/dev/null 2>&1 \
  || die "ffmpeg is required: on RHEL/CentOS install it from RPM Fusion or EPEL (ffmpeg-free)"

# ---------------------------------------------------------------------------
# 3. Python 3.11+
# ---------------------------------------------------------------------------
log "Python"

PYTHON_BIN=""
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null 2>&1 \
    && "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PYTHON_BIN="$candidate"
    break
  fi
done
[ -n "$PYTHON_BIN" ] || die "Python 3.11 or newer is required"
echo "Using $("$PYTHON_BIN" --version)"

if [ -x "$VENV_DIR/bin/python" ] \
  && ! "$VENV_DIR/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  backup_dir="${VENV_DIR}.old.$(date +%Y%m%d%H%M%S)"
  echo "Existing virtual environment is older than Python 3.11; moved to $backup_dir"
  mv "$VENV_DIR" "$backup_dir"
fi
if [ ! -x "$VENV_DIR/bin/python" ]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/pip" install -q --upgrade pip
if [ -f "$PROJECT_DIR/requirements.txt" ]; then
  "$VENV_DIR/bin/pip" install -q -r "$PROJECT_DIR/requirements.txt"
fi
# Pin onnx-asr so every node runs the same model registry, adapter API, and
# preprocessor names (0.14.0 fixes INT8 accuracy/speed and renames the
# WeSpeaker Kaldi preset to kaldi_hamming).
"$VENV_DIR/bin/pip" install -q "onnx-asr[cpu,hub]==0.14.0"
"$VENV_DIR/bin/python" -c 'import onnx_asr, importlib.metadata as m; print("onnx-asr", m.version("onnx-asr"))'
# YouTube breaks older extractors quickly; the nightly build carries fixes first.
"$VENV_DIR/bin/pip" install -q -U --pre "yt-dlp[default,curl-cffi]"
"$VENV_DIR/bin/python" -c 'import sys, yt_dlp; assert sys.version_info >= (3, 11); print(f"Python {sys.version.split()[0]}, yt-dlp {yt_dlp.version.__version__}")'

# deno is yt-dlp's preferred JavaScript runtime for YouTube challenges.
if ! command -v deno >/dev/null 2>&1; then
  log "deno"
  tmp_zip="$(mktemp --suffix=.zip)"
  if curl -fsSL -o "$tmp_zip" https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip; then
    "$VENV_DIR/bin/python" -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extract("deno", "/usr/local/bin")' "$tmp_zip"
    chmod 755 /usr/local/bin/deno
  else
    echo "Warning: deno download failed; YouTube needs node >= 20 (see YT_DLP_JS_RUNTIME)."
  fi
  rm -f "$tmp_zip"
fi

# ---------------------------------------------------------------------------
# 4. Redis
# ---------------------------------------------------------------------------
if [ "$LOCAL_REDIS" = yes ]; then
  log "Redis"
  command -v redis-server >/dev/null 2>&1 || die "redis-server is not installed"
  if [ -f "$REDIS_CONF" ] && grep -qE '^tls-port[[:space:]]+' "$REDIS_CONF"; then
    echo "Keeping existing TLS Redis config ($REDIS_CONF)"
  else
    REDIS_BIND="$(env_value REDIS_BIND)"; REDIS_BIND="${REDIS_BIND:-127.0.0.1}"
    install -d -m 750 -o redis -g redis /etc/redis
    install -d -m 750 -o redis -g redis "$REDIS_DATA"
    cat >"$REDIS_CONF" <<EOF
# Managed by deploy/setup.sh — one Redis instance dedicated to phdownloader.
bind ${REDIS_BIND}
port ${REDIS_PORT}
daemonize no
supervised systemd
protected-mode no
requirepass ${REDIS_PASS}
appendonly yes
dir ${REDIS_DATA}
EOF
    chmod 640 "$REDIS_CONF"
    chown root:redis "$REDIS_CONF"
  fi
  # Selinux only lets redis bind ports labelled redis_port_t and write to its
  # own var_lib directory; register ours instead of disabling the policy.
  if [ "$(getenforce 2>/dev/null)" = "Enforcing" ] && command -v semanage >/dev/null 2>&1; then
    semanage port -a -t redis_port_t -p tcp "$REDIS_PORT" 2>/dev/null \
      || semanage port -m -t redis_port_t -p tcp "$REDIS_PORT" 2>/dev/null || true
    semanage fcontext -a -t redis_var_lib_t "${REDIS_DATA}(/.*)?" 2>/dev/null || true
    restorecon -R "$REDIS_DATA" 2>/dev/null || true
  fi
  install_unit phdownloader-redis.service
  systemd_redis=yes
else
  log "Redis (external)"
  if ! "$VENV_DIR/bin/python" - "$ENV_FILE" <<'PY'
import os, sys
from dotenv import load_dotenv
from redis import Redis

load_dotenv(sys.argv[1])
Redis.from_url(os.environ["REDIS_URL"]).ping()
PY
  then
    echo "Warning: REDIS_URL is not reachable; fix it in $ENV_FILE before the services start."
  fi
fi

# ---------------------------------------------------------------------------
# 5. systemd services and runtime user
# ---------------------------------------------------------------------------
log "Services"
PHD_UID="${PHD_UID:-975}"
PHD_GID="${PHD_GID:-975}"
if ! getent group phdownloader >/dev/null 2>&1; then
  if getent group "$PHD_GID" >/dev/null 2>&1; then
    groupadd --system phdownloader
  else
    groupadd --system -g "$PHD_GID" phdownloader
  fi
fi
if ! getent passwd phdownloader >/dev/null 2>&1; then
  if getent passwd "$PHD_UID" >/dev/null 2>&1; then
    useradd --system -g phdownloader --create-home --home-dir /var/lib/phdownloader --shell /usr/sbin/nologin phdownloader
  else
    useradd --system -u "$PHD_UID" -g phdownloader --create-home --home-dir /var/lib/phdownloader --shell /usr/sbin/nologin phdownloader
  fi
  echo "Created the phdownloader system user (uid=$(id -u phdownloader), gid=$(id -g phdownloader))"
fi
install -d -m 750 -o phdownloader -g phdownloader /var/lib/phdownloader
if [ -d /root/.cache/huggingface ] && [ ! -e /var/lib/phdownloader/hf ]; then
  mv /root/.cache/huggingface /var/lib/phdownloader/hf
  chown -R phdownloader:phdownloader /var/lib/phdownloader/hf
  echo "Migrated Hugging Face cache to /var/lib/phdownloader/hf"
else
  install -d -m 750 -o phdownloader -g phdownloader /var/lib/phdownloader/hf
fi

# Restrict secrets in .env to root and the phdownloader group.
chown root:phdownloader "$ENV_FILE"
chmod 640 "$ENV_FILE"

STORAGE_DIR="$(env_value SHARED_STORAGE_ROOT)"; STORAGE_DIR="${STORAGE_DIR:-$PROJECT_DIR/downloads}"
TMP_DOWNLOAD_DIR="$(env_value PHD_DOWNLOAD_TMP_DIR)"; TMP_DOWNLOAD_DIR="${TMP_DOWNLOAD_DIR:-/var/tmp/phd-downloads}"
TELEGRAM_SESSION="$(env_value TELEGRAM_SESSION_PATH)"; TELEGRAM_SESSION="${TELEGRAM_SESSION:-$PROJECT_DIR/telegram.session}"
TELEGRAM_SESSION_DIR="$(dirname "$TELEGRAM_SESSION")"
COOKIE_FILE_SETTING="$(env_value YT_DLP_COOKIE_FILE)"

mkdir -p "$STORAGE_DIR" "$STORAGE_DIR/tasks" "$TMP_DOWNLOAD_DIR"
chown phdownloader:phdownloader "$TMP_DOWNLOAD_DIR" 2>/dev/null || true
chmod 750 "$TMP_DOWNLOAD_DIR" 2>/dev/null || true
# Shared network mounts (NFS/GlusterFS) may enforce squash rules; never fail setup.
chown phdownloader:phdownloader "$STORAGE_DIR" "$STORAGE_DIR/tasks" 2>/dev/null || true
chown -R phdownloader:phdownloader "$STORAGE_DIR/tasks" 2>/dev/null || true
for shared_log in "$STORAGE_DIR/download_links.log" "$STORAGE_DIR/transcripts.log"; do
  if [ -e "$shared_log" ]; then
    chown phdownloader:phdownloader "$shared_log" 2>/dev/null || true
    chmod 640 "$shared_log" 2>/dev/null || true
  fi
done
if [ -d "$STORAGE_DIR/cookies" ]; then
  chown root:phdownloader "$STORAGE_DIR/cookies" 2>/dev/null || true
  chmod 750 "$STORAGE_DIR/cookies" 2>/dev/null || true
  if [ -f "$STORAGE_DIR/cookies/youtube.txt" ]; then
    chgrp phdownloader "$STORAGE_DIR/cookies/youtube.txt" 2>/dev/null || true
    chmod 640 "$STORAGE_DIR/cookies/youtube.txt" 2>/dev/null || true
  fi
  if [ -f "$STORAGE_DIR/cookies/status.json" ]; then
    chmod 644 "$STORAGE_DIR/cookies/status.json" 2>/dev/null || true
  fi
fi
if [ -n "$COOKIE_FILE_SETTING" ]; then
  case "$COOKIE_FILE_SETTING" in
    /*) LOCAL_COOKIE_PATH="$COOKIE_FILE_SETTING" ;;
    *) LOCAL_COOKIE_PATH="$PROJECT_DIR/$COOKIE_FILE_SETTING" ;;
  esac
  if [ -f "$LOCAL_COOKIE_PATH" ]; then
    chgrp phdownloader "$LOCAL_COOKIE_PATH" 2>/dev/null || true
    chmod 640 "$LOCAL_COOKIE_PATH" 2>/dev/null || true
  fi
fi
for session_file in "$TELEGRAM_SESSION" "${TELEGRAM_SESSION}.session"; do
  if [ -f "$session_file" ]; then
    chown phdownloader:phdownloader "$session_file" 2>/dev/null || true
    chmod 600 "$session_file" 2>/dev/null || true
  fi
done

# Sync cluster allow-list outside the git checkout unless explicitly locked.
install -d -m 755 /etc/phdownloader
if [ -f "$PROJECT_DIR/deploy/phd-cluster-ips" ] && [ "${PHD_KEEP_LOCAL_CLUSTER_IPS:-0}" != "1" ]; then
  if [ ! -f /etc/phdownloader/cluster-ips ] || ! cmp -s "$PROJECT_DIR/deploy/phd-cluster-ips" /etc/phdownloader/cluster-ips; then
    install -m 644 "$PROJECT_DIR/deploy/phd-cluster-ips" /etc/phdownloader/cluster-ips
    echo "Synced cluster allow-list to /etc/phdownloader/cluster-ips"
  fi
fi

RW_PATHS="-/var/lib/phdownloader -${TMP_DOWNLOAD_DIR} -${STORAGE_DIR} -${PROJECT_DIR}"
if [ -n "$TELEGRAM_SESSION_DIR" ] && [ "$TELEGRAM_SESSION_DIR" != "$PROJECT_DIR" ] && [ "$TELEGRAM_SESSION_DIR" != "/var/lib/phdownloader" ]; then
  RW_PATHS="${RW_PATHS} -${TELEGRAM_SESSION_DIR}"
fi

for unit in phdownloader-api.service phdownloader-worker.service \
  phdownloader-ytdlp-update.service phdownloader-ytdlp-update.timer; do
  install_unit "$unit"
done
for unit in phdownloader-api.service phdownloader-worker.service; do
  sed -i "s#^ReadWritePaths=.*#ReadWritePaths=${RW_PATHS}#" "/etc/systemd/system/$unit"
done
# The update report runs where the Telegram session lives (the API node).
if [ "$ROLE" != worker ]; then
  for unit in phdownloader-updates-check.service phdownloader-updates-check.timer; do
    install_unit "$unit"
  done
fi
touch /var/log/phdownloader-api.log /var/log/phdownloader-worker.log
chown phdownloader:adm /var/log/phdownloader-api.log /var/log/phdownloader-worker.log 2>/dev/null \
  || chown phdownloader:phdownloader /var/log/phdownloader-api.log /var/log/phdownloader-worker.log
chmod 640 /var/log/phdownloader-api.log /var/log/phdownloader-worker.log

if [ -d /etc/logrotate.d ]; then
  cat >/etc/logrotate.d/phdownloader <<'EOF'
/var/log/phdownloader-api.log /var/log/phdownloader-worker.log {
    weekly
    rotate 8
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF
  chmod 644 /etc/logrotate.d/phdownloader
fi

if [ "${systemd_redis:-no}" = yes ]; then
  systemctl daemon-reload
  systemctl enable --now phdownloader-redis
  redis_ready=no
  for _ in $(seq 1 20); do
    if "$VENV_DIR/bin/python" - "$ENV_FILE" <<'PY' 2>/dev/null
import os, sys
from dotenv import load_dotenv
from redis import Redis

load_dotenv(sys.argv[1])
sys.exit(0 if Redis.from_url(os.environ["REDIS_URL"]).ping() else 1)
PY
    then redis_ready=yes; break; fi
    sleep 1
  done
  [ "$redis_ready" = yes ] \
    || die "local Redis did not start; see journalctl -u phdownloader-redis"
  echo "Redis is up: $REDIS_ADDRESS"
fi

# The legacy single-process unit cannot process RQ jobs and would occupy the port.
if systemctl cat phdownloader >/dev/null 2>&1; then
  systemctl disable --now phdownloader
fi

systemctl daemon-reload

# ---------------------------------------------------------------------------
# 5b. YouTube egress tunnels
# ---------------------------------------------------------------------------
log "YouTube tunnels"
install -m 755 "$PROJECT_DIR/deploy/phd-yt-tunnel.sh" /usr/local/sbin/phd-yt-tunnel.sh
# Every node can serve as an exit for the others: restricted key only, no shell.
if ! getent passwd phdtunnel >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /home/phdtunnel --shell /usr/sbin/nologin phdtunnel
  echo "Created the phdtunnel account for incoming YouTube tunnels"
fi
install -d -m 700 -o phdtunnel -g phdtunnel /home/phdtunnel/.ssh
touch /home/phdtunnel/.ssh/authorized_keys
chmod 600 /home/phdtunnel/.ssh/authorized_keys
chown phdtunnel:phdtunnel /home/phdtunnel/.ssh/authorized_keys
for unit in phdownloader-yt-tunnel.service phdownloader-yt-tunnel-health.service \
  phdownloader-yt-tunnel-health.timer; do
  install_unit "$unit"
done
if [ -n "$(env_value YT_TUNNEL_PEERS)" ]; then
  PHD_DIR="$PROJECT_DIR" /usr/local/sbin/phd-yt-tunnel.sh key >/dev/null
  systemctl enable --now phdownloader-yt-tunnel-health.timer
  systemctl enable phdownloader-yt-tunnel
  systemctl restart phdownloader-yt-tunnel || echo "Warning: YouTube tunnels did not start; add this node's key to its peers (see README 'YouTube egress')."
  echo "YouTube egress: $(env_value YT_TUNNEL_PEERS)"
else
  systemctl disable --now phdownloader-yt-tunnel phdownloader-yt-tunnel-health.timer 2>/dev/null || true
  echo "YT_TUNNEL_PEERS is empty: YouTube tunnels are installed but disabled."
fi

# ---------------------------------------------------------------------------
# 5c. Allow-list firewall
# ---------------------------------------------------------------------------
log "Allow-list firewall"
install -m 755 "$PROJECT_DIR/deploy/phd-firewall.sh" /usr/local/sbin/phd-firewall.sh
install_unit phd-firewall.service
for unit in phd-firewall-refresh.service phd-firewall-refresh.timer; do
  install_unit "$unit"
done
systemctl daemon-reload
systemctl enable phd-firewall.service
systemctl restart phd-firewall.service \
  || echo "Warning: the allow-list firewall did not apply; check iptables"
# Re-applies the allow-list so nodes past their retire date drop out on time.
systemctl enable --now phd-firewall-refresh.timer

# ---------------------------------------------------------------------------
# 5d. Retire date (temporary nodes leave the cluster by themselves)
# ---------------------------------------------------------------------------
log "Retire date"
for unit in phdownloader-retire.service phdownloader-retire.timer; do
  install_unit "$unit"
done
systemctl daemon-reload
systemctl enable --now phdownloader-retire.timer
PHD_DIR="$PROJECT_DIR" bash "$PROJECT_DIR/deploy/phd-retire.sh" status || true

if [ "$ROLE" = worker ]; then
  systemctl disable --now phdownloader-api 2>/dev/null || true
  systemctl enable phdownloader-worker
  systemctl restart phdownloader-worker
elif [ "$ROLE" = api ]; then
  systemctl enable phdownloader-api
  systemctl restart phdownloader-api
else
  systemctl enable phdownloader-api phdownloader-worker
  systemctl restart phdownloader-api phdownloader-worker
fi
systemctl enable --now phdownloader-ytdlp-update.timer
if [ "$ROLE" != worker ]; then
  systemctl enable --now phdownloader-updates-check.timer
fi

# ---------------------------------------------------------------------------
# 6. fail2ban (bans direct connections to the API port)
# ---------------------------------------------------------------------------
if [ "$ROLE" != worker ] && command -v fail2ban-client >/dev/null 2>&1 && systemctl cat fail2ban >/dev/null 2>&1; then
  log "fail2ban"
  install -m 644 "$PROJECT_DIR/deploy/fail2ban-filter.conf" /etc/fail2ban/filter.d/phdownloader.conf
  sed "s#^port = .*#port = ${APP_PORT}#" "$PROJECT_DIR/deploy/fail2ban-jail.conf" >/etc/fail2ban/jail.d/phdownloader.conf
  systemctl enable --now fail2ban
  systemctl restart fail2ban || true
  if ! systemctl is-active --quiet fail2ban; then
    echo "Warning: fail2ban did not start (its own unit may be broken); the app's rate limits still apply."
  fi
fi

# ---------------------------------------------------------------------------
# 7. Verification
# ---------------------------------------------------------------------------
log "Verification"
units=phdownloader-worker
[ "$ROLE" = worker ] || units="phdownloader-api $units"
for unit in $units; do
  if systemctl is-active --quiet "$unit"; then echo "$unit: active"; else echo "$unit: NOT active (journalctl -u $unit -n 50)"; fi
done
if [ "$ROLE" != worker ]; then
  healthy=no
  for _ in $(seq 1 30); do
    if "$VENV_DIR/bin/python" - "$APP_PORT" <<'PY' 2>/dev/null
import json, sys, urllib.request
with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/health", timeout=3) as response:
    sys.exit(0 if response.status == 200 and json.load(response).get("status") == "ok" else 1)
PY
    then healthy=yes; break; fi
    sleep 2
  done
else
  healthy=yes
fi

echo
if [ "$healthy" = yes ]; then
  echo "phdownloader is installed and healthy."
else
  echo "phdownloader is installed, but /health is not OK yet: journalctl -u phdownloader-api -n 50"
fi
cat <<EOF

  Role:    ${ROLE}
  Web UI:  http://<this-server>:${APP_PORT}/
  Health:  http://127.0.0.1:${APP_PORT}/health
  Logs:    journalctl -u phdownloader-api -f   /   journalctl -u phdownloader-worker -f
  Config:  ${ENV_FILE}

Next steps:
  * Internet-facing: put nginx or Caddy in front with TLS. The proxy must allow
    uploads up to MAX_UPLOAD_BYTES (1 GiB) and keep proxy_read_timeout >= 600s.
  * Telegram publishing: fill TELEGRAM_* in ${ENV_FILE}, run
    ./venv/bin/python telegram_auth.py request-code, then complete-code once
    and add phdownloader-telegram to RQ_WORKER_QUEUES on this node only.
  * YouTube egress: add this node's /root/.ssh/phd_yt_tunnel.pub to the
    phdtunnel account of every peer in YT_TUNNEL_PEERS and run
    /usr/local/sbin/phd-yt-tunnel.sh check — see README "YouTube egress".
  * Several servers: one central Redis and one shared SHARED_STORAGE_ROOT for
    every node — see README "Cluster".
EOF
