#!/bin/sh
# Lab Linux host: sshd + orders-api. The platform's public key (Admin → Vault → lab-linux-ssh) arrives through the
# shared volume /lab-keys (written by the API at start-up) or the LAB_AUTHORIZED_KEY variable.
# sshd starts at once and the key is picked up whenever it arrives (checked every 5 s), so the host is up in seconds
# even when it starts before the API: on Kubernetes a host waiting for its key was restarted by the liveness check.
set -e
mkdir -p /home/mi-automation/.ssh
chown mi-automation:mi-automation /home/mi-automation/.ssh
chmod 700 /home/mi-automation/.ssh

install_key() {   # $1 = file with the key; copies it only when it changed
  [ -s "$1" ] || return 1
  cmp -s "$1" /home/mi-automation/.ssh/authorized_keys 2>/dev/null && return 0
  cp "$1" /home/mi-automation/.ssh/authorized_keys
  chown mi-automation:mi-automation /home/mi-automation/.ssh/authorized_keys
  chmod 600 /home/mi-automation/.ssh/authorized_keys
  echo "lab key installed"
}

if [ -n "$LAB_AUTHORIZED_KEY" ]; then
  printf '%s\n' "$LAB_AUTHORIZED_KEY" > /tmp/lab_key && install_key /tmp/lab_key
else
  install_key /lab-keys/authorized_keys || echo "no lab key yet in /lab-keys: SSH logins work once the platform writes it"
  ( while sleep 5; do install_key /lab-keys/authorized_keys >/dev/null 2>&1 || true; done ) &
fi

su mi-automation -s /bin/sh -c "LABSVC_BIND=0.0.0.0 /usr/local/bin/labsvc start orders-api" || echo "orders-api did not start (see above)"
exec /usr/sbin/sshd -D -e
