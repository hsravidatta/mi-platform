#!/usr/bin/env bash
# Copy the data of the docker compose stack (Postgres database and the shared state volume) into the k3d install.
# Run once, after `make k8s-up`, while the compose stack is stopped (`make down`). Nothing is deleted from compose.
set -euo pipefail
cd "$(dirname "$0")/../.."
NS=${MI_NAMESPACE:-mi}
docker volume inspect mi_pgdata >/dev/null 2>&1 || { echo "No compose volume mi_pgdata: nothing to import."; exit 0; }
echo "== Dumping the compose database (temporary Postgres on its volume)"
docker rm -f mi-pg-export >/dev/null 2>&1 || true
docker run -d --name mi-pg-export -v mi_pgdata:/var/lib/postgresql/data -e POSTGRES_PASSWORD=mi pgvector/pgvector:pg16 >/dev/null
for i in $(seq 1 30); do docker exec mi-pg-export pg_isready -U mi >/dev/null 2>&1 && break; sleep 2; done
docker exec mi-pg-export pg_dump -U mi -Fc mi > /tmp/mi-compose.dump
docker rm -f mi-pg-export >/dev/null
echo "== Restoring into Kubernetes (platform paused while it loads)"
kubectl -n "$NS" scale deploy -l 'mi/tier!=data' --replicas=0 >/dev/null
kubectl -n "$NS" exec -i deploy/postgres -- pg_restore -U mi -d mi --clean --if-exists --no-owner < /tmp/mi-compose.dump || true
if docker volume inspect mi_mistate >/dev/null 2>&1; then
  echo "== Copying the state volume (runbooks Git copy, saved database settings, AWX emulator state)"
  docker run --rm -v mi_mistate:/from alpine tar -C /from -cf - . > /tmp/mi-state.tar
  kubectl -n "$NS" run mi-state-import --rm -i --restart=Never --image=alpine --overrides='{"spec":{"volumes":[{"name":"s","persistentVolumeClaim":{"claimName":"mi-state"}}],"containers":[{"name":"c","image":"alpine","stdin":true,"command":["tar","-C","/s","-xf","-"],"volumeMounts":[{"name":"s","mountPath":"/s"}]}]}}' < /tmp/mi-state.tar >/dev/null || true
fi
echo "== Starting the platform again"
helm upgrade mi deploy/helm/mi-platform -n "$NS" --reuse-values --wait --timeout 15m >/dev/null
echo "Imported. Data from compose is in Kubernetes; the compose volumes are untouched."
