#!/usr/bin/env bash
# Install what `make k8s-up` needs on a Linux host (EC2): Docker, kubectl, Helm, k3d, kubeconform, git, make,
# python3, openssl. Ubuntu 22.04/24.04 and Amazon Linux 2023; x86_64 and arm64 (Graviton). Safe to run again.
# Usage: sudo bash scripts/k8s/install-prereqs.sh      (then log out and back in once, for the docker group)
set -euo pipefail

K3D_VERSION=${K3D_VERSION:-v5.8.3}
KUBECONFORM_VERSION=${KUBECONFORM_VERSION:-v0.6.7}
[ "$(id -u)" = 0 ] || { echo "Run with sudo: sudo bash $0"; exit 1; }
TARGET_USER=${SUDO_USER:-$(logname 2>/dev/null || echo root)}
case "$(uname -m)" in x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) echo "unsupported CPU $(uname -m)"; exit 1 ;; esac
. /etc/os-release
say() { printf '\n== %s\n' "$*"; }

say "System packages ($PRETTY_NAME, $ARCH)"
case "$ID" in
  ubuntu|debian)
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y ca-certificates curl git make python3 openssl jq
    command -v docker >/dev/null || apt-get install -y docker.io
    ;;
  amzn)
    dnf install -y --allowerasing curl git make python3 openssl jq tar gzip
    command -v docker >/dev/null || dnf install -y docker
    ;;
  *) echo "This script knows Ubuntu, Debian and Amazon Linux. On $ID install Docker, kubectl, Helm and k3d by hand."; exit 1 ;;
esac

say "Docker"
systemctl enable --now docker
usermod -aG docker "$TARGET_USER" || true
docker version --format 'Docker {{.Server.Version}}'

say "kubectl"
if ! command -v kubectl >/dev/null; then
  KV=$(curl -fsSL https://dl.k8s.io/release/stable.txt)
  curl -fsSL -o /usr/local/bin/kubectl "https://dl.k8s.io/release/${KV}/bin/linux/${ARCH}/kubectl"
  chmod +x /usr/local/bin/kubectl
fi
kubectl version --client | head -1

say "Helm"
if ! command -v helm >/dev/null; then
  curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash
fi
helm version --short

say "k3d"
if ! command -v k3d >/dev/null; then
  curl -fsSL https://raw.githubusercontent.com/k3d-io/k3d/main/install.sh | TAG="$K3D_VERSION" bash
fi
k3d version | head -1

say "kubeconform (checks the rendered chart before installing)"
if ! command -v kubeconform >/dev/null; then
  curl -fsSL "https://github.com/yannh/kubeconform/releases/download/${KUBECONFORM_VERSION}/kubeconform-linux-${ARCH}.tar.gz" \
    | tar -xz -C /usr/local/bin kubeconform
fi
kubeconform -v

say "Kernel settings for Kubernetes (file watches)"
cat > /etc/sysctl.d/90-mi-k8s.conf <<'EOF'
fs.inotify.max_user_watches = 524288
fs.inotify.max_user_instances = 512
EOF
sysctl --system >/dev/null

say "Done"
echo "Log out and back in once (or run: newgrp docker) so $TARGET_USER can use Docker without sudo."
echo "Then, in the repository folder:  make k8s-up"
