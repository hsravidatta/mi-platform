#!/usr/bin/env bash
# Run the whole stack WITHOUT Docker (development/testing). Needs: postgres 16 (+pgvector optional), redis,
# nats-server, temporal CLI, python 3.11+. Usage: scripts/dev_native.sh start|stop|status
set -euo pipefail
cd "$(dirname "$0")/.."
RUN=$PWD/.native; mkdir -p $RUN/logs
PY=${PY:-$RUN/venv/bin/python}
start(){
  [ -x "$PY" ] || { python3 -m venv $RUN/venv; $RUN/venv/bin/pip install -q -e . ; for a in erp network security cloud; do $RUN/venv/bin/pip install -q -r agents/mi-agent-$a/requirements.txt; done; }
  set -a; [ -f .env ] && . ./.env; set +a
  export PG_DSN=${PG_DSN:-postgresql://mi:mi@localhost:5432/mi} SNOW_INSTANCE_URL=${SNOW_INSTANCE_URL:-http://localhost:8100} LITELLM_BASE_URL=${LITELLM_BASE_URL:-http://localhost:8800} OTEL_COLLECTOR_EMU=${OTEL_COLLECTOR_EMU:-http://localhost:8700/otlp}
  pgrep -x nats-server >/dev/null || nohup nats-server -js -sd $RUN/nats > $RUN/logs/nats.log 2>&1 &
  pgrep -f "temporal server start-dev" >/dev/null || nohup temporal server start-dev --ip 127.0.0.1 --db-filename $RUN/temporal.db > $RUN/logs/temporal.log 2>&1 &
  for i in $(seq 1 30); do temporal operator cluster health >/dev/null 2>&1 && break; sleep 2; done
  $PY -m mi.cli init-db
  l(){ local name=$1; shift; nohup "$@" > $RUN/logs/$name.log 2>&1 & echo $! >> $RUN/pids; }
  : > $RUN/pids
  l mock-servicenow $PY -m uvicorn mi.mocks.servicenow_app:app --port 8100
  l mock-opsramp $PY -m uvicorn mi.mocks.opsramp_app:app --port 8200
  l mock-observability $PY -m uvicorn mi.mocks.observability_app:app --port 8700
  l mock-mail $PY -m uvicorn mi.mocks.mail_app:app --port 8025
  l mock-litellm $PY -m uvicorn mi.mocks.litellm_app:app --port 8800
  l mock-graph $PY -m uvicorn mi.mocks.graph_app:app --port 8600
  l mock-awx $PY -m uvicorn mi.mocks.awx_app:app --port 8900
  l mock-rag $PY -m uvicorn mi.mocks.rag_app:app --port 8960
  l mock-confluence $PY -m uvicorn mi.mocks.confluence_app:app --port 8970
  l lab-sap $PY -m uvicorn mi.lab.sap_app:app --port 8300
  l lab-sfdc $PY -m uvicorn mi.lab.sfdc_app:app --port 8400
  l api $PY -m uvicorn mi.api.app:app --port 8000
  l worker $PY -m mi.worker
  l intake $PY -m mi.intake.router
  sleep 4
  l lab-monitor $PY -m mi.lab.monitor
  for a in erp:8501:AGENT_KEY_ERP network:8502:AGENT_KEY_NETWORK security:8503:AGENT_KEY_SECURITY cloud:8504:AGENT_KEY_CLOUD; do
    IFS=: read -r n port keyvar <<< "$a"
    (cd agents/mi-agent-$n && MI_TOOLS_URL=http://localhost:8000 MI_AGENT_KEY=${!keyvar:-} nohup $PY -m uvicorn mi_agent.server:app --port $port > $RUN/logs/agent-$n.log 2>&1 & echo $! >> $RUN/pids)
  done
  sleep 3
  { $PY -m mi.cli seed || echo "seed failed, continuing"; }; $PY -m mi.cli start-pollers
  echo "MI Cockpit: http://localhost:8000   Temporal UI: http://localhost:8233   logs: $RUN/logs/"
}
stop(){ [ -f $RUN/pids ] && { xargs -r kill < $RUN/pids 2>/dev/null || true; }; rm -f $RUN/pids; pkill -f "temporal server start-dev" || true; pkill -x nats-server || true; echo stopped; }
case "${1:-start}" in start) start;; stop) stop;; status) ls $RUN/logs; tail -n 3 $RUN/logs/*.log;; esac
