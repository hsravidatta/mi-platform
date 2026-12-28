---
id: recent-change-correlation
name: Recent change correlation
description: Lines up changes on the impacted CIs and their neighbours with the time the symptoms started.
tools: [sn.change.window, sn.cmdb.relationships]
steps:
  - tool: sn.change.window
    label: Changes on the impacted CIs in the last 72 h
    args: {cis: "{{impacted_cis}}", hours: 72}
  - tool: sn.cmdb.relationships
    label: Neighbours of the first impacted CI
    args: {ci: "{{impacted_cis.0}}"}
---
# Recent change correlation

Most major incidents follow a change. Check that before anything else.

1. List every change implemented or closed on the impacted CIs in the 72 hours before the incident.
2. For each change, compare its end time with the first symptom. A change that ended within two hours before the
   symptoms is a **suspect**; say how long before.
3. Look one hop out in the CMDB: a change on a parent (load balancer, database, shared service) counts too.
4. Report suspects with change number, CI, end time and gap to the first symptom. Say plainly when there is none.

Never propose a rollback yourself: name the change so the MIM manager can ask its owner.
