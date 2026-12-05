"""SolarWinds Orion / SWIS emulator: the Query endpoint of the SolarWinds Information Service REST API.

Real API (same path, same auth): GET or POST https://<orion>:17774/SolarWinds/InformationService/v3/Json/Query
with Basic auth and a SWQL query; the answer is {"results": [...]}. This emulator understands the SWQL the MI platform
sends (SELECT ... FROM Orion.Nodes | Orion.NPM.Interfaces | Orion.AlertActive ... with simple WHERE filters).
Status codes follow Orion: 1 Up, 2 Down, 3 Warning, 9 Unmanaged, 12 Unreachable, 14 Critical.
"""
from __future__ import annotations

import base64
import datetime as dt
import re
import threading

from fastapi import Body, FastAPI, HTTPException, Request

app = FastAPI(title="SolarWinds SWIS emulator")
LOCK = threading.Lock()
STATUS = {1: "Up", 2: "Down", 3: "Warning", 9: "Unmanaged", 12: "Unreachable", 14: "Critical"}

NODES = [
    # id, caption, ip, vendor/machine, location, status, cpu, mem, resp ms, loss %
    (101, "core-sw-dc1-01", "10.10.0.1", "Cisco Nexus 9336C", "DC1 Frankfurt", 1, 18, 41, 1, 0.0),
    (102, "core-sw-dc1-02", "10.10.0.2", "Cisco Nexus 9336C", "DC1 Frankfurt", 1, 17, 40, 1, 0.0),
    (103, "core-sw-dc2-01", "10.20.0.1", "Cisco Nexus 9336C", "DC2 Amsterdam", 1, 22, 44, 2, 0.0),
    (111, "wan-edge-01", "10.10.1.1", "Cisco ASR 1001-X", "DC1 Frankfurt", 3, 37, 52, 9, 0.1),
    (112, "wan-edge-02", "10.20.1.1", "Cisco ASR 1001-X", "DC2 Amsterdam", 1, 29, 50, 8, 0.0),
    (121, "fw-perimeter-01", "10.10.2.1", "Palo Alto PA-5450", "DC1 Frankfurt", 1, 33, 61, 2, 0.0),
    (122, "fw-perimeter-02", "10.20.2.1", "Palo Alto PA-5450", "DC2 Amsterdam", 1, 31, 59, 2, 0.0),
    (131, "lb-f5-dc1-01", "10.10.3.1", "F5 BIG-IP i5800", "DC1 Frankfurt", 1, 24, 48, 1, 0.0),
    (132, "lb-f5-dc2-01", "10.20.3.1", "F5 BIG-IP i5800", "DC2 Amsterdam", 1, 21, 47, 1, 0.0),
    (141, "proxy-zs-01", "10.10.4.10", "Zscaler connector", "DC1 Frankfurt", 1, 28, 55, 6, 0.0),
    (142, "proxy-zs-02", "10.20.4.10", "Zscaler connector", "DC2 Amsterdam", 1, 26, 53, 6, 0.0),
    (151, "dns-resolver-prod", "10.10.5.53", "Infoblox NIOS", "DC1 Frankfurt", 1, 12, 35, 1, 0.0),
    (152, "dns-resolver-dr", "10.20.5.53", "Infoblox NIOS", "DC2 Amsterdam", 1, 11, 34, 1, 0.0),
    (161, "vpn-gw-01", "10.10.6.1", "Palo Alto GlobalProtect", "DC1 Frankfurt", 1, 44, 63, 4, 0.0),
    (171, "wlc-hq-01", "10.30.0.5", "Cisco 9800 WLC", "HQ Mumbai", 1, 19, 38, 21, 0.0),
    (172, "branch-rtr-pune-01", "10.31.0.1", "Cisco ISR 4331", "Branch Pune", 1, 15, 30, 34, 0.0),
    (173, "branch-rtr-bengaluru-01", "10.32.0.1", "Cisco ISR 4331", "Branch Bengaluru", 1, 16, 31, 29, 0.0),
    (181, "mail-gw-01", "10.10.7.25", "Linux (Postfix relay)", "DC1 Frankfurt", 1, 23, 46, 2, 0.0),
]
IFACES = [
    # id, node id, caption, status, in %, out %, errors today
    (1001, 111, "GigabitEthernet0/0/0 · MPLS to DC2", 1, 38.0, 41.5, 12),
    (1002, 111, "GigabitEthernet0/0/1 · Internet ISP-A", 1, 47.2, 52.8, 3),
    (1003, 112, "GigabitEthernet0/0/0 · MPLS to DC1", 1, 36.1, 39.4, 0),
    (1004, 101, "Ethernet1/49 · uplink to fw-perimeter-01", 1, 22.4, 25.0, 0),
    (1005, 121, "ethernet1/1 · untrust ISP-A", 1, 46.9, 53.1, 0),
    (1006, 141, "eth0 · outbound web", 1, 51.0, 33.2, 0),
    (1007, 172, "GigabitEthernet0/0/0 · branch WAN", 1, 61.3, 44.0, 0),
]
STATE: dict = {"nodes": {n[0]: list(n) for n in NODES}, "ifaces": {i[0]: list(i) for i in IFACES}, "alerts": [
    {"AlertActiveID": 5001, "AlertObjectID": 111, "Name": "Packet loss above 0.05% on WAN edge",
     "EntityCaption": "wan-edge-01", "Severity": 1, "TriggeredDateTime": None,
     "TriggeredMessage": "Packet loss 0.1% on MPLS to DC2"}]}


def _auth(request: Request) -> str:
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("basic "):
        raise HTTPException(401, "Basic authentication required")
    try:
        return base64.b64decode(h[6:]).decode().split(":", 1)[0]
    except Exception:
        raise HTTPException(401, "bad credentials")


def _now() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def _rows(table: str) -> list[dict]:
    if table == "orion.nodes":
        return [{"NodeID": n[0], "Caption": n[1], "IPAddress": n[2], "MachineType": n[3], "Location": n[4],
                 "Status": n[5], "StatusDescription": f"Node status is {STATUS.get(n[5], n[5])}.", "CPULoad": n[6],
                 "PercentMemoryUsed": n[7], "ResponseTime": n[8], "PercentLoss": n[9],
                 "DetailsUrl": f"/Orion/NetPerfMon/NodeDetails.aspx?NetObject=N:{n[0]}"} for n in STATE["nodes"].values()]
    if table == "orion.npm.interfaces":
        cap = {n[0]: n[1] for n in STATE["nodes"].values()}
        return [{"InterfaceID": i[0], "NodeID": i[1], "NodeCaption": cap.get(i[1]), "Caption": i[2], "Status": i[3],
                 "InPercentUtil": i[4], "OutPercentUtil": i[5], "InErrorsToday": i[6]} for i in STATE["ifaces"].values()]
    if table == "orion.alertactive":
        return [{**a, "TriggeredDateTime": a["TriggeredDateTime"] or _now()} for a in STATE["alerts"]]
    return []


def _where(rows: list[dict], where: str, params: dict) -> list[dict]:
    if not where:
        return rows
    for cond in re.split(r"\s+AND\s+", where, flags=re.I):
        m = re.match(r"\s*(?:\w+\.)?(\w+)\s*(=|<>|!=|>=|<=|>|<|LIKE|IN)\s*(.+?)\s*$", cond, re.I)
        if not m:
            continue
        col, op, val = m.group(1), m.group(2).upper(), m.group(3).strip()
        if val.startswith("@"):
            val = params.get(val[1:])
        elif op == "IN":
            val = [v.strip().strip("'") for v in val.strip("()").split(",")]
        else:
            val = val.strip("'")

        def ok(r, col=col, op=op, val=val):
            x = next((v for k, v in r.items() if k.lower() == col.lower()), None)
            try:
                if op == "IN":
                    return str(x) in [str(v) for v in val]
                if op == "LIKE":
                    return re.fullmatch(str(val).replace("%", ".*"), str(x or ""), re.I) is not None
                a, b = (float(x), float(val)) if op in (">", "<", ">=", "<=") or str(val).replace(".", "").isdigit() else (str(x), str(val))
                return {"=": a == b, "<>": a != b, "!=": a != b, ">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b}[op]
            except (TypeError, ValueError):
                return False
        rows = [r for r in rows if ok(r)]
    return rows


def run(query: str, params: dict) -> list[dict]:
    m = re.search(r"\bFROM\s+([\w.]+)(?:\s+\w+)?(?:\s+WHERE\s+(.+?))?(?:\s+ORDER\s+BY\s+(.+))?$", " ".join(query.split()), re.I)
    if not m:
        raise HTTPException(400, "SWQL parse error (emulator understands SELECT ... FROM <entity> [WHERE ...])")
    rows = _where(_rows(m.group(1).lower()), m.group(2) or "", params)
    top = re.search(r"SELECT\s+TOP\s+(\d+)", query, re.I)
    return rows[: int(top.group(1))] if top else rows


@app.get("/SolarWinds/InformationService/v3/Json/Query")
def query_get(request: Request, query: str) -> dict:
    _auth(request)
    with LOCK:
        return {"results": run(query, dict(request.query_params))}


@app.post("/SolarWinds/InformationService/v3/Json/Query")
def query_post(request: Request, body: dict = Body(...)) -> dict:
    _auth(request)
    with LOCK:
        return {"results": run(body.get("query", ""), body.get("parameters") or {})}


# ------------------------------------------------------------------ lab controls (demo only)
@app.post("/lab/node/{caption}")
def set_node(caption: str, body: dict = Body(...)) -> dict:
    """Set a node's status (1 up, 2 down, 3 warning, 14 critical) and optionally loss/response, to stage scenarios."""
    with LOCK:
        for n in STATE["nodes"].values():
            if n[1] == caption:
                n[5] = int(body.get("status", n[5]))
                n[9] = float(body.get("loss", n[9]))
                n[8] = int(body.get("response_ms", n[8]))
                if n[5] in (2, 14, 12):
                    STATE["alerts"].append({"AlertActiveID": 5000 + len(STATE["alerts"]) + 1, "AlertObjectID": n[0],
                                            "Name": f"Node {STATUS[n[5]].lower()}", "EntityCaption": caption,
                                            "Severity": 2, "TriggeredDateTime": _now(),
                                            "TriggeredMessage": body.get("message", f"{caption} is {STATUS[n[5]]}")})
                return {"ok": True, "node": caption, "status": STATUS[n[5]]}
    raise HTTPException(404, "no such node")


@app.post("/lab/reset")
def reset() -> dict:
    with LOCK:
        STATE["nodes"] = {n[0]: list(n) for n in NODES}
        STATE["alerts"] = STATE["alerts"][:1]
    return {"ok": True}


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
