# 21 · Kubernetes: one deployment for dev and production, and installing on EC2

The platform installs on Kubernetes with **one Helm chart** (`deploy/helm/mi-platform`) everywhere:

| | Dev / lab (this guide) | Production |
|---|---|---|
| Cluster | **k3d** (k3s in Docker) on one Linux host, e.g. an EC2 instance | EKS (several nodes, several availability zones) |
| Values | `values-dev.yaml` + sizing worked out for the machine | `values-prod.yaml` + your `values-prod.local.yaml` |
| Data services | Postgres, Redis, NATS, Temporal in the cluster | RDS (+ RDS Proxy), ElastiCache, NATS chart, Temporal (chart or Cloud) |
| Emulators, lab hosts, demo data | on | off |
| Images | built on the host, imported into k3d | pushed to ECR (`make k8s-push`) |

One command does both: `make k8s-up` works out **where** it is installing and **how big** the machine is, then
creates what is missing and installs or upgrades. k3d on one machine is for development and testing: if the
machine stops, everything stops. Production high availability comes from EKS and managed databases, with the same
chart.

## How `make k8s-up` decides (scripts/k8s/detect.py)

**Dev or prod**, first match wins:

1. `MI_PROFILE=dev` or `MI_PROFILE=prod` (in the environment or in `.env`);
2. the EC2 instance tag `mi:profile` (`dev` or `prod`), when "Allow tags in instance metadata" is on;
3. the current `kubectl` context: an **EKS** cluster → prod; a **k3d** cluster, or no cluster yet → dev (a k3d
   cluster is created);
4. any other cluster: it stops and asks you to set `MI_PROFILE`, so a production cluster is never treated as a lab
   by guesswork. A prod install also asks you to confirm (or set `MI_YES=1`).

**Size (dev)**, from this machine's CPUs and memory:

| Tier | Machine | API workers | Worker replicas | Postgres connections |
|---|---|---|---|---|
| small | < 4 CPU or < 14 GB | 1 | 1 | 150 |
| medium | ≥ 4 CPU and ≥ 14 GB (e.g. m6i.xlarge) | 2 | 2 | 300 |
| large | ≥ 8 CPU and ≥ 30 GB (e.g. m6i.2xlarge) | 4 | 3 | 400 |

It also reads the instance's public DNS name from EC2 metadata, so the Cockpit address, the Teams/Entra sign-in
emulator and `PUBLIC_BASE_URL` point at the instance. Set `MI_PUBLIC_HOST` in `.env` to use your own DNS name.
The result is in `deploy/helm/mi-platform/.generated/` (`detected.json`, `sizing.yaml`).

## Install on an EC2 instance: step by step

### 1. Launch the instance (AWS console → EC2 → Launch instance)

- **Image**: Ubuntu Server 24.04 LTS (x86 or Arm/Graviton). Amazon Linux 2023 works too.
- **Type**: `m6i.xlarge` (4 vCPU, 16 GB) recommended; `t3.large` (2 vCPU, 8 GB) is the minimum and runs the
  "small" size; `m7g.xlarge` if you prefer Graviton.
- **Storage**: 60 GB gp3 (images and data need about 25 GB).
- **Key pair**: create or pick one; you need the `.pem` file to log in.
- **Security group** (inbound):

  | Port | From | For |
  |---|---|---|
  | 22 | your IP only | SSH |
  | 443 (and 80) | your network | MI Cockpit |
  | 8600, 8025, 8233 | your IP only (optional) | lab sign-in emulator, mailbox, Temporal UI |

- Optional: **Advanced details → Metadata accessible: enabled, Allow tags in metadata: enable**, and add the tag
  `mi:profile` = `dev`, so the instance says what it is for.

### 2. Log in

```bash
chmod 400 my-key.pem
ssh -i my-key.pem ubuntu@<instance public DNS>       # Amazon Linux: ec2-user@…
```

### 3. Get the code (with the agent submodules)

```bash
git clone --recurse-submodules https://github.com/hsravidatta/mi-platform.git
cd mi-platform
```

The repositories are private: when git asks, use your GitHub user name and a **personal access token** (GitHub →
Settings → Developer settings → Personal access tokens, scope `repo`) as the password. Already have a copy?
`git pull --recurse-submodules && git submodule update --init --recursive`.

### 4. Install the tools (once)

```bash
sudo bash scripts/k8s/install-prereqs.sh
exit                                                  # log out and back in, so you can use Docker without sudo
ssh -i my-key.pem ubuntu@<instance public DNS>
cd mi-platform
docker ps                                             # works without sudo now
```

This installs Docker, kubectl, Helm, k3d and kubeconform, and raises the file-watch limits Kubernetes needs.

### 5. Settings

```bash
cp .env.example .env          # first time; keep your existing .env if you used docker compose
nano .env                     # at least: SESSION_SECRET, A2A_API_KEY, AGENT_KEY_ERP/NETWORK/SECURITY/CLOUD
```

`.env` becomes the Kubernetes secret `mi-env` at every `make k8s-up`, read exactly as docker compose reads it.

### 6. If the docker compose stack runs on this machine, stop it

```bash
make down                     # its data stays in the Docker volumes; step 9 can copy it into Kubernetes
```

### 7. Install

```bash
make k8s-up
```

What you will see, in order: where and how big (`Profile: dev … Sizing: medium …`), the k3d cluster `mi`
created, ingress-nginx installed, the images built (the first time takes 10–20 minutes), the chart checked
(`helm lint`, then kubeconform), the install, and a smoke test. It ends with:

```
MI platform is up (dev).  Cockpit: https://ec2-…compute.amazonaws.com/
```

### 8. Open the Cockpit

Open the address in your browser. The certificate is self-signed: choose *Advanced → Proceed* (or install your own: see *Your own TLS certificate* below). Sign in as before
(the users in `.env` / Admin → Users). The lab works as in compose: Start a scenario, or raise a test incident.

### 9. Optional: bring your docker compose data across

```bash
make k8s-import-compose       # copies the compose Postgres database and the state volume; compose is untouched
```

### 10. Optional: start at every boot

```bash
make k8s-autostart            # systemd unit mi-platform: after Docker, starts the cluster and waits until ready
make k8s-autostart OFF=1      # to remove it
```

## Your own TLS certificate

The ingress serves the certificate in the secret `mi-tls`. `make k8s-up` puts a self-signed one there in dev; install
yours on the server (the private key never goes through the Cockpit):

```bash
make k8s-cert CERT=mi.crt KEY=mi.key CHAIN=ca-chain.crt HOST=mi.example.com
```

- It checks first: the key matches the certificate, it has not expired, it covers `HOST`, the chain is complete. Files
  must be PEM; a key with a passphrase is refused (`openssl pkey -in key.pem -out mi.key` removes it).
- `CHAIN` is the intermediate (and root) certificate(s) from your CA; leave it out if `CERT` already contains them.
- With `HOST` it also sets the ingress host name and the public base URL. Point DNS at the machine, and use
  `https://HOST/...` for the Entra redirect URIs and the Teams callback URLs.
- The ingress serves it within seconds: no restart. `make k8s-up` never replaces it. Renewal: run it again.
- **Microsoft Teams trusts public CAs only.** A certificate from your company CA is fine for browsers that trust it,
  but Teams cannot call `/teams/outgoing/...` with it: use a public certificate for the address Teams calls.
- Admin → General → *TLS certificate* (and Integration health) shows the issuer, names and expiry: amber under 30
  days, red under 7.

On EKS, better than a file you renew by hand: a certificate in **AWS Certificate Manager** on the load balancer, or
**cert-manager** issuing and renewing `mi-tls` from your CA (ACME) or Let's Encrypt.

## Admin → Platform → Cluster

Shown when the platform runs on Kubernetes: nodes (ready, instance type, CPU and memory), services (ready / desired,
autoscaling, requests, restarts, image), pods (status, last restart reason, CPU and memory with metrics-server, logs and
the logs from before the last restart), volumes (with a warning when a ReadWriteOnce volume is used on several nodes:
use EFS) and the warning events of the last hour. Its menu dot and Integration health turn amber or red when something
is not ready.

The API pod reads this with its own service account (`templates/rbac.yaml`): read-only on its namespace, the node list
and storage classes. No other pod gets Kubernetes API access. With `cluster.restart: true` (default) admins also get a
**Restart** button per service: a rolling restart, the same as `kubectl rollout restart`, limited by name to the
platform's own deployments and recorded in the audit log. Turn either off in your values:

```yaml
cluster:
  view: true      # false: no service account, no Cluster page
  restart: false  # read-only page
```

The page knows the install's **profile** (`profile: dev` in values.yaml, `prod` in values-prod) and the cluster type
(k3d, EKS…). It lists the **dependencies** (PostgreSQL, Redis, NATS, Temporal: in the cluster or outside it, and
whether they answer) and a **production readiness** list: managed data stores, api/worker with 2+ replicas,
autoscaling and a disruption budget, nodes in 2+ zones, a shared volume that works across nodes (EFS), versioned
images from a registry, CPU/memory requests, demo lab off, a trusted certificate, metrics-server. In dev it is titled
*Before production* and the gaps are expected; in production gaps show amber there. Either way they never mark running
services as down. values-prod turns on for api and worker: `autoscale` (HorizontalPodAutoscaler), `pdb`
(PodDisruptionBudget) and `spread` (across zones and nodes).

On Kubernetes, Admin → Database & cache is read-only (the addresses belong to the deployment: `PG_DSN` / `REDIS_URL`
in `.env` or the Helm values), Performance & scale shows the replicas, and the Demo lab page is hidden when
`lab.enabled` is false. The proxy is never used for `*.svc` and `*.cluster.local` names or the API server.

## Day to day

| Command | Does |
|---|---|
| `git pull --recurse-submodules && make k8s-deploy` | update: rebuild the images and roll them out |
| `make k8s-status` | pods, services, readiness |
| `make k8s-diagnose` | what is not ready and why (events, logs), saved to a file |
| `make k8s-logs` / `make k8s-logs S=worker` | follow a service's log |
| `kubectl -n mi get pods` | the same, by hand |
| `make k8s-stop` / `make k8s-start` | stop and start the cluster (data kept) |
| `make k8s-delete` | delete the cluster **and its data** |

## When something goes wrong

If the install does not finish (Helm's message is `context deadline exceeded`), `make k8s-up` now prints which
pods are not ready, with their last events and logs, and saves it to `deploy/helm/mi-platform/.generated/diagnose-*.txt`.
`make k8s-diagnose` prints the same at any time. Fix what it shows, then run `make k8s-up` again: an install that
did not finish is removed first (the data volumes are kept).

| You see | Means / do |
|---|---|
| `Docker is not usable` | log out and back in after step 4 (docker group), or `newgrp docker` |
| `port 443 is already in use` | the compose stack (`make down`) or another web server is running |
| a pod `Pending` | not enough memory or disk: `kubectl -n mi describe pod <name>`; use a bigger instance or free disk |
| `ImagePullBackOff` / `ErrImageNeverPull` | an image was not imported: run `make k8s-up` again |
| `CrashLoopBackOff` | `kubectl -n mi logs <pod> --previous` shows why; usually a setting in `.env` |
| `helm lint` or kubeconform errors | the chart does not render with your values: the message names the file and line |
| the Cockpit is not ready after the install | `kubectl -n mi logs deploy/api`; `curl -sk https://localhost/readyz` names the dependency that is down |
| image build stops at `ansible-galaxy` | Ansible Galaxy outage: the build now falls back to GitHub; retry later if both are down |

## Production on EKS (next steps)

1. Create the cluster (e.g. `eksctl create cluster`), with the EBS CSI driver (`gp3`) and, for the shared state
   volume across nodes, the EFS CSI driver (`efs-sc`).
2. External services: RDS Postgres (Multi-AZ, RDS Proxy), ElastiCache Redis, NATS (its Helm chart, 3 replicas),
   Temporal (its Helm chart on RDS, or Temporal Cloud). Put their addresses in `.env` (`PG_DSN`, `REDIS_URL`, …).
3. Images: `MI_REGISTRY=<account>.dkr.ecr.<region>.amazonaws.com make k8s-push` (create the ECR repositories once).
4. `cp deploy/helm/mi-platform/values-prod.yaml deploy/helm/mi-platform/values-prod.local.yaml`, fill in the
   registry, tag, host name and service addresses.
5. `aws eks update-kubeconfig --name <cluster>` then `make k8s-up`: the EKS context is detected as prod.

Still to come for production: autoscaling (KEDA on the Temporal task queue, HPA for the API), External Secrets
from AWS Secrets Manager, pod disruption budgets, network policies, and the chart tested on kind in CI.

## The chart

`deploy/helm/mi-platform`: one Deployment + Service per component, named as in `docker-compose.yml`, so internal
addresses (`http://api:8000`, `postgres:5432`, …) are the same in both. Platform components read `.env` (secret
`mi-env`) plus the defaults in `envDefaults` (overridden by `.env`) and `fixedEnv` (in-cluster addresses, which
win). LOB agents get only their own keys. `lab.enabled` switches emulators, lab hosts and demo seeding. A
post-install/upgrade job (`mi-bootstrap`) creates the schema and starts the pollers. Probes: `/healthz` (alive),
`/readyz` (Postgres, Redis, Temporal), and `mi probe --temporal` for the worker and intake.
