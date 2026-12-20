#!/bin/bash
# Enable TLS on the phdownloader Redis hub (/etc/redis/phdownloader.conf).
#
# Creates a private self-signed CA and server certificate (idempotent: existing
# certificates are preserved unless REGENERATE=1), copies the public CA cert to
# /etc/phdownloader/redis-ca.crt, and configures Redis to accept TLS connections
# only on port 6380 (port 0 disables plaintext).
#
# Usage:
#   sudo ./deploy/setup-redis-tls.sh <hub-public-ip>
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "Error: run as root" >&2
  exit 1
fi

HUB_IP="${1:-}"
if [ -z "$HUB_IP" ]; then
  HUB_IP="$(curl -s -4 --max-time 5 https://api.ipify.org || hostname -I | awk '{print $1}')"
fi
[ -n "$HUB_IP" ] || { echo "Error: pass the hub IP as the first argument" >&2; exit 1; }

REDIS_CONF="${REDIS_CONF:-/etc/redis/phdownloader.conf}"
TLS_DIR="${REDIS_TLS_DIR:-/etc/redis/tls}"
CA_EXPORT="${REDIS_CA_EXPORT:-/etc/phdownloader/redis-ca.crt}"
TLS_PORT="${REDIS_TLS_PORT:-6380}"
HOSTNAME_SHORT="$(hostname)"

[ -f "$REDIS_CONF" ] || { echo "Error: missing $REDIS_CONF" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "Error: openssl is required" >&2; exit 1; }

install -d -m 750 -o root -g redis "$TLS_DIR"
install -d -m 755 /etc/phdownloader

if [ "${REGENERATE:-0}" = "1" ] || [ ! -f "$TLS_DIR/ca.key" ] || [ ! -f "$TLS_DIR/ca.crt" ]; then
  openssl genrsa -out "$TLS_DIR/ca.key" 4096
  cat >"$TLS_DIR/ca.cnf" <<'CNF'
[req]
distinguished_name=dn
prompt=no
[dn]
CN=phdownloader-redis-ca
[v3_ca]
basicConstraints=critical,CA:TRUE
keyUsage=critical,keyCertSign,cRLSign
subjectKeyIdentifier=hash
CNF
  openssl req -x509 -new -nodes -key "$TLS_DIR/ca.key" -sha256 -days 3650 \
    -config "$TLS_DIR/ca.cnf" -extensions v3_ca -out "$TLS_DIR/ca.crt"
  rm -f "$TLS_DIR/ca.cnf"
  echo "Generated new Redis CA in $TLS_DIR"
fi

if [ "${REGENERATE:-0}" = "1" ] || [ ! -f "$TLS_DIR/redis.key" ] || [ ! -f "$TLS_DIR/redis.crt" ]; then
  openssl genrsa -out "$TLS_DIR/redis.key" 2048
  openssl req -new -key "$TLS_DIR/redis.key" -subj "/CN=${HUB_IP}" -out "$TLS_DIR/redis.csr"
  cat >"$TLS_DIR/redis.ext" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
authorityKeyIdentifier=keyid,issuer
subjectKeyIdentifier=hash
subjectAltName=IP:${HUB_IP},IP:127.0.0.1,DNS:localhost,DNS:${HOSTNAME_SHORT}
EOF
  openssl x509 -req -in "$TLS_DIR/redis.csr" -CA "$TLS_DIR/ca.crt" -CAkey "$TLS_DIR/ca.key" \
    -CAcreateserial -out "$TLS_DIR/redis.crt" -days 3650 -sha256 -extfile "$TLS_DIR/redis.ext"
  rm -f "$TLS_DIR/redis.csr" "$TLS_DIR/redis.ext"
  echo "Generated Redis server cert for IP:${HUB_IP}, 127.0.0.1, localhost, ${HOSTNAME_SHORT}"
fi

chown root:redis "$TLS_DIR/ca.key" "$TLS_DIR/redis.key" "$TLS_DIR/ca.crt" "$TLS_DIR/redis.crt"
chmod 640 "$TLS_DIR/ca.key" "$TLS_DIR/redis.key"
chmod 644 "$TLS_DIR/ca.crt" "$TLS_DIR/redis.crt"
install -m 644 "$TLS_DIR/ca.crt" "$CA_EXPORT"

if [ ! -f "${REDIS_CONF}.pre-tls.bak" ]; then
  cp -a "$REDIS_CONF" "${REDIS_CONF}.pre-tls.bak"
fi

python3 - "$REDIS_CONF" "$TLS_PORT" "$TLS_DIR" <<'PY'
import re
import sys
from pathlib import Path

conf_path = Path(sys.argv[1])
tls_port = sys.argv[2]
tls_dir = sys.argv[3]

settings = {
    "port": "0",
    "tls-port": tls_port,
    "tls-cert-file": f"{tls_dir}/redis.crt",
    "tls-key-file": f"{tls_dir}/redis.key",
    "tls-ca-cert-file": f"{tls_dir}/ca.crt",
    "tls-auth-clients": "no",
    "tls-protocols": '"TLSv1.2 TLSv1.3"',
}

lines = conf_path.read_text(encoding="utf-8").splitlines()
seen = set()
out = []
for line in lines:
    stripped = line.strip()
    matched = None
    for key in settings:
        if re.match(rf"^{re.escape(key)}\s+", stripped):
            matched = key
            break
    if matched:
        if matched not in seen:
            out.append(f"{matched} {settings[matched]}")
            seen.add(matched)
    else:
        out.append(line)

for key, val in settings.items():
    if key not in seen:
        out.append(f"{key} {val}")

conf_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
chown root:redis "$REDIS_CONF"
chmod 640 "$REDIS_CONF"

echo "Redis TLS configured in $REDIS_CONF (backup: ${REDIS_CONF}.pre-tls.bak)"
echo "Copy $CA_EXPORT to every cluster node and update REDIS_URL to:"
echo "  rediss://default:<password>@${HUB_IP}:${TLS_PORT}/7?ssl_ca_certs=${CA_EXPORT}"
