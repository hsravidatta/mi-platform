#!/usr/bin/env bash
# Start the platform automatically when this machine boots: a systemd unit that runs `scripts/k8s/up.sh --boot`
# after Docker (dev: starts the k3d cluster; no rebuild; installs only if not installed yet).
# Usage: sudo bash scripts/k8s/autostart.sh [on|off]
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
USER_NAME=${SUDO_USER:-$(stat -c %U "$ROOT")}
UNIT=/etc/systemd/system/mi-platform.service
if [ "${1:-on}" = off ]; then
  systemctl disable --now mi-platform.service 2>/dev/null || true; rm -f "$UNIT"; systemctl daemon-reload
  echo "Autostart off."; exit 0
fi
cat > "$UNIT" <<UNIT
[Unit]
Description=MI platform on Kubernetes (k3d on this host)
After=docker.service network-online.target
Wants=network-online.target
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
User=$USER_NAME
WorkingDirectory=$ROOT
Environment=HOME=$(getent passwd "$USER_NAME" | cut -d: -f6)
ExecStart=/usr/bin/env bash $ROOT/scripts/k8s/up.sh --boot
ExecStop=/usr/bin/env bash -c 'command -v k3d >/dev/null && k3d cluster stop \${MI_CLUSTER:-mi} || true'
TimeoutStartSec=1800

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable mi-platform.service
echo "Autostart on: the platform starts after Docker at every boot. Logs: journalctl -u mi-platform -f"
