# AWX emulator with ansible-runner, so it can run the real playbooks on real lab hosts (SSH and WinRM).
FROM mi-core:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client sshpass && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "ansible-core>=2.16" "ansible-runner>=2.4" "pywinrm>=0.4" \
 && ansible-galaxy collection install ansible.windows
COPY automation /app/automation
ENV AWX_PLAYBOOK_DIR=/app/automation/playbooks
