#!/bin/sh
# Installs the Ansible collections the AWX emulator's playbooks need (ansible.windows for win_*.yml).
# Ansible Galaxy is sometimes down (HTTP 5xx): try it 3 times, then install from the collection's GitHub repository.
# If both fail the build still finishes with a warning, because only the Windows playbooks need it (Linux and SAP
# playbooks don't); set REQUIRE_WINDOWS_COLLECTION=1 to fail the build instead.
set -u
COLL=ansible.windows
GIT=git+https://github.com/ansible-collections/ansible.windows.git
for i in 1 2 3; do
  if ansible-galaxy collection install "$COLL" --timeout 30; then exit 0; fi
  echo "Ansible Galaxy attempt $i for $COLL failed; retrying in $((i * 10)) s" >&2
  sleep $((i * 10))
done
echo "Ansible Galaxy unavailable: installing $COLL from GitHub" >&2
if ansible-galaxy collection install "$GIT"; then exit 0; fi
if [ "${REQUIRE_WINDOWS_COLLECTION:-0}" = "1" ]; then
  echo "ERROR: $COLL could not be installed from Galaxy or GitHub" >&2
  exit 1
fi
echo "WARNING: $COLL is not installed (Galaxy and GitHub unreachable). Windows playbooks (win_*.yml) will fail" >&2
echo "         until you rebuild: docker compose build --no-cache mock-awx. Linux and SAP playbooks are not affected." >&2
exit 0
