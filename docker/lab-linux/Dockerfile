# Lab Linux host for remediation demos (scenario S4): a real SSH target AWX can manage.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server python3 sudo curl procps \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -s /bin/bash mi-automation \
 && echo "mi-automation ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/mi-automation \
 && mkdir -p /run/sshd /opt/lab \
 && sed -i 's/^#\?PasswordAuthentication .*/PasswordAuthentication no/; s/^#\?PermitRootLogin .*/PermitRootLogin no/' /etc/ssh/sshd_config
COPY orders_api.py /opt/lab/orders_api.py
COPY labsvc /usr/local/bin/labsvc
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /usr/local/bin/labsvc /entrypoint.sh \
 && printf "LABSVC_BIND=0.0.0.0\nLABSVC_DIR=/tmp/labsvc\n" > /etc/labsvc.conf
ENV LABSVC_DIR=/tmp/labsvc
EXPOSE 22 8080
HEALTHCHECK --interval=15s CMD pgrep sshd >/dev/null || exit 1
ENTRYPOINT ["/entrypoint.sh"]
