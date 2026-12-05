#!/usr/bin/env bash
# Reset and run the hero scenario S3 from the command line (the MI Cockpit has the same buttons).
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose exec -T api mi reset
docker compose exec -T api mi scenario run S3 &
echo "Scenario S3 running. Open http://localhost:8000 (MI Cockpit) and http://localhost:8233 (Temporal UI)."
wait
