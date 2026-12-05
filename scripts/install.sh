#!/usr/bin/env bash
# Host prerequisites for Ubuntu 22.04/24.04: Docker Engine + Compose v2, git, make, jq, curl. Idempotent.
set -euo pipefail
log(){ printf "\033[1;34m[install]\033[0m %s\n" "$*"; }
need(){ command -v "$1" >/dev/null 2>&1; }

log "base packages"
sudo apt-get update -y
sudo apt-get install -y ca-certificates curl gnupg git git-lfs make jq openssl python3 python3-venv
git lfs install || true

if ! need docker; then
  log "Docker Engine + Compose v2"
  sudo install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  sudo usermod -aG docker "$USER" || true
  log "added $USER to the docker group: log out and back in (or run: newgrp docker)"
fi
docker compose version
log "done. Next: make preflight"
