#!/usr/bin/env bash
# Build the images and push them to a registry for production, e.g. Amazon ECR:
#   MI_REGISTRY=123456789012.dkr.ecr.eu-west-1.amazonaws.com MI_TAG=$(git rev-parse --short HEAD) make k8s-push
# Log in first: aws ecr get-login-password | docker login --username AWS --password-stdin $MI_REGISTRY
# (ECR: create the repositories mi-core, mi-agent-erp, mi-agent-network, mi-agent-security, mi-agent-cloud once.)
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${MI_REGISTRY:?set MI_REGISTRY to your registry, without a trailing slash}"
TAG=${MI_TAG:-$(git rev-parse --short HEAD)}
docker build -t mi-core:local .
for a in erp network security cloud; do docker build -t "mi-agent-$a:local" "agents/mi-agent-$a"; done
for img in mi-core mi-agent-erp mi-agent-network mi-agent-security mi-agent-cloud; do
  docker tag "$img:local" "$MI_REGISTRY/$img:$TAG"
  docker push "$MI_REGISTRY/$img:$TAG"
done
echo "Pushed tag $TAG. In values-prod.local.yaml: global.imageRegistry: \"$MI_REGISTRY/\" and global.imageTag: \"$TAG\""
