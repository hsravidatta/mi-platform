"""mi CLI.

  mi init-db                 create tables
  mi seed                    seed ServiceNow (PDI or mock) with synthetic CMDB + history
  mi start-pollers           start ITSMSync + OpsRampPoll workflows in Temporal (idempotent)
  mi scenario run S3         run the hero scenario timeline
  mi reset                   clear demo state (lab, local tables; ServiceNow demo records are left as history)
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging

from temporalio.client import Client
from temporalio.service import RPCError

from mi import db, seed
from mi.config import settings


POLLERS = (("ITSMSyncWorkflow", "itsm-sync"), ("OpsRampPollWorkflow", "opsramp-poll"),
           ("HealthCheckWorkflow", "health-check"), ("TeamsSyncWorkflow", "teams-sync"), ("CommsWorkflow", "comms-cadence"),
           ("AwxCatalogWorkflow", "awx-catalog"))


async def ensure_pollers(client: Client | None = None, quiet: bool = False) -> dict[str, str]:
    """Start every polling workflow that is not running (idempotent). A poller that failed, was terminated or
    never started is started again. Called by `mi start-pollers`, by each worker at start-up and every few minutes,
    and by Admin → Integrations → ServiceNow → Test & health → Start pollers."""
    client = client or await Client.connect(settings.temporal_host, namespace=settings.temporal_namespace)
    for _ in range(60):   # a fresh Temporal server needs a few seconds before it accepts workflows
        try:
            await client.count_workflows()
            break
        except Exception:
            await asyncio.sleep(2)
    now = dt.datetime.now(dt.timezone.utc)
    args = {"itsm-sync": [(now - dt.timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")],
            "opsramp-poll": [(now - dt.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.%f 0000")]}
    out: dict[str, str] = {}
    for wf, wid in POLLERS:
        try:
            await client.start_workflow(wf, *args.get(wid, []), id=wid, task_queue=settings.task_queue)
            out[wid] = "started"
        except Exception as exc:  # WorkflowAlreadyStartedError when it is running: fine
            out[wid] = "running" if "AlreadyStarted" in type(exc).__name__ or "already" in str(exc).lower() \
                else f"error: {exc}"
        if not quiet:
            print(f"{wid}: {out[wid]}")
    return out


async def start_pollers() -> None:
    await ensure_pollers()


def _close_demo_incidents() -> None:
    """The MI intake agent sweeps every open major incident in ServiceNow, so a demo MI left open there would come
    back after a reset. Close the ones this platform was running (and their children) before forgetting them."""
    try:
        rows = db.q("SELECT number, sys_id FROM mi_incident WHERE sys_id IS NOT NULL AND stage <> 'RESOLVED'")
    except Exception:
        return
    if not rows:
        return
    from mi.clients.servicenow import ServiceNow
    sn = ServiceNow()
    for r in rows:
        try:
            sn.update("incident", r["sys_id"], {"state": "7", "close_code": "Closed/Resolved by Caller",
                                                "close_notes": "Closed by MI platform demo reset",
                                                "work_notes": "[MI-AI] Demo reset: closed so it is not picked up again."})
        except Exception as exc:
            print(f"could not close {r['number']} in ServiceNow: {exc}")


def reset() -> None:
    from mi.lab import labctl
    try:
        labctl.reset()
    except Exception as exc:
        print("lab reset failed:", exc)
    _close_demo_incidents()
    db.q("TRUNCATE mi_event, mi_incident, mi_approval, mi_summary, mi_tool_call, mi_api_call, opsramp_alert, "
         "mi_warroom_member, mi_warroom_msg, mi_report, mi_teams_binding, mi_teams_meeting, mi_teams_outbox, mi_transcript")
    try:
        import httpx
        httpx.post(settings.graph_url.rstrip("/").removesuffix("/v1.0") + "/lab/reset", timeout=5)
    except Exception:
        pass
    try:                                          # AWX emulator: lab services back to running; run history cleared
        from mi import runtime
        from mi.clients.awx import mode
        db.q("TRUNCATE mi_rem_run")
        if mode() == "emulator":
            import httpx
            httpx.post(str(runtime.get("awx_url") or "http://localhost:8900").rstrip("/") + "/_lab/reset", timeout=5)
    except Exception:
        pass
    from mi import history
    history.seed_history()
    import redis
    r = redis.Redis.from_url(settings.redis_url)
    for k in r.scan_iter("corr:*"):
        r.delete(k)
    print("reset done (terminate running workflows from the Temporal UI or: temporal workflow terminate --query ...)")


def admin_cmd(action: str, login: str | None, password: str | None) -> None:
    import getpass

    from mi import runtime
    if action == "list":
        for u in db.q("SELECT login, name, role, admin, enabled FROM mi_user ORDER BY login"):
            print(f"{u['login']:20} {u['name']:22} {u['role']:15} {'admin' if u['admin'] else '':6} "
                  f"{'enabled' if u['enabled'] else 'DISABLED'}")
        return
    if not login or not db.q1("SELECT 1 AS x FROM mi_user WHERE login=%s", (login,)):
        raise SystemExit(f"unknown login {login!r} (mi admin list)")
    if action == "set-password":
        pw = password or getpass.getpass(f"New password for {login}: ")
        if len(pw) < 10:
            raise SystemExit("use at least 10 characters")
        db.q("UPDATE mi_user SET password_hash=%s, enabled=true, updated_at=now() WHERE login=%s",
             (runtime.hash_password(pw), login))
    elif action in ("grant-admin", "revoke-admin"):
        db.q("UPDATE mi_user SET admin=%s, updated_at=now() WHERE login=%s", (action == "grant-admin", login))
    elif action == "enable":
        db.q("UPDATE mi_user SET enabled=true, updated_at=now() WHERE login=%s", (login,))
    runtime.audit("cli (host shell)", "user", login, action)
    print(f"{action}: {login} done")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="mi")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    sub.add_parser("seed")
    sub.add_parser("start-pollers")
    sc = sub.add_parser("scenario")
    sc.add_argument("action", choices=["run"])
    sc.add_argument("name", default="S3", nargs="?")
    sub.add_parser("reset")
    adm = sub.add_parser("admin", help="break-glass user management (when nobody can open Admin)")
    adm.add_argument("action", choices=["set-password", "grant-admin", "revoke-admin", "enable", "list", "datastore-reset"])
    adm.add_argument("login", nargs="?")
    adm.add_argument("password", nargs="?")
    sub.add_parser("health", help="run all connection checks once and print them")
    pr = sub.add_parser("probe", help="liveness/readiness probe for containers: database (and Temporal); exit 0 = ready")
    pr.add_argument("--temporal", action="store_true", help="also check the Temporal frontend")
    a = p.parse_args()
    if a.cmd == "probe":                                    # no schema init, no logging noise: a probe must be fast
        from mi import readiness
        res = readiness.check(temporal=a.temporal, redis=False)
        print(" ".join(f"{k}={'ok' if v['ok'] else 'FAIL'}" for k, v in res["checks"].items()))
        raise SystemExit(0 if res["ok"] else 1)
    if a.cmd == "admin" and a.action == "datastore-reset":     # before anything touches the database
        from mi import datastore
        datastore.reset()
        print(f"Database/cache settings saved in Admin removed ({datastore.path()}); .env (PG_DSN, REDIS_URL) applies "
              "after the services restart.")
        return
    if a.cmd not in ("init-db",):
        try:
            from mi import runtime
            runtime.init()
            runtime.apply()          # use settings saved in the Cockpit (e.g. ServiceNow PDI) for seed etc.
        except Exception as exc:
            logging.warning("saved settings not applied: %s", exc)
    if a.cmd == "init-db":
        db.init_schema()
    elif a.cmd == "seed":
        db.init_schema()
        seed.seed()
    elif a.cmd == "start-pollers":
        asyncio.run(start_pollers())
    elif a.cmd == "scenario":
        from mi.scenario import SCENARIOS
        asyncio.run(SCENARIOS[a.name]())
    elif a.cmd == "reset":
        reset()
    elif a.cmd == "admin":
        admin_cmd(a.action, a.login, a.password)
    elif a.cmd == "health":
        from mi import health
        for r in health.run_all():
            print(f"{r['status']:5} {r['name']}: {r['message']}")


if __name__ == "__main__":
    main()
