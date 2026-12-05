#!/usr/bin/env bash
# Checks the host before `make up`. Prints PASS/WARN/FAIL; exits 1 on any FAIL.
cd "$(dirname "$0")/.."
fail=0
p(){ printf "%-6s %s\n" "$1" "$2"; [ "$1" = FAIL ] && fail=1; }
command -v docker >/dev/null && p PASS "docker $(docker --version | awk '{print $3}' | tr -d ,)" || p FAIL "docker missing (run make install)"
docker compose version >/dev/null 2>&1 && p PASS "docker compose v2" || p FAIL "docker compose v2 missing"
docker info >/dev/null 2>&1 && p PASS "docker daemon reachable" || p FAIL "docker daemon not reachable (is your user in the docker group?)"
mem=$(awk '/MemTotal/ {print int($2/1024/1024)}' /proc/meminfo)
[ "$mem" -ge 14 ] && p PASS "memory ${mem} GB" || p WARN "memory ${mem} GB (16 GB+ recommended)"
disk=$(df -BG --output=avail . | tail -1 | tr -dc 0-9)
[ "$disk" -ge 20 ] && p PASS "disk ${disk} GB free" || p WARN "disk ${disk} GB free (20 GB+ recommended)"
for port in ${HTTP_PORT:-80} ${HTTPS_PORT:-443} 8000 8100 8200 8233 8300 8400 8501 8502 8503 8504 8600 8700; do
  (ss -ltn 2>/dev/null | grep -q ":$port ") && p WARN "port $port already in use" || true
done
[ -f docker/nginx/certs/mi.crt ] && p PASS "TLS certificate present" || p WARN "TLS certificate missing (make certs; make up also creates it)"
[ -f .env ] && p PASS ".env present" || p FAIL ".env missing (run make bootstrap)"
for a in erp network security cloud; do
  [ -f "agents/mi-agent-$a/Dockerfile" ] && p PASS "agent repo mi-agent-$a" || p FAIL "agent repo mi-agent-$a missing (make bootstrap)"
done
if [ -f .env ]; then
  set -a; . ./.env; set +a
  if [ "${ITSM_ADAPTER:-mock}" = pdi ]; then
    code=$(curl -s -o /dev/null -w "%{http_code}" -u "$SNOW_USER:$SNOW_PASSWORD" "$SNOW_INSTANCE_URL/api/now/table/incident?sysparm_limit=1")
    [ "$code" = 200 ] && p PASS "ServiceNow PDI reachable" || p FAIL "ServiceNow PDI returned HTTP $code"
  fi
  if [ "${LLM_MODE:-rules}" != rules ] && [ "${LLM_MODE}" != replay ]; then
    code=$(curl -s -o /dev/null -w "%{http_code}" -H "Authorization: Bearer $LITELLM_API_KEY" "$LITELLM_BASE_URL/v1/models")
    [ "$code" = 200 ] && p PASS "LiteLLM reachable" || p FAIL "LiteLLM returned HTTP $code"
  fi
fi
exit $fail
