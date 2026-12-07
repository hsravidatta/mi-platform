---
id: RB-LAB-001
type: runbook
title: Orders API down on the Linux application hosts (service stopped or hung)
services: [lab-orders-api]
cis: [lab-orders-api, lab-linux-1, lab-linux-2]
lob: Cloud
owner_group: Linux-Platform
symptoms: ["orders api unavailable", "orders api down", "orders-api health check failing", "HTTP 502 from orders api",
           "orders-api service stopped", "lab orders api"]
related: []
last_reviewed: 2026-12-07
diagnostics:
  - id: D1
    name: Orders API health on each host
    action: lab.linux.health
    params: { ci: lab-orders-api }
    interpret: "one or more hosts fail their health URL => the service is down there"
  - id: D2
    name: Monitoring alert OrdersApiDown
    action: opsramp.alerts
    params: { minutes: 60, rule: OrdersApiDown }
    interpret: "an open OrdersApiDown alert confirms the outage seen by monitoring"
remediation:
  - id: R1
    name: Restart orders-api on the affected Linux hosts (AWX)
    automation: linux_restart_service.yml
    action: linux.service.restart
    params: { service: orders-api }
    tier: 2
    preconditions: ["D1 shows at least one unhealthy host"]
    rollback: "Linux - Start service (makes sure the service is started on the failed batch)"
verify:
  - { name: Hosts healthy, action: lab.linux.health, field: unhealthy_hosts, op: "==", value: 0 }
---

# Orders API down on the Linux application hosts

## When to use
The Orders API (`lab-orders-api`) answers 502/503 or not at all, its health check fails on one or more of
`lab-linux-1` / `lab-linux-2`, and monitoring raises **OrdersApiDown**.

## What the platform does
1. Checks each host's health URL and the monitoring alert (read-only).
2. Proposes **R1**: restart `orders-api` through **AWX** (job template *Linux - Restart service*). Before approval
   AWX runs it in **check mode** on the hosts that pass the four checks (CMDB impact, target group *Lab Linux*,
   AWX inventory, template mapping); the approver sees the targets and the dry run.
3. After approval: canary host first, verified with *Linux - Check service*, then the other host. On a failure
   *Linux - Start service* runs on that batch and the step stops.
4. Verifies that every host is healthy again.

## Manual fallback
`sudo systemctl restart orders-api` on each host (or `labsvc restart orders-api` in the lab containers), then
`curl -fsS http://localhost:8080/health`.
