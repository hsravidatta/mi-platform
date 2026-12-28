---
id: linux-service-down
name: Linux service down
description: Confirms which hosts run the named service and whether it is running, before anyone restarts it.
tools: [host.service.status, lab.linux.health]
when:
  keywords: [down, not running, stopped, nginx, httpd, service]
steps:
  - tool: host.service.status
    label: Is the service running on the named hosts?
    args: {hosts: "{{hosts}}", service: "{{service}}"}
  - tool: lab.linux.health
    label: Health URLs of the hosts behind the CI
    args: {ci: "{{impacted_cis.0|lab-orders-api}}"}
---
# Linux service down

1. Check the service on every host the incident names (read-only AWX check). Report each host: running, stopped,
   or unknown unit.
2. Check the health URL of the hosts behind the impacted CI. A stopped unit with a failing health URL is a confirmed
   outage; a running unit with a failing health URL points elsewhere (dependency, port, config).
3. If the unit is stopped on some hosts only, name them: the restart should target those hosts first (canary).
4. Do not restart anything: the Runbook agent proposes the restart and a person approves it.
