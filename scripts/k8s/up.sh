#!/usr/bin/env bash
# Install or upgrade the MI platform on Kubernetes with ONE chart (deploy/helm/mi-platform).
#   dev  (detected, or MI_PROFILE=dev):  creates/starts a k3d cluster on this host, builds the images here, imports
#        them, installs ingress-nginx, then the chart with values-dev.yaml + sizing for this machine.
#   prod (EKS context, EC2 tag mi:profile=prod, or MI_PROFILE=prod): no cluster creation and no local images;
#        installs the chart with values-prod.yaml (+ values-prod.local.yaml if present) on the current context.
# Options:  --boot    (used by the systemd unit at start-up: start the cluster, no rebuild, upgrade only if needed)
#           --no-build (skip image builds)
# Environment: MI_PROFILE, MI_CLUSTER (default mi), MI_NAMESPACE (default mi), MI_PUBLIC_HOST, MI_SKIP_BUILD=1
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT=$(pwd)
CHART=deploy/helm/mi-platform
GEN=$CHART/.generated
CLUSTER=${MI_CLUSTER:-mi}
NS=${MI_NAMESPACE:-mi}
BOOT=0; BUILD=1
for a in "$@"; do case "$a" in --boot) BOOT=1; BUILD=0 ;; --no-build) BUILD=0 ;; esac; done
[ "${MI_SKIP_BUILD:-0}" = 1 ] && BUILD=0
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
die() { printf '\n\033[31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null || die "$1 is not installed: run  sudo bash scripts/k8s/install-prereqs.sh"; }
# What is not ready, and why: pod status, its last events and logs. Printed and saved to .generated/diagnose-*.txt
diagnose() {
  local f="$GEN/diagnose-$(date +%Y%m%d-%H%M%S).txt"
  {
    echo "== Pods"; kubectl -n "$NS" get pods -o wide
    for p in $(kubectl -n "$NS" get pods --no-headers 2>/dev/null | awk '{split($2,a,"/"); if ($3!="Completed" && (a[1]!=a[2] || $3!="Running")) print $1}'); do
      echo; echo "== $p: last events"; kubectl -n "$NS" describe pod "$p" | sed -n '/^Events:/,$p' | tail -12
      echo "== $p: log (last 40 lines)"; kubectl -n "$NS" logs "$p" --all-containers --tail=40 2>&1 | tail -40
      kubectl -n "$NS" logs "$p" --all-containers --previous --tail=25 2>/dev/null | sed 's/^/[before restart] /'
    done
    echo; echo "== Hook job"; kubectl -n "$NS" logs job/mi-bootstrap --tail=30 2>&1 | tail -30
    echo; echo "== Recent warnings"; kubectl -n "$NS" get events --field-selector type=Warning --sort-by=.lastTimestamp 2>/dev/null | tail -15
    echo; echo "== Node"; kubectl describe node | sed -n '/Allocated resources:/,/Events:/p'
  } 2>&1 | tee "$f"
  printf '\nSaved to %s: paste it to get help.\n' "$f"
}

need kubectl; need helm; need python3
[ -f .env ] || die ".env is missing: cp .env.example .env and fill it in (see docs/21)"
[ -f agents/mi-agent-erp/Dockerfile ] || die "the agent submodules are empty: git submodule update --init --recursive"

say "Where am I installing?"
python3 scripts/k8s/detect.py --out "$GEN"
PROFILE=$(cat "$GEN/profile")

if [ "$PROFILE" = dev ]; then
  need docker; need k3d
  docker info >/dev/null 2>&1 || die "Docker is not usable by $(whoami): log out and back in (docker group), or run newgrp docker"
  if docker ps --format '{{.Names}}' | grep -qE '^mi-(api|nginx|postgres)-'; then
    die "the docker compose stack is running and uses the same ports: run  make down  first (its data stays in the Docker volumes; see docs/21 to copy it into Kubernetes)"
  fi

  say "k3d cluster '$CLUSTER'"
  if ! k3d cluster list -o json | python3 -c "import json,sys; sys.exit(0 if any(c['name']=='$CLUSTER' for c in json.load(sys.stdin)) else 1)"; then
    for p in 80 443 8233 8600 8025; do
      if (ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null) | grep -qE "[:.]$p\s"; then die "port $p is already in use on this host: free it first"; fi
    done
    k3d cluster create "$CLUSTER" --servers 1 --agents 0 --wait --timeout 300s \
      -p "80:80@loadbalancer" -p "443:443@loadbalancer" \
      -p "8233:30823@server:0" -p "8600:30860@server:0" -p "8025:30825@server:0" \
      --k3s-arg "--disable=traefik@server:0"
  else
    k3d cluster start "$CLUSTER" >/dev/null 2>&1 || true
  fi
  kubectl config use-context "k3d-$CLUSTER" >/dev/null
  kubectl wait --for=condition=Ready node --all --timeout=180s >/dev/null

  say "Ingress controller (ingress-nginx)"
  if ! helm status ingress-nginx -n ingress-nginx >/dev/null 2>&1; then
    helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx >/dev/null 2>&1 || true
    helm repo update ingress-nginx >/dev/null
    helm upgrade --install ingress-nginx ingress-nginx/ingress-nginx -n ingress-nginx --create-namespace \
      --set controller.service.type=LoadBalancer --set controller.allowSnippetAnnotations=false --wait --timeout 10m
  fi

  if [ "$BUILD" = 1 ] || ! docker image inspect mi-core:local >/dev/null 2>&1; then
    say "Building images on this host"
    docker build -t mi-core:local .
    docker build -t mi-awx-emulator:local -f docker/awx-emulator.Dockerfile .
    docker build -t mi-temporal:local -f docker/temporal.Dockerfile .
    docker build -t mi-lab-linux:local docker/lab-linux
    for a in erp network security cloud; do docker build -t "mi-agent-$a:local" "agents/mi-agent-$a"; done
    BUILD=1
  fi
  if [ "$BUILD" = 1 ]; then
    say "Importing images into k3d"
    k3d image import -c "$CLUSTER" mi-core:local mi-awx-emulator:local mi-temporal:local mi-lab-linux:local \
      mi-agent-erp:local mi-agent-network:local mi-agent-security:local mi-agent-cloud:local
  fi
  VALUES=(-f "$CHART/values-dev.yaml" -f "$GEN/sizing.yaml")
else
  CTX=$(kubectl config current-context 2>/dev/null) || die "no kubectl context: aws eks update-kubeconfig --name <cluster> first"
  say "Production install on context $CTX"
  VALUES=(-f "$CHART/values-prod.yaml")
  [ -f "$CHART/values-prod.local.yaml" ] && VALUES+=(-f "$CHART/values-prod.local.yaml")
  grep -q '<account>' "$CHART/values-prod.yaml" && [ ! -f "$CHART/values-prod.local.yaml" ] && \
    die "fill in $CHART/values-prod.local.yaml first (image registry, host name, external services): see docs/21"
  if [ "$BOOT" = 0 ] && [ "${MI_YES:-0}" != 1 ]; then
    read -r -p "Install/upgrade the MI platform on $CTX (namespace $NS)? [y/N] " ok
    [ "$ok" = y ] || [ "$ok" = Y ] || die "stopped"
  fi
fi

say "Namespace, settings and TLS"
kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
python3 scripts/k8s/env2secret.py .env mi-env | kubectl -n "$NS" apply -f - >/dev/null
# A certificate installed with `make k8s-cert` (label mi/cert-source=custom) is never replaced. Otherwise, in dev, the
# self-signed one is (re)written so the Cockpit has HTTPS from the first start.
CERT_SOURCE=$(kubectl -n "$NS" get secret mi-tls -o jsonpath='{.metadata.labels.mi/cert-source}' 2>/dev/null || true)
if [ "$CERT_SOURCE" = custom ]; then
  echo "TLS: keeping your certificate (installed with make k8s-cert)"
elif [ "$PROFILE" = dev ]; then
  bash scripts/gen_cert.sh >/dev/null 2>&1 || true
  if [ -f docker/nginx/certs/mi.crt ]; then
    kubectl -n "$NS" create secret tls mi-tls --cert=docker/nginx/certs/mi.crt --key=docker/nginx/certs/mi.key \
      --dry-run=client -o yaml | kubectl label --local -f - mi/cert-source=self-signed -o yaml | kubectl apply -f - >/dev/null
  fi
fi
echo "secret mi-env (from .env) and TLS ready in namespace $NS"

say "Checking the chart"
helm lint "$CHART" "${VALUES[@]}" >/dev/null || helm lint "$CHART" "${VALUES[@]}"
if command -v kubeconform >/dev/null; then
  helm template mi "$CHART" -n "$NS" "${VALUES[@]}" | kubeconform -strict -summary -ignore-missing-schemas -
fi

if [ "$BOOT" = 1 ] && helm status mi -n "$NS" >/dev/null 2>&1; then
  say "Already installed: waiting for it to be ready (make k8s-up applies changes)"
  kubectl -n "$NS" rollout status deploy --timeout=10m >/dev/null || true
else
  # a first install that failed leaves a release Helm will not upgrade: remove it (volumes are kept)
  st=$(helm status mi -n "$NS" -o json 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['status'])" 2>/dev/null || true)
  if [ -n "$st" ] && [ "$st" != deployed ] && ! helm history mi -n "$NS" -o json | python3 -c "import json,sys; sys.exit(0 if any(r['status'] in ('deployed','superseded') for r in json.load(sys.stdin)) else 1)"; then
    say "Removing the earlier install that did not finish ($st); data volumes are kept"
    helm uninstall mi -n "$NS" --wait >/dev/null 2>&1 || helm uninstall mi -n "$NS" --no-hooks >/dev/null 2>&1 || true
  fi
  say "Installing / upgrading (first time: several minutes; progress: kubectl -n $NS get pods -w)"
  if ! helm upgrade --install mi "$CHART" -n "$NS" "${VALUES[@]}" --wait --timeout "${MI_WAIT:-25m}"; then
    diagnose
    die "the install did not finish in ${MI_WAIT:-25m}: the pods above that are not Running/Ready say why. Fix, then run make k8s-up again"
  fi
fi
if [ "$PROFILE" = dev ] && [ "$BUILD" = 1 ]; then          # same :local tag, new image: restart to pick it up
  kubectl -n "$NS" rollout restart deploy -l 'mi/tier!=data' >/dev/null
  kubectl -n "$NS" rollout status deploy --timeout=10m >/dev/null
fi

say "Smoke test"
HOST=$(python3 -c "import json;print(json.load(open('$GEN/detected.json'))['public_host'])")
ok=0
for i in $(seq 1 30); do
  if curl -fsSk "https://localhost/readyz" -H "Host: ${HOST}" >/dev/null 2>&1 || kubectl -n "$NS" exec deploy/api -- python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/readyz',timeout=5)" >/dev/null 2>&1; then ok=1; break; fi
  sleep 5
done
kubectl -n "$NS" get pods -o wide | sed -n '1,40p'
[ "$ok" = 1 ] || { diagnose; die "the Cockpit is not ready yet (see above)"; }
printf '\n\033[32mMI platform is up (%s).\033[0m  Cockpit: https://%s/\n' "$PROFILE" "$HOST"
[ "$PROFILE" = dev ] && echo "Temporal UI: http://$HOST:8233 · sign-in emulator: http://$HOST:8600 · mailbox: http://$HOST:8025"
