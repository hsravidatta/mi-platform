"""Synthetic enterprise documents for the RAG agent emulator (Northwind Traders, fictitious).

What a real RAG agent would have ingested from three places:
  knowledge   the platform's own Markdown under knowledge/ (service guides, known errors, PIRs, runbooks)
  confluence  space ITOPS: process guides, platform handbooks, service guides
  sharepoint  site "IT Operations": policy and template documents

The platform does not connect to Confluence or SharePoint: the RAG agent emulator indexes all three, as your RAG
pipeline would. Links to Confluence / SharePoint pages are illustrative (the hosts are not emulated).
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]

CONFLUENCE = [
    {"id": "131073", "title": "Major Incident Management – Process Guide", "updated": "2026-10-02", "labels": ["mim", "process"],
     "text": """Purpose: how Northwind declares, runs and closes a major incident (MI).
Declaration: a P1, or a P2 affecting more than one business service or a revenue process, is proposed as an MI. The MIM manager on duty declares it within 10 minutes of the proposal.
Roles: the MIM manager owns the MI end to end; the technical lead (LOB on-call lead) owns diagnosis and fix; the communications lead sends updates.
Cadence: executive updates every 30 minutes for P1 and every 60 minutes for P2, even when there is no news. War-room notes are kept by the scribe.
Remediation: production changes during an MI follow the Change Management Policy. Restarting an application service on the approved list is a standard change; anything else is an emergency change approved by the ECAB.
Closure: the MI is resolved when service is restored and verified for 15 minutes; a problem record is opened for the root cause and the RCA is attached within 5 business days."""},
    {"id": "131089", "title": "SAP Basis – Dialog work process exhaustion", "updated": "2026-09-18", "labels": ["sap", "basis", "sm50"],
     "text": """Symptom: SAP GUI and Fiori time out; SM50 shows all dialog work processes busy; API_SALES_ORDER_SRV returns 503.
Usual cause: a background job holding enqueue locks on VBAK/VBAP so that dialog processes wait (see KE-SAP-0021, month-end billing job ZBILL_MONTHEND).
Check: SM50 (work process status), SM12 (lock entries), SM37 (active jobs), ST22 (dumps). Do not restart the instance first.
Fix: cancel or pause the blocking job (SM37), then restart stuck dialog work processes (SM50 → Process → Restart after error). Reschedule the job off-peak with lower parallelism.
Contacts: SAP Basis on-call (Ravi Kumar), escalate to SAP support with an OSS message if the lock owner is a standard program."""},
    {"id": "131102", "title": "Linux platform – Restarting an application service (systemd)", "updated": "2026-11-20", "labels": ["linux", "systemd", "standard-change"],
     "text": """Scope: application services on Northwind Linux hosts (nginx, orders-api, sshd-managed agents). Database services are out of scope.
Before a restart: check the unit (systemctl status <service>), the last 100 log lines (journalctl -u <service> -n 100) and free disk space; a full /var makes services stop again within minutes.
Restart: sudo systemctl restart <service>; then systemctl is-active <service> and the health endpoint (for nginx: curl -fsS http://localhost/; for orders-api: curl -fsS http://localhost:8080/health).
Automation: the AWX job templates 'Linux - Restart service' and 'Linux - Check service' implement these steps; the MI platform runs them after approval, one host first (canary).
Standard change: 'Restart application service' (template STD-0042) covers a restart of a listed service on non-database hosts during an incident."""},
    {"id": "131117", "title": "Orders API – Service guide", "updated": "2026-11-28", "labels": ["orders-api", "service-guide"],
     "text": """The Orders API (CI lab-orders-api) captures web-shop orders and forwards them to SAP. It runs on two Linux hosts, lab-linux-1 and lab-linux-2, behind a load balancer.
Health: GET /health on port 8080 returns 200. The load balancer removes a host after three failed checks.
Owner: Linux-Platform (service), Order-to-Cash (business). On-call: Diego Hernández.
Known failure modes: the service stops after a failed log rotation (restart fixes it); memory growth under heavy load (restart, then raise a problem).
Runbook: RB-LAB-001 (restart orders-api through AWX)."""},
    {"id": "131130", "title": "Email relay mail-gw-01 – Troubleshooting", "updated": "2026-08-30", "labels": ["email", "smtp"],
     "text": """Symptom: outbound and inbound mail stuck; users see 'message delayed'.
Usual cause: the relay's queue volume is full (deferred queue grows after a remote outage).
Check: mailq | tail -1, df -h /var/spool/postfix. Purge deferred mail older than 24 hours only after Security confirms it is not a spam outbreak.
Fix: postsuper -d ALL deferred (after approval), then postfix flush."""},
    {"id": "131144", "title": "CoreDNS forwarders – Change checklist", "updated": "2026-07-14", "labels": ["dns", "network", "change"],
     "text": """Every change to forwarders needs a peer review and a rollback ConfigMap. After the change, resolve five external names from two sites.
Incident pattern: a typo in a forwarder address makes external names fail while internal names work (internet 'down' for users). Roll back the ConfigMap first, investigate second."""},
    {"id": "131158", "title": "Salesforce → SAP order integration (CPI iFlow) – Notes", "updated": "2026-10-21", "labels": ["cpi", "salesforce", "integration"],
     "text": """The iFlow iflow-sfdc-order-to-s4 posts Salesforce orders to SAP. When SAP returns 503 the messages fail and are retried by hand.
After SAP recovers: retry failed messages in Monitor Message Processing (or through the CPI API), oldest first, in batches of 200."""},
]

SHAREPOINT = [
    {"id": "01SP7Q2N6X4D", "title": "MIM Communications Templates.docx", "updated": "2026-09-05",
     "text": """Executive update template (P1, every 30 minutes): What is affected and since when · Business impact in numbers · What we know about the cause · What we are doing now · Next update at <time>.
War-room update template: current hypothesis, actions in progress with owners, decisions needed, blockers.
Resolution notice: what was affected, when service was restored, cause in one sentence, follow-up (problem record, RCA date).
Tone: plain language, no blame, no unconfirmed causes."""},
    {"id": "01SP7Q2N7K1M", "title": "Escalation Matrix – Major Incidents.xlsx", "updated": "2026-11-01",
     "text": """P1 not declared within 10 minutes → Head of Service Operations. P1 open for 60 minutes → CIO office briefing. P1 affecting revenue (order capture, billing) → Finance on-call informed at declaration.
Approval not answered in 15 business minutes → deputy approver; 30 minutes → service owner; 60 minutes → Head of Service Operations.
Vendor escalation: SAP (OSS priority Very High) after 30 minutes without progress; Salesforce (Severity 1) at declaration if the platform is the cause."""},
    {"id": "01SP7Q2N8B3R", "title": "Vendor Support Contacts.xlsx", "updated": "2026-10-12",
     "text": """SAP: OSS portal, component BC-CST-WP for work process issues, customer number 0001234567. Salesforce: Premier Support, Severity 1 by phone. Microsoft 365: admin centre service request, Severity A. ISP (Netwave): NOC hotline, circuit IDs on the network wiki."""},
    {"id": "01SP7Q2N9C5T", "title": "Change Management Policy.docx", "updated": "2026-06-30",
     "text": """Standard changes are pre-approved, low-risk and documented in a template; they need no CAB approval. Example: STD-0042 'Restart application service' (listed services, non-database hosts).
Normal changes are assessed and approved by the CAB before they are scheduled.
Emergency changes restore service during a major incident; the ECAB approves them (at least two approvers), and they are reviewed at the next CAB.
Every change records the implementation result (successful, successful with issues, unsuccessful) and is closed within 24 hours of implementation. Automation runs (AWX) attach their job results to the change."""},
    {"id": "01SP7Q2NAD7W", "title": "Business Continuity Plan – Order to Cash.docx", "updated": "2026-05-22",
     "text": """If order capture in SAP is down for more than 2 hours at month-end, sales operations switch to the manual order form and key orders into SAP after recovery. Billing runs are postponed, never skipped. Revenue impact is estimated at EUR 180k per hour of outage at month-end."""},
]


def knowledge_docs() -> list[dict]:
    out = []
    for p in sorted((ROOT / "knowledge").rglob("*.md")):
        text = p.read_text(encoding="utf-8")
        m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
        meta, body = (m.group(1), m.group(2)) if m else ("", text)
        title = re.search(r"^title:\s*(.+)$", meta, re.M)
        did = re.search(r"^id:\s*(.+)$", meta, re.M)
        out.append({"id": (did.group(1).strip() if did else p.stem), "title": (title.group(1).strip() if title else p.stem),
                    "source": "knowledge", "url": f"knowledge/{p.relative_to(ROOT / 'knowledge')}", "updated": "",
                    "text": re.sub(r"\n{3,}", "\n\n", body).strip()})
    return out


def all_docs(confluence_base: str = "https://northwind.atlassian.net", sharepoint_base: str = "https://northwind.sharepoint.com") -> list[dict]:
    docs = knowledge_docs()
    docs += [{**d, "source": "confluence", "url": f"{confluence_base}/wiki/spaces/ITOPS/pages/{d['id']}"} for d in CONFLUENCE]
    docs += [{**d, "source": "sharepoint", "url": f"{sharepoint_base}/sites/ITOperations/Shared%20Documents/{d['title'].replace(' ', '%20')}"}
             for d in SHAREPOINT]
    return docs


def tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9][a-z0-9_.-]*", s.lower()) if len(t) > 2 and t not in STOP]


STOP = set("the and for with that this from are was were has have not but you your our its into after before when then "
           "than they them their there what which who how all any can out per via one two use used using only also more "
           "most must need needs each every".split())
