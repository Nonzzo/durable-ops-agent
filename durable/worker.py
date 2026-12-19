"""Runs the workflow and its steps for one service. Safe to kill at any time."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor

from temporalio.worker import Worker

from durable.activities import IncidentActivities
from durable.client import ADDRESS, connect, queue
from durable.workflow import IncidentWorkflow
from ops.cluster import AGENT_KUBECONFIG, Cluster
from ops.faults import FaultyCluster


async def main(activities=IncidentActivities) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", default="shop-1")
    parser.add_argument("--address", default=ADDRESS)
    parser.add_argument("--crash", default="", help="stop this worker around the rollback; see ops/faults.py")
    args = parser.parse_args()

    steps = activities(FaultyCluster(Cluster(AGENT_KUBECONFIG, timeout=5), args.crash))
    with ThreadPoolExecutor(4) as pool:
        worker = Worker(
            await connect(args.address), task_queue=queue(args.service), workflows=[IncidentWorkflow],
            activities=[steps.investigate, steps.propose, steps.apply_rollback, steps.verify], activity_executor=pool,
        )
        print(f"worker ready for {args.service}", flush=True)
        await worker.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
