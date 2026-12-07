#!/bin/sh
# Lab Linux host: sshd + orders-api. The platform's public key (Admin → Vault → lab-linux-ssh) arrives through the
# shared volume /lab-keys (written by the API at start-up) or the LAB_AUTHORIZED_KEY variable.
set -e
mkdir -p /home/mi-automation/.ssh
for i in $(seq 1 60); do
  if [ -n "$LAB_AUTHORIZED_KEY" ]; then echo "$LAB_AUTHORIZED_KEY" > /home/mi-automation/.ssh/authorized_keys; break; fi
  if [ -s /lab-keys/authorized_keys ]; then cp /lab-keys/authorized_keys /home/mi-automation/.ssh/authorized_keys; break; fi
  echo "waiting for the platform's lab key in /lab-keys ($i)"; sleep 2
done
chown -R mi-automation:mi-automation /home/mi-automation/.ssh
chmod 700 /home/mi-automation/.ssh; chmod 600 /home/mi-automation/.ssh/authorized_keys 2>/dev/null || true
# keep picking up a re-generated key
( while sleep 15; do [ -s /lab-keys/authorized_keys ] && ! cmp -s /lab-keys/authorized_keys /home/mi-automation/.ssh/authorized_keys \
    && cp /lab-keys/authorized_keys /home/mi-automation/.ssh/authorized_keys && chown mi-automation /home/mi-automation/.ssh/authorized_keys; done ) &
su mi-automation -s /bin/sh -c "LABSVC_BIND=0.0.0.0 /usr/local/bin/labsvc start orders-api"
exec /usr/sbin/sshd -D -e
