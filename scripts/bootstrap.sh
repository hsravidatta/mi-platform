#!/usr/bin/env bash
# First-run setup: fetch LOB agent repos (submodules), create .env with generated secrets. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")/.."
log(){ printf "\033[1;34m[bootstrap]\033[0m %s\n" "$*"; }
gen(){ openssl rand -hex 16; }

log "LOB agent repositories (git submodules)"
git submodule update --init --recursive || log "WARNING: submodules not fetched; see README section 'LOB agent repos'"
for a in erp network security cloud; do
  [ -f "agents/mi-agent-$a/Dockerfile" ] || { echo "missing agents/mi-agent-$a"; exit 1; }
done

if [ ! -f .env ]; then
  log "creating .env with generated secrets"
  cp .env.example .env
  pw=$(gen | cut -c1-12)
  sed -i "s#<generated>:mim_manager#${pw}:mim_manager#; s#<generated>:lob_engineer#${pw}:lob_engineer#; s#<generated>:elt_viewer#${pw}:elt_viewer#" .env
  for k in SESSION_SECRET LAB_OPS_TOKEN A2A_API_KEY AGENT_KEY_ERP AGENT_KEY_NETWORK AGENT_KEY_SECURITY AGENT_KEY_CLOUD; do
    sed -i "s#^$k=<generated>#$k=$(gen)#" .env
  done
  . ./.env
  sed -i "s#^AGENT_KEYS=.*#AGENT_KEYS=agent-erp:${AGENT_KEY_ERP},agent-network:${AGENT_KEY_NETWORK},agent-security:${AGENT_KEY_SECURITY},agent-cloud:${AGENT_KEY_CLOUD}#" .env
  log "MI Cockpit demo password for priya.nair / arjun.mehta / maria.rossi: ${pw}  (also in .env COCKPIT_USERS)"
else
  log ".env exists: left unchanged"
fi
log "self-signed TLS certificate for nginx"
bash scripts/gen_cert.sh
host=$(hostname -f 2>/dev/null || hostname)
if grep -qE '^PUBLIC_BASE_URL=(http://localhost:8000|https://localhost)' .env; then
  sed -i -E "s#^PUBLIC_BASE_URL=[^ ]*#PUBLIC_BASE_URL=https://${host}#" .env
  log "PUBLIC_BASE_URL=https://${host}"
fi
log "done. Next: make up"
