# MI platform: run `make help`
SHELL := /bin/bash
.DEFAULT_GOAL := help

help:            ## show targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install:         ## step 1: install Docker, git, make on Ubuntu
	bash scripts/install.sh
bootstrap:       ## step 2: fetch LOB agent repos, create .env with secrets
	bash scripts/bootstrap.sh
preflight:       ## step 3: check the host
	bash scripts/preflight.sh
users:           ## add new users from config/access.yaml to .env (same demo password)
	bash scripts/sync_users.sh
certs:           ## self-signed TLS cert for nginx (FORCE=1 to regenerate, NAMES="host ip" to add SANs)
	bash scripts/gen_cert.sh $(if $(FORCE),--force) $(NAMES)
	-docker compose ps -q nginx >/dev/null 2>&1 && docker compose exec -T nginx nginx -s reload 2>/dev/null || true
up:              ## step 4: build and start everything (seed + pollers run once)
	bash scripts/gen_cert.sh
	docker compose up -d --build
	@echo "MI Cockpit https://$$(hostname -f 2>/dev/null || hostname) (self-signed) · local http://localhost:8000 · Temporal UI http://localhost:8233"
status:          ## show containers and lab health
	docker compose ps
	docker compose exec -T api labctl status || true
demo:            ## step 5: reset and run hero scenario S3 (or use the Cockpit button)
	bash scripts/demo.sh
reset:           ## reset demo state
	docker compose exec -T api mi reset
break-sap:       ## inject the SAP billing-job fault by hand
	docker compose exec -T api labctl break sap
chaos-worker:    ## kill one worker; Temporal resumes the work on the other
	docker kill $$(docker compose ps -q worker | head -1)
logs:            ## follow logs (SVC=worker to filter)
	docker compose logs -f $(SVC)
down:            ## stop everything (keeps data)
	docker compose down
clean:           ## stop and delete all data volumes
	docker compose down -v
test:            ## unit tests (platform + agents) in a local venv
	python3 -m venv .venv && .venv/bin/pip install -q -e '.[dev]' && .venv/bin/pytest -q
	for a in erp network security cloud; do (cd agents/mi-agent-$$a && ../../.venv/bin/pip install -q -r requirements.txt && ../../.venv/bin/pytest -q); done
native-up:       ## run without Docker (needs postgres, redis, nats-server, temporal CLI)
	bash scripts/dev_native.sh start
native-down:     ## stop the native run
	bash scripts/dev_native.sh stop
models:          ## milestone 2: pull pinned local models
	bash scripts/models_pull.sh
.PHONY: help install bootstrap preflight users certs up status demo reset break-sap chaos-worker logs down clean test native-up native-down models
