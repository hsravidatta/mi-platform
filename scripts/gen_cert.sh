#!/usr/bin/env bash
# Self-signed TLS certificate for the nginx reverse proxy in front of the MI Cockpit.
# Usage: scripts/gen_cert.sh [--force] [extra-hostname-or-ip ...]
# Writes docker/nginx/certs/mi.crt and mi.key (git-ignored). Valid 825 days.
set -euo pipefail
cd "$(dirname "$0")/.."
dir=docker/nginx/certs
force=0
[ "${1:-}" = "--force" ] && { force=1; shift; }
if [ -f "$dir/mi.crt" ] && [ -f "$dir/mi.key" ] && [ "$force" = 0 ]; then
  echo "[certs] $dir/mi.crt exists (use --force to regenerate)"; exit 0
fi
mkdir -p "$dir"
host=$(hostname -f 2>/dev/null || hostname)
san="DNS:localhost,IP:127.0.0.1,DNS:${host}"
[ "$host" != "$(hostname -s)" ] && san="${san},DNS:$(hostname -s)"
for ip in $(hostname -I 2>/dev/null || true); do
  case "$ip" in *:*) ;; *) san="${san},IP:${ip}" ;; esac
done
for extra in "$@"; do
  if [[ "$extra" =~ ^[0-9.]+$ ]]; then san="${san},IP:${extra}"; else san="${san},DNS:${extra}"; fi
done
openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 825 \
  -keyout "$dir/mi.key" -out "$dir/mi.crt" \
  -subj "/O=Northwind MI Prototype/CN=${host}" \
  -addext "subjectAltName=${san}" \
  -addext "keyUsage=digitalSignature,keyEncipherment" \
  -addext "extendedKeyUsage=serverAuth" 2>/dev/null
chmod 644 "$dir/mi.crt"; chmod 640 "$dir/mi.key"
echo "[certs] created $dir/mi.crt for ${san}"
echo "[certs] browsers will warn (self-signed). To trust it on this host:"
echo "        sudo cp $dir/mi.crt /usr/local/share/ca-certificates/mi-cockpit.crt && sudo update-ca-certificates"
