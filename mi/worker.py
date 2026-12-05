"""Temporal worker: runs workflows and activities (stateless; run several for resilience)."""
from __future__ import annotations

import asyncio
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
    client = await Client.connect(settings.temporal_host, namespace=settings.temporal_namespace)
    worker = Worker(client, task_queue=settings.task_queue, workflows=workflows.ALL, activities=activities.ALL,
                    activity_executor=ThreadPoolExecutor(32), max_concurrent_activities=32)
    logging.info("worker started on task queue %s", settings.task_queue)
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
