# mi-core image: one image, many services (api, worker, intake, emulators, lab). Command set per service in compose.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# git: runbooks from a separate repository (Admin → Connections → Runbooks in Git)
RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY mi ./mi
RUN pip install .
COPY knowledge ./knowledge
COPY config ./config
COPY recordings ./recordings
ENV KNOWLEDGE_DIR=/app/knowledge ACCESS_FILE=/app/config/access.yaml
EXPOSE 8000
CMD ["uvicorn", "mi.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
