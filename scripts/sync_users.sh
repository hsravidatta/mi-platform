#!/usr/bin/env bash
# Add every local user from config/access.yaml that is missing in .env COCKPIT_USERS, with the existing demo password
# (or the password given as $1). Roles come from access.yaml at sign-in, so the role written here is informational.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "no .env: run make bootstrap first"; exit 1; }
python3 - "${1:-}" <<'PY'
import re, sys, pathlib
env = pathlib.Path(".env"); text = env.read_text()
m = re.search(r"^COCKPIT_USERS=(.*)$", text, re.M)
cur = [x for x in (m.group(1).strip().strip('"').split(",") if m else []) if x.count(":") == 2]
have = {x.split(":")[0] for x in cur}
pw = sys.argv[1] or (cur[0].split(":")[1] if cur else None)
if not pw:
    sys.exit("no existing password found; pass one: scripts/sync_users.sh <password>")
users = []
for line in pathlib.Path("config/access.yaml").read_text().splitlines():
    lm = re.search(r"login:\s*([\w.\-]+).*role:\s*(\w+)", line)
    if lm and not line.lstrip().startswith("#"):
        users.append(lm.groups())
added = [f"{l}:{pw}:{r}" for l, r in users if l not in have]
new = ",".join(cur + added)
text = re.sub(r"^COCKPIT_USERS=.*$", f"COCKPIT_USERS={new}", text, flags=re.M) if m else text + f"\nCOCKPIT_USERS={new}\n"
env.write_text(text)
print(f"added {len(added)} user(s): {', '.join(a.split(':')[0] for a in added) or 'none'} (same demo password as the others)")
PY
echo "Restart the API to load them: docker compose up -d api   (native: make native-down && make native-up)"
