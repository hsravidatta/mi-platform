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
.PHONY: help install bootstrap preflight users certs up status demo reset break-sap chaos-worker logs down clean test native-up native-down models k8s-prereqs k8s-up k8s-deploy k8s-status k8s-diagnose k8s-logs k8s-stop k8s-start k8s-delete k8s-autostart k8s-import-compose k8s-cert k8s-push

# ---------------------------------------------------------------- Kubernetes (one chart for dev and production: docs/21)
k8s-prereqs:     ## install Docker, kubectl, Helm, k3d on this Linux host (sudo)
	sudo bash scripts/k8s/install-prereqs.sh
k8s-up:          ## detect dev/prod, size for this machine, create k3d (dev), build, install or upgrade
	bash scripts/k8s/up.sh
k8s-deploy:      ## after a code change (dev): rebuild the images and roll them out
	bash scripts/k8s/up.sh
k8s-status:      ## pods, services and readiness
	kubectl -n $${MI_NAMESPACE:-mi} get pods,svc,ingress; curl -sk https://localhost/readyz; echo
k8s-diagnose:    ## what is not ready and why (pods, events, logs), saved to deploy/helm/mi-platform/.generated/
	bash -c 'source <(sed -n "/^diagnose()/,/^}/p" scripts/k8s/up.sh); NS=$${MI_NAMESPACE:-mi}; GEN=deploy/helm/mi-platform/.generated; mkdir -p $$GEN; say(){ :; }; diagnose'
k8s-logs:        ## follow the API log (S=worker for another service)
	kubectl -n $${MI_NAMESPACE:-mi} logs deploy/$${S:-api} -f --tail=100
k8s-stop:        ## stop the k3d cluster (data kept)
	k3d cluster stop $${MI_CLUSTER:-mi}
k8s-start:       ## start it again
	k3d cluster start $${MI_CLUSTER:-mi} && bash scripts/k8s/up.sh --boot
k8s-delete:      ## delete the k3d cluster AND its data
	k3d cluster delete $${MI_CLUSTER:-mi}
k8s-autostart:   ## start the platform at every boot (systemd); OFF=1 to remove
	sudo bash scripts/k8s/autostart.sh $(if $(OFF),off,on)
k8s-import-compose: ## copy the docker compose database and state into the k3d install
	STATE_ONLY=$(STATE_ONLY) bash scripts/k8s/import-compose-data.sh
k8s-cert:        ## install your TLS certificate: make k8s-cert CERT=mi.crt KEY=mi.key [CHAIN=ca.crt] [HOST=mi.example.com]
	CERT="$(CERT)" KEY="$(KEY)" CHAIN="$(CHAIN)" HOST="$(HOST)" bash scripts/k8s/install-cert.sh
k8s-push:        ## production: build and push images to MI_REGISTRY (e.g. ECR)
	bash scripts/k8s/push.sh
