---
id: observability-sweep
name: Observability sweep
description: One pass over Dynatrace, ServiceNow ITOM alerts and Splunk errors for the impacted CIs.
tools: [dynatrace.problems, sn.itom.alerts, splunk.search]
steps:
  - tool: dynatrace.problems
    label: Dynatrace open problems (2 h)
    args: {minutes: 120}
  - tool: sn.itom.alerts
    label: ITOM alerts on the impacted CIs
    args: {cis: "{{impacted_cis}}"}
  - tool: splunk.search
    label: Errors on the first host
    args: {host: "{{hosts.0|}}", minutes: 60}
---
# Observability sweep

Gather what monitoring already says before forming a theory.

- Dynatrace: problems open in the last two hours, with their root-cause entity.
- ITOM: open alerts on the impacted CIs; group repeats.
- Splunk: error lines on the first named host, newest first.

Report the earliest signal and the entity it points at. Quote alert numbers and entity names exactly.
