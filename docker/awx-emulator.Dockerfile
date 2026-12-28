# AWX emulator with ansible-runner, so it can run the real playbooks on real lab hosts (SSH and WinRM).
FROM mi-core:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client sshpass && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "ansible-core>=2.16" "ansible-runner>=2.4" "pywinrm>=0.4"
# ansible.windows: Galaxy with retries, then GitHub (Galaxy outages no longer break `make up`)
ARG REQUIRE_WINDOWS_COLLECTION=0
COPY docker/install-ansible-collections.sh /tmp/install-ansible-collections.sh
RUN REQUIRE_WINDOWS_COLLECTION=$REQUIRE_WINDOWS_COLLECTION sh /tmp/install-ansible-collections.sh
COPY automation /app/automation
ENV AWX_PLAYBOOK_DIR=/app/automation/playbooks
