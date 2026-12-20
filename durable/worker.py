"""Runs the workflow and its steps for one service. Safe to kill at any time."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from temporalio.worker import Worker

from durable.activities import IncidentActivities
from durable.client import ADDRESS, connect, queue
from durable.workflow import IncidentWorkflow
from ops.cluster import AGENT_KUBECONFIG, VAR, Cluster
from ops.faults import FaultyCluster


async def main(activities=IncidentActivities) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", default="shop-1")
    parser.add_argument("--address", default=ADDRESS)
    parser.add_argument("--crash", default="", help="stop this worker around the rollback; see ops/faults.py")
    parser.add_argument("--approvers", type=Path, default=VAR / "approvers.json")
    parser.add_argument("--audit", type=Path, default=VAR / "audit.jsonl")
    args = parser.parse_args()

    steps = activities(FaultyCluster(Cluster(AGENT_KUBECONFIG, timeout=5), args.crash), args.approvers, args.audit)
    with ThreadPoolExecutor(4) as pool:
        worker = Worker(
            await connect(args.address), task_queue=queue(args.service), workflows=[IncidentWorkflow],
            activities=steps.all(), activity_executor=pool,
        )
        print(f"worker ready for {args.service}", flush=True)
        await worker.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
