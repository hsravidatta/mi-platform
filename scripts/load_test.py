"""Scale check: create N synthetic running major incidents (default 200) and a war room of P people (default 60)
with M messages on one of them, then time the Cockpit endpoints that must stay fast at that size.

    python scripts/load_test.py --mis 200 --people 60 --messages 1500 [--base http://localhost:8000] [--clean]

Rows are tagged (number LOAD#######), so --clean removes exactly what this script created.
"""
from __future__ import annotations

import argparse
import os
import random
import statistics
import time

import httpx

from mi import db

STAGES = ["DECLARED", "INVESTIGATING", "INVESTIGATING", "MITIGATING", "MITIGATING", "MONITORING", "QUALIFYING"]
SERVICES = ["SAP Order-to-Cash", "Email", "Salesforce Sales Cloud", "Payroll", "VPN", "Customer portal", "Data warehouse",
            "Payments API", "Identity (Entra ID)", "Network core"]
TEAMS = ["SAP Basis", "SAP SD", "Integration (CPI)", "Salesforce", "Network", "Windows", "Linux", "Security", "Database",
         "Service Desk", "Comms", "Cloud platform"]
FIRST = "Aarav Ana Ben Chen Dana Elif Femi Gita Hugo Ines Jon Kofi Lena Mira Nina Omar Pia Raj Sara Tom Uma Vik Wen Yusuf Zoe".split()
LAST = "Ito Khan Lopez Meyer Novak Okoro Patel Quinn Rossi Silva Tanaka Usman Varga Weber Xu Young Zhou".split()


def clean() -> None:
    for t, col in (("mi_warroom_msg", "incident"), ("mi_warroom_member", "incident"), ("mi_event", "incident"),
                   ("mi_llm_call", "incident"), ("mi_incident", "number")):
        db.q(f"DELETE FROM {t} WHERE {col} LIKE 'LOAD%%' RETURNING 1")


def create(n_mis: int, people: int, messages: int, owner: str) -> str:
    rnd = random.Random(7)
    for i in range(n_mis):
        num = f"LOAD{i:07d}"
        mins = rnd.randint(5, 60 * 30)
        svc = rnd.sample(SERVICES, rnd.randint(1, 3))
        db.q("INSERT INTO mi_incident (number, title, priority, mode, stage, service, impacted_services, created_at, declared_at, owner, owner_name) "
             "VALUES (%s,%s,%s,'mi',%s,%s,%s, now() - make_interval(mins => %s), now() - make_interval(mins => %s), %s, %s) "
             "ON CONFLICT (number) DO NOTHING RETURNING 1",
             (num, f"{svc[0]} degraded — load test {i}", rnd.choice([1, 1, 2, 2, 2, 3]), rnd.choice(STAGES), svc[0], db.j(svc),
              mins, max(0, mins - 7), owner if i % 9 == 0 else None, owner if i % 9 == 0 else None))
        db.q("INSERT INTO mi_event (incident, actor_type, actor, kind, summary) VALUES (%s,'agent','agent-commander','state_change',"
             "%s) RETURNING 1", (num, "Stage → INVESTIGATING"))
        if i % 25 == 0:
            db.q("INSERT INTO mi_llm_call (incident, agent, alias, model, input_tokens, output_tokens, latency_ms) VALUES "
                 "(%s,'agent-comms','fast','mi-fast',%s,%s,%s) RETURNING 1", (num, rnd.randint(300, 900), rnd.randint(60, 200), rnd.randint(300, 1500)))
    big = "LOAD0000000"
    for p in range(people):
        name = f"{rnd.choice(FIRST)} {rnd.choice(LAST)} {p}"
        db.q("INSERT INTO mi_warroom_member (incident, name, team, role, status, joined_at) VALUES (%s,%s,%s,'sme',%s, now()) "
             "ON CONFLICT DO NOTHING RETURNING 1", (big, name, rnd.choice(TEAMS), "joined" if p % 3 else "invited"))
    with db.conn() as c, c.cursor() as cur:
        cur.executemany("INSERT INTO mi_warroom_msg (incident, author, team, source, text, tags) VALUES (%s,%s,%s,'cockpit',%s,'[]')",
                        [(big, f"Person {k % people}", rnd.choice(TEAMS), f"Load-test message {k}: checking {rnd.choice(SERVICES)}")
                         for k in range(messages)])
    return big


def timed(client: httpx.Client, path: str, runs: int = 5) -> tuple[float, int]:
    ts, size = [], 0
    for _ in range(runs):
        t0 = time.perf_counter()
        r = client.get(path)
        r.raise_for_status()
        ts.append((time.perf_counter() - t0) * 1000)
        size = len(r.content)
    return statistics.median(ts), size


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mis", type=int, default=200)
    ap.add_argument("--people", type=int, default=60)
    ap.add_argument("--messages", type=int, default=1500)
    ap.add_argument("--base", default=os.environ.get("MI_BASE", "http://localhost:8000"))
    ap.add_argument("--user", default="priya.nair")
    ap.add_argument("--password", default=os.environ.get("LOAD_PASSWORD", ""))
    ap.add_argument("--clean", action="store_true")
    a = ap.parse_args()
    clean()
    if a.clean:
        print("cleaned")
        return
    t0 = time.perf_counter()
    big = create(a.mis, a.people, a.messages, a.user)
    print(f"created {a.mis} MIs, {a.people}-person war room with {a.messages} messages on {big} in {time.perf_counter() - t0:.1f}s")
    with httpx.Client(base_url=a.base, timeout=60, follow_redirects=True) as c:
        c.post("/login", data={"username": a.user, "password": a.password})
        for path in ["/api/dashboard", "/api/badges", "/api/mis?view=all", "/api/mis?view=all&sort=opened&dir=asc",
                     "/api/mis?view=all&q=Payroll", "/api/mis?view=mine", "/api/mis?view=unassigned&page=3",
                     f"/api/mi/{big}", f"/api/mi/{big}/warroom/messages?before=200&limit=100",
                     "/api/approvals?status=pending", "/api/me/ai-usage", "/api/admin/ai-usage"]:
            ms, size = timed(c, path)
            print(f"{ms:8.0f} ms  {size / 1024:7.1f} KB  {path}")


if __name__ == "__main__":
    main()
