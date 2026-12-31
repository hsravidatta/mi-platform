#!/usr/bin/env bash
# Copy the data of the docker compose stack (Postgres database and the shared state volume) into the k3d install.
# Run after `make k8s-up`, while the compose stack is stopped (`make down`). Nothing is deleted from compose.
# The Kubernetes database is REPLACED by the compose one (the demo data it started with goes).
# It prints users and incidents before and after, and stops with an error if they do not match.
set -euo pipefail
cd "$(dirname "$0")/../.."
NS=${MI_NAMESPACE:-mi}
TMP=${TMPDIR:-/tmp}
die() { echo "ERROR: $*" >&2; exit 1; }
COUNTS="SELECT (SELECT count(*) FROM mi_user) AS users, (SELECT count(*) FROM mi_incident WHERE NOT historical) AS incidents, (SELECT count(*) FROM mi_incident) AS all_incidents"

copy_state() {   # tar the compose volume and unpack it into the mi-state PVC through a helper pod
  docker run --rm -v mi_mistate:/from alpine tar -C /from -cf - . > "$TMP/mi-state.tar" || { echo "   could not read mi_mistate"; return 1; }
  kubectl -n "$NS" delete pod mi-state-import --ignore-not-found --wait >/dev/null
  kubectl -n "$NS" apply -f - >/dev/null <<'YAML'
apiVersion: v1
kind: Pod
metadata: {name: mi-state-import}
spec:
  restartPolicy: Never
  containers:
    - name: c
      image: alpine
      command: ["sleep", "900"]
      volumeMounts: [{name: s, mountPath: /s}]
  volumes:
    - {name: s, persistentVolumeClaim: {claimName: mi-state}}
YAML
  if ! kubectl -n "$NS" wait --for=condition=Ready pod/mi-state-import --timeout=180s >/dev/null; then
    kubectl -n "$NS" describe pod mi-state-import | sed -n '/^Events:/,$p' | tail -6
    kubectl -n "$NS" delete pod mi-state-import --ignore-not-found >/dev/null; return 1
  fi
  local rc=0
  kubectl -n "$NS" exec -i mi-state-import -- tar -C /s -xf - < "$TMP/mi-state.tar" || rc=1
  [ $rc = 0 ] && echo "   copied: $(kubectl -n "$NS" exec mi-state-import -- sh -c 'ls -1 /s | tr "\n" " "')"
  kubectl -n "$NS" delete pod mi-state-import --ignore-not-found >/dev/null
  return $rc
}

if [ "${STATE_ONLY:-}" = 1 ]; then   # copy the state volume only (database untouched); the platform restarts after
  docker volume inspect mi_mistate >/dev/null 2>&1 || die "no docker volume mi_mistate on this machine"
  kubectl -n "$NS" scale deploy -l 'mi/tier!=data' --replicas=0 >/dev/null
  kubectl -n "$NS" wait --for=delete pod -l 'mi/tier!=data' --timeout=180s >/dev/null 2>&1 || true
  ok=1; copy_state || ok=0
  helm upgrade mi deploy/helm/mi-platform -n "$NS" --reuse-values --wait --timeout 20m >/dev/null || die "the platform did not come back: run 'make k8s-diagnose'"
  [ $ok = 1 ] || die "the state volume was not copied (see above)"
  echo "State copied. The database was not touched."; exit 0
fi

docker volume inspect mi_pgdata >/dev/null 2>&1 || die "no docker volume mi_pgdata on this machine: nothing to import (docker volume ls | grep mi_)"
if docker ps --format '{{.Names}}' | grep -qx 'mi-postgres-1'; then die "the compose stack is still running: run 'make down' first"; fi
kubectl -n "$NS" get deploy/postgres >/dev/null 2>&1 || die "no Kubernetes install in namespace $NS: run 'make k8s-up' first"

echo "== 1/5 Reading the compose database (temporary Postgres on its volume)"
docker rm -f mi-pg-export >/dev/null 2>&1 || true
docker run -d --name mi-pg-export -v mi_pgdata:/var/lib/postgresql/data -e POSTGRES_PASSWORD=mi pgvector/pgvector:pg16 >/dev/null
trap 'docker rm -f mi-pg-export >/dev/null 2>&1 || true' EXIT
for i in $(seq 1 60); do docker exec mi-pg-export psql -U mi -d mi -c 'SELECT 1' >/dev/null 2>&1 && break; sleep 2; done
docker exec mi-pg-export psql -U mi -d mi -c 'SELECT 1' >/dev/null 2>&1 || { docker logs --tail 20 mi-pg-export; die "the compose database did not start"; }
echo "   compose:    $(docker exec mi-pg-export psql -U mi -d mi -tAF ' | ' -c "$COUNTS" | sed 's/^/users | incidents | incl. history = /')"
WANT=$(docker exec mi-pg-export psql -U mi -d mi -tA -c "SELECT (SELECT count(*) FROM mi_user)||'/'||(SELECT count(*) FROM mi_incident)" || echo "?")
docker exec mi-pg-export pg_dump -U mi -Fc mi > "$TMP/mi-compose.dump"
docker rm -f mi-pg-export >/dev/null; trap - EXIT
echo "   dump: $(du -h "$TMP/mi-compose.dump" | cut -f1)"

echo "== 2/5 Pausing the platform (every service except the data stores)"
kubectl -n "$NS" scale deploy -l 'mi/tier!=data' --replicas=0 >/dev/null
kubectl -n "$NS" wait --for=delete pod -l 'mi/tier!=data' --timeout=180s >/dev/null 2>&1 || true

echo "== 3/5 Replacing the Kubernetes database with the compose one"
PG="kubectl -n $NS exec -i deploy/postgres --"
$PG psql -U mi -d postgres -v ON_ERROR_STOP=1 -q \
  -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='mi' AND pid<>pg_backend_pid()" \
  -c "DROP DATABASE IF EXISTS mi" -c "CREATE DATABASE mi OWNER mi" >/dev/null
$PG pg_restore -U mi -d mi --no-owner < "$TMP/mi-compose.dump" 2> "$TMP/mi-restore.log" || true
grep -i "error" "$TMP/mi-restore.log" | grep -v "errors ignored" | head -5 | sed 's/^/   restore: /' || true
GOT=$($PG psql -U mi -d mi -tA -c "SELECT (SELECT count(*) FROM mi_user)||'/'||(SELECT count(*) FROM mi_incident)" 2>/dev/null || echo "?")
echo "   kubernetes: users/incidents = $GOT (compose had $WANT)"

if docker volume inspect mi_mistate >/dev/null 2>&1; then
  echo "== 4/5 Copying the state volume (runbooks Git copy, saved database settings, AWX emulator state)"
  copy_state || echo "   WARNING: the state volume was not copied (see above). Retry it alone: make k8s-import-compose STATE_ONLY=1"
else
  echo "== 4/5 No compose state volume (mi_mistate): skipped"
fi

echo "== 5/5 Starting the platform again"
helm upgrade mi deploy/helm/mi-platform -n "$NS" --reuse-values --wait --timeout 20m >/dev/null \
  || die "the platform did not come back: run 'make k8s-diagnose'. The data is already imported."
[ "$GOT" = "$WANT" ] || die "the counts do not match (kubernetes $GOT, compose $WANT): see $TMP/mi-restore.log"
echo "Imported: $GOT users/incidents. Sign in with your compose accounts. The compose volumes are untouched."
