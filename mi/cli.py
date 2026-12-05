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
    for wf, wid, arg in (("ITSMSyncWorkflow", "itsm-sync", itsm_wm), ("OpsRampPollWorkflow", "opsramp-poll", ops_wm)):
        try:
            await client.start_workflow(wf, arg, id=wid, task_queue=settings.task_queue)
            print(f"started {wid}")
        except RPCError as exc:
            print(f"{wid}: {exc.message if hasattr(exc, 'message') else exc}")
        except Exception as exc:  # WorkflowAlreadyStartedError
            print(f"{wid}: already running ({type(exc).__name__})")


def reset() -> None:
    from mi.lab import labctl
    try:
        labctl.reset()
    except Exception as exc:
        print("lab reset failed:", exc)
    db.q("TRUNCATE mi_event, mi_incident, mi_approval, mi_summary, mi_tool_call, mi_api_call, opsramp_alert, "
         "mi_warroom_member, mi_warroom_msg, mi_report")
    from mi import history
    history.seed_history()
    import redis
    r = redis.Redis.from_url(settings.redis_url)
    for k in r.scan_iter("corr:*"):
        r.delete(k)
    print("reset done (terminate running workflows from the Temporal UI or: temporal workflow terminate --query ...)")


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
    a = p.parse_args()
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


if __name__ == "__main__":
    main()
