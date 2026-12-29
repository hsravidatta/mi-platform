# Temporal dev server built from the official CLI release (single binary; SQLite persistence in /data).
FROM debian:bookworm-slim
ARG TARGETARCH
ARG TEMPORAL_CLI_VERSION=1.6.1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/* \
 && curl -fsSL -o /tmp/t.tgz "https://github.com/temporalio/cli/releases/download/v${TEMPORAL_CLI_VERSION}/temporal_cli_${TEMPORAL_CLI_VERSION}_linux_${TARGETARCH:-amd64}.tar.gz" \
 && tar -xzf /tmp/t.tgz -C /usr/local/bin temporal && rm /tmp/t.tgz && mkdir -p /data
EXPOSE 7233 8233
HEALTHCHECK --interval=5s --timeout=3s --retries=30 CMD temporal operator cluster health --address 127.0.0.1:7233 || exit 1
ENTRYPOINT ["temporal", "server", "start-dev", "--ip", "0.0.0.0", "--ui-ip", "0.0.0.0", "--db-filename", "/data/temporal.db", "--namespace", "default"]
