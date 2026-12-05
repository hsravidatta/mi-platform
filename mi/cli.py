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


async def start_pollers() -> None:
    client = await Client.connect(settings.temporal_host, namespace=settings.temporal_namespace)
    for _ in range(60):   # a fresh Temporal server needs a few seconds before it accepts workflows
        try:
            await client.count_workflows()
            break
        except Exception:
            await asyncio.sleep(2)
    now = dt.datetime.now(dt.timezone.utc)
    itsm_wm = (now - dt.timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    ops_wm = (now - dt.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.%f 0000")
    for wf, wid, arg in (("ITSMSyncWorkflow", "itsm-sync", itsm_wm), ("OpsRampPollWorkflow", "opsramp-poll", ops_wm),
                         ("HealthCheckWorkflow", "health-check", None), ("TeamsSyncWorkflow", "teams-sync", None)):
        try:
            args = [arg] if arg is not None else []
            await client.start_workflow(wf, *args, id=wid, task_queue=settings.task_queue)
            print(f"started {wid}")
        except RPCError as exc:
            print(f"{wid}: {exc.message if hasattr(exc, 'message') else exc}")
        except Exception as exc:  # WorkflowAlreadyStartedError
            print(f"{wid}: already running ({type(exc).__name__})")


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
    adm.add_argument("action", choices=["set-password", "grant-admin", "revoke-admin", "enable", "list"])
    adm.add_argument("login", nargs="?")
    adm.add_argument("password", nargs="?")
    sub.add_parser("health", help="run all connection checks once and print them")
    a = p.parse_args()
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
