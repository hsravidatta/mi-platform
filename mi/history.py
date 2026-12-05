"""Synthetic Major Incident history (last ~120 days) so the MI Cockpit dashboard, trends and report library are
populated on day one. Marked historical=true; replace with real data by importing resolved MIs from ServiceNow
(see docs/12 §6). Idempotent."""
from __future__ import annotations

import datetime as dt

from mi import db

# number, days_ago, priority, minutes, lob, services, title, root cause, preventive action
PAST = [
    ("INC0008811", 118, 1, 142, "network", ["Internet access (Mumbai, Pune)"], "Internet egress down for India offices",
     "Proxy cluster TLS interception certificate expired; proxies dropped HTTPS sessions",
     "Certificate expiry monitoring with 30/14/7-day alerts for proxy CA"),
    ("INC0008834", 111, 1, 96, "messaging", ["Corporate Email"], "Outbound email delayed 2+ hours",
     "Transport rule loop introduced by a connector change on the mail gateway",
     "Peer review + staged rollout for mail-flow rule changes"),
    ("INC0008870", 103, 2, 58, "erp", ["Salesforce → SAP Order Integration"], "Salesforce orders not reaching SAP",
     "CPI JMS queue full after a partner flooded the Ariba iFlow",
     "Per-iFlow JMS quotas and alert at 70% queue use"),
    ("INC0008902", 96, 1, 211, "cloud", ["SAP EWM Warehouse Ops"], "Warehouse RF scanners time out (EWM)",
     "HANA DB for EWP ran out of memory after an unbounded analytical query",
     "Workload classes on HANA; statement memory limit 50 GB"),
    ("INC0008933", 88, 1, 74, "security", ["Microsoft 365 sign-in"], "Mass sign-in failures after phishing wave",
     "Conditional access policy blocked a compromised-IP range that also hosted the corporate VPN egress",
     "Named locations reviewed; break-glass path for VPN egress"),
    ("INC0008961", 81, 2, 47, "erp", ["Salesforce Sales Cloud"], "Salesforce SSO login failures",
     "SAML signing certificate rolled over in Entra ID before Salesforce was updated",
     "Dual-certificate rollover runbook for SAML apps"),
    ("INC0009007", 74, 1, 388, "cloud", ["SAP S/4HANA Order-to-Cash", "SAP EWM Warehouse Ops"], "SAP slow across EU (storage latency)",
     "Cloud provider EBS degradation in eu-west-1 AZ-b hosting SAP app servers",
     "Spread SAP app servers across 2 AZs; storage latency alert"),
    ("INC0009120", 70, 1, 165, "erp", ["SAP S/4HANA Order-to-Cash", "Salesforce → SAP Order Integration"], "SAP order entry outage at month-end",
     "ZBILL_MONTHEND ran with 16 parallel tasks in business hours and exhausted dialog work processes",
     "Cap ZBILL_MONTHEND at 8 tasks and run after 20:00 (PRB0040012, still open)"),
    ("INC0009188", 61, 2, 63, "network", ["Corporate DNS"], "Intermittent name resolution failures",
     "Conditional forwarder pointed to a decommissioned resolver after a DNS change",
     "Change validation script for DNS forwarders"),
    ("INC0009244", 52, 1, 119, "erp", ["Finance close reporting"], "BW month-end finance reports not available",
     "Process chain ZPC_FI_CLOSE failed on a DSO activation lock held by a manual reload",
     "Lock-aware scheduling for manual BW reloads during close"),
    ("INC0009301", 44, 2, 52, "erp", ["Customer EDI ordering"], "Customer EDI orders not processed",
     "PO adapter engine stuck after the AS2 partner certificate update",
     "AS2 certificate inventory with expiry alerts"),
    ("INC0009356", 36, 1, 88, "messaging", ["Microsoft Teams calling"], "Teams PSTN calling down in EU",
     "SBC trunk certificate chain incomplete after renewal",
     "Post-renewal SBC validation test call"),
    ("INC0009402", 27, 2, 41, "erp", ["SAP Fiori launchpad"], "Fiori launchpad returns HTTP 500 for sales apps",
     "Transport with a broken catalog was imported to FEP outside the change window",
     "Block FES imports outside approved windows (CTS+ gate)"),
    ("INC0009455", 19, 1, 133, "network", ["Remote access VPN"], "Remote users cannot connect to VPN",
     "VPN concentrator license pool exhausted after a firmware upgrade reset the license count",
     "License usage alert at 85%; post-upgrade license check"),
    ("INC0009498", 12, 2, 66, "erp", ["Procure-to-Pay"], "Ariba purchase orders not syncing to S/4HANA",
     "OAuth client secret for the Ariba iFlow expired",
     "Secret expiry tracking for Integration Suite credentials"),
    ("INC0009533", 5, 1, 79, "cloud", ["Salesforce → SAP Order Integration"], "Order sync stalled after BTP maintenance",
     "Cloud Connector lost its subaccount trust after BTP maintenance",
     "Cloud Connector HA pair and trust monitoring"),
]


def seed_history() -> int:
    now = dt.datetime.now(dt.timezone.utc)
    n = 0
    for number, days, prio, mins, lob, services, title, cause, prevent in PAST:
        created = (now - dt.timedelta(days=days)).replace(hour=6 + days % 10, minute=(days * 7) % 60, second=0, microsecond=0)
        declared = created + dt.timedelta(minutes=4 + days % 9)
        resolved = created + dt.timedelta(minutes=mins)
        if db.q1("SELECT 1 AS x FROM mi_incident WHERE number=%s", (number,)):
            continue
        db.q("INSERT INTO mi_incident (number, title, priority, mode, stage, service, impacted_services, created_at, "
             "updated_at, declared_at, resolved_at, root_cause, historical) VALUES "
             "(%s,%s,%s,'mi','RESOLVED',%s,%s,%s,%s,%s,%s,%s,true)",
             (number, title, prio, services[0], db.j(services), created, resolved, declared, resolved, cause))
        body = {
            "incident": number, "title": title, "priority": prio, "services": services, "lob": lob,
            "status": "Closed (historical, synthetic)", "historical": True,
            "root_cause": {"statement": cause, "confidence": None, "known_error": None},
            "five_whys": [f"Users were impacted: {title.lower()}.", f"Because: {cause}."],
            "metrics": {"total_duration_min": mins, "detect_to_declare_min": round((declared - created).total_seconds() / 60, 1)},
            "preventive_actions": [{"action": prevent, "owner": lob.upper() + " LOB", "due_days": 14, "status": "done"}],
            "narrative": f"{number} affected {', '.join(services)} for {mins} minutes. Root cause: {cause}.",
            "generated_at": resolved.isoformat(),
        }
        db.q("INSERT INTO mi_report (incident, body, created_at) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
             (number, db.j(body), resolved))
        n += 1
    return n
