"""Landscape monitor: health of every SAP system, Salesforce org and business integration (knowledge/landscape).

monitor: lab:*      live from the local SAP / Salesforce+CPI lab (the hero system and its dependants)
         synthetic  generated, stable-but-moving health so a 55-system landscape looks real in the demo
In production each family gets a real adapter (SAP Cloud ALM health monitoring / Focused Run / SolMan,
Salesforce Trust API + org limits, Integration Suite message monitoring): see docs/12 §5.
"""
from __future__ import annotations

import hashlib
import math
import os
import time
from functools import lru_cache
from pathlib import Path

import yaml

from mi import db

FILE = Path(os.environ.get("KNOWLEDGE_DIR", Path(__file__).resolve().parent.parent / "knowledge")) / "landscape" / "landscape.yaml"
ORDER = {"critical": 0, "warning": 1, "maintenance": 2, "ok": 3, "unknown": 4}

# A few standing synthetic conditions, so the demo landscape is never "all green" (which nobody believes).
STANDING = {
    "S4Q": ("warning", "Dialog response time 1.9 s (threshold 1.2 s): regression test load"),
    "BWP": ("warning", "Process chain ZPC_SALES_DAILY 40 min late"),
    "SFDC-DEV1": ("maintenance", "Sandbox refresh in progress"),
    "IF-BANK": ("warning", "2 messages in retry (bank SFTP slow)"),
}


@lru_cache(maxsize=1)
def systems() -> list[dict]:
    return yaml.safe_load(FILE.read_text())["systems"]


def _rnd(key: str, lo: float, hi: float, period: float = 300.0) -> float:
    h = int(hashlib.sha1(key.encode()).hexdigest()[:8], 16)
    phase = (h % 1000) / 1000 * 2 * math.pi
    x = (math.sin(time.time() / period * 2 * math.pi + phase) + 1) / 2
    return lo + (hi - lo) * (0.6 * x + 0.4 * ((h >> 10) % 1000) / 1000)


def _synthetic(s: dict) -> dict:
    sid, prd = s["id"], s["env"] == "PRD"
    fam = s["family"]
    m: dict = {"availability_pct": round(_rnd(sid + "a", 99.95, 100.0), 2)}
    if fam.startswith("SAP") and fam not in ("SAP Cloud", "SAP BTP & Integration"):
        m["dialog_resp_ms"] = int(_rnd(sid + "r", 280, 650 if prd else 900))
        m["dialog_wp_util_pct"] = int(_rnd(sid + "w", 10, 55 if prd else 35))
        m["cpu_pct"] = int(_rnd(sid + "c", 15, 60))
    if fam == "SAP HANA DB":
        m = {"availability_pct": m["availability_pct"], "mem_used_pct": int(_rnd(sid + "m", 55, 82)),
             "cpu_pct": int(_rnd(sid + "c", 15, 55)), "log_backup_age_min": int(_rnd(sid + "b", 2, 14))}
    if fam in ("Salesforce", "SAP Cloud"):
        m["api_calls_24h_pct"] = int(_rnd(sid + "p", 18, 64))
        m["trust_status"] = "OK"
    if fam in ("Integrations", "SAP BTP & Integration"):
        m["msgs_15min"] = int(_rnd(sid + "n", 120, 2400))
        m["failed_15min"] = 0
    status, note = "ok", ""
    if sid in STANDING:
        status, note = STANDING[sid]
    return {"status": status, "note": note, "metrics": m}


def _live(s: dict, lab: dict) -> dict:
    sap, sf = lab.get("sap", {}), lab.get("salesforce+cpi", {})
    mon = s["monitor"]
    if mon == "lab:sap":
        if "error" in sap:
            return {"status": "unknown", "note": "lab unreachable", "metrics": {}}
        ok, busy = sap.get("odata_success_ratio_60s", 1), sap.get("dialog_wp_busy_ratio", 0)
        st = "critical" if ok < 0.9 or busy >= 0.95 else "warning" if ok < 0.99 or busy > 0.7 else "ok"
        note = (f"Order API success {round(ok * 100)}%, dialog WPs {sap.get('dialog_wp_busy')}/20 busy, "
                f"{sap.get('enqueue_lock_waits', 0)} enqueue waits") if st != "ok" else ""
        return {"status": st, "note": note, "metrics": {
            "order_api_success_pct": round(ok * 100, 1), "dialog_wp_util_pct": round(busy * 100),
            "enqueue_lock_waits": sap.get("enqueue_lock_waits", 0), "vbak_locks": sap.get("vbak_locks", 0),
            "billing_job": (sap.get("job") or {}).get("status")}}
    if mon == "lab:sapdb":
        busy = sap.get("dialog_wp_busy_ratio", 0)
        st = "warning" if busy >= 0.95 else "ok"
        return {"status": st, "note": "Lock waits from S4P billing job (symptom)" if st != "ok" else "",
                "metrics": {"cpu_pct": 92 if st != "ok" else int(_rnd("hdbs4p", 25, 45)), "mem_used_pct": int(_rnd("hdbm", 60, 70))}}
    if mon in ("lab:cpi", "lab:iflow"):
        if "error" in sf:
            return {"status": "unknown", "note": "lab unreachable", "metrics": {}}
        failed = sf.get("failed_messages_60s", 0)
        st = "critical" if failed > 5 and mon == "lab:iflow" else "warning" if failed > 0 else "ok"
        return {"status": st, "note": f"{failed} failed messages in the last 60 s (target SAP returns 503)" if failed else "",
                "metrics": {"failed_60s": failed, "unsynced_orders": sf.get("unsynced_orders", 0)}}
    if mon == "lab:sfdc":
        q = sf.get("unsynced_orders", 0)
        st = "warning" if q > 20 else "ok"
        return {"status": st, "note": f"{q} orders waiting to sync to SAP (none lost)" if q > 20 else "",
                "metrics": {"unsynced_orders": q, "trust_status": "OK"}}
    return _synthetic(s)


_DT: dict = {"t": 0.0, "v": {}}


def _dynatrace_overlay() -> dict[str, dict]:
    """Open Dynatrace problems by affected entity name (cached 30 s): a system whose host or CI has an open problem
    shows it, whatever the lab or synthetic status says."""
    import time
    if time.time() - _DT["t"] < 30:
        return _DT["v"]
    out: dict[str, dict] = {}
    try:
        from mi.clients.observability import Dynatrace
        for p in Dynatrace().problems(120):
            for name in [p.get("root_cause")] + (p.get("affected") or []):
                if name and name not in out:
                    out[name] = p
    except Exception:
        pass
    _DT.update(t=time.time(), v=out)
    return out


def snapshot() -> dict:
    try:
        from mi.lab import labctl
        lab = labctl.status()
    except Exception:
        lab = {}
    active = db.q("SELECT number, impacted_cis FROM mi_incident WHERE mode='mi' AND stage NOT IN ('RESOLVED','REJECTED')")
    out = []
    for s in systems():
        h = _live(s, lab) if s["monitor"].startswith("lab:") else _synthetic(s)
        mis = [a["number"] for a in active if s["ci"] in (a["impacted_cis"] or [])]
        out.append({**s, **h, "source": "live (lab)" if s["monitor"].startswith("lab:") else "synthetic",
                    "major_incidents": mis})
    dtp = _dynatrace_overlay()
    for x in out:
        p = dtp.get(x.get("host") or "") or dtp.get(x.get("ci") or "")
        if p and x["status"] in ("ok", "unknown"):
            x["status"] = "critical" if p.get("severity") == "AVAILABILITY" else "warning"
            x["note"] = f"Dynatrace {p.get('id')}: {p.get('title')}"
            x["source"] = f"{x['source']} + Dynatrace"
    out.sort(key=lambda x: (ORDER[x["status"]], x["family"], x["id"]))
    counts = {k: sum(1 for x in out if x["status"] == k) for k in ORDER}
    fam: dict[str, dict] = {}
    for x in out:
        f = fam.setdefault(x["family"], {"family": x["family"], "total": 0, **{k: 0 for k in ORDER}})
        f["total"] += 1
        f[x["status"]] += 1
    return {"total": len(out), "counts": counts, "families": sorted(fam.values(), key=lambda f: f["family"]),
            "sap_total": sum(1 for x in out if x["family"].startswith("SAP")),
            "salesforce_total": sum(1 for x in out if x["family"] == "Salesforce"),
            "systems": out}
