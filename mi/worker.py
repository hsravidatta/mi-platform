"""Temporal worker: runs workflows and activities (stateless; run several for resilience)."""
from __future__ import annotations

import asyncio
import os
import logging
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from mi import db
from mi.config import settings
from mi.workflows import activities, workflows


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db.init_schema()
    from mi import runtime
    runtime.start_refresher()
    from mi import datastore, telemetry
    telemetry.setup("worker")
    datastore.listen_for_restart(settings.redis_url, "worker")
    from mi import startup
    client = await startup.wait_async("Temporal", lambda: Client.connect(
        settings.temporal_host, namespace=settings.temporal_namespace, interceptors=telemetry.temporal_interceptors()))
    ACT = int(os.environ.get("WORKER_ACTIVITIES", "64"))      # concurrent activities per worker replica
    worker = Worker(client, task_queue=settings.task_queue, workflows=workflows.ALL, activities=activities.ALL,
                    activity_executor=ThreadPoolExecutor(ACT), max_concurrent_activities=ACT,
                    max_concurrent_workflow_tasks=int(os.environ.get("WORKER_WORKFLOW_TASKS", "100")))
    logging.info("worker started on task queue %s", settings.task_queue)

    async def keep_pollers() -> None:
        """Pollers (ServiceNow intake, OpsRamp, health, Teams) must always run: start any that are missing, now and
        every 5 minutes, so a failed bootstrap or a terminated poller heals itself."""
        from mi.cli import ensure_pollers
        await asyncio.sleep(5)
        while True:
            try:
                res = await ensure_pollers(client, quiet=True)
                started = [k for k, v in res.items() if v == "started"]
                if started:
                    logging.info("pollers started: %s", ", ".join(started))
            except Exception as exc:
                logging.warning("could not check pollers: %s", exc)
            await asyncio.sleep(300)

    await asyncio.gather(worker.run(), keep_pollers())


if __name__ == "__main__":
    asyncio.run(main())
