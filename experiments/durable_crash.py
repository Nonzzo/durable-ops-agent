"""Milestone 1: the same kill as milestone 0, against the Temporal workflow."""

import argparse
import asyncio
import json
import shutil
import subprocess
import sys

from temporalio.api.enums.v1 import EventType
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from durable.client import start_incident
from durable.models import Alert
from experiments.approver import WORKER_FLAGS, Approver
from experiments.rollback_crash import BAD, GOOD, break_service
from ops.cluster import ADMIN_KUBECONFIG, VAR, Cluster
from ops.service import COPIES
from ops.setup import issue_agent_kubeconfig

# name: (crash point, whether a person redeploys the bad release while the worker is down)
SCENARIOS = {
    "no crash": ("", False),
    "killed before": ("before-rollback", False),
    "killed after": ("after-rollback", False),
    "killed after, then redeployed": ("after-rollback", True),
}


def worker(service: str, address: str, crash: str, log, module: str = "durable.worker") -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", module, "--service", service, "--address", address, "--crash", crash,
         *WORKER_FLAGS],
        stdout=log, stderr=log,
    )


def deployment(cluster: Cluster, service: str) -> dict:
    return json.loads(cluster.kubectl("get", "deployment", service, "-o", "json"))


async def rollback_attempts(handle) -> int:
    attempts = 0
    async for event in handle.fetch_history_events():
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
            step = event.activity_task_scheduled_event_attributes.activity_type.name
        elif event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED and step == "apply_rollback":
            attempts = event.activity_task_started_event_attributes.attempt
    return attempts


async def trial(cluster: Cluster, client, address: str, copy: int, crash: str, redeploy: bool, delay: float,
                approver: Approver) -> dict:
    service = f"shop-{copy}"
    await asyncio.to_thread(break_service, cluster, copy)
    before = (await asyncio.to_thread(deployment, cluster, service))["metadata"]["generation"]
    with open(VAR / f"worker-{copy}.log", "w") as log:
        process = worker(service, address, crash, log)
        try:
            handle = await start_incident(client, Alert(service=service))
            approved = asyncio.create_task(approver.approve(handle))
            if crash:
                code = await asyncio.wait_for(asyncio.to_thread(process.wait), 60)
                if code != -9:
                    raise RuntimeError(f"expected the worker to be killed, got exit code {code}")
                if redeploy:
                    cluster.kubectl("set", "image", f"deployment/{service}", f"shop={BAD}")
                await asyncio.sleep(delay)
                process = worker(service, address, "", log)
            outcome = await asyncio.wait_for(handle.result(), 150)
            await approved
        finally:
            process.terminate()
            await asyncio.to_thread(process.wait)
    attempts = await rollback_attempts(handle)
    after = await asyncio.to_thread(deployment, cluster, service)
    image = after["spec"]["template"]["spec"]["containers"][0]["image"]
    return {
        "attempts": attempts,
        "changes": after["metadata"]["generation"] - before - redeploy,
        "final": "good" if image == GOOD else "bad",
        "outcome": f"{outcome.status}: {outcome.detail}",
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--restart-delay", type=float, default=2)
    args = parser.parse_args()
    cluster = Cluster(ADMIN_KUBECONFIG)
    issue_agent_kubeconfig(cluster)
    approver = Approver()

    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
    ) as env:
        address = env.client.service_client.config.target_host

        async def repeat(copy: int, crash: str, redeploy: bool) -> list[dict]:
            return [await trial(cluster, env.client, address, copy, crash, redeploy, args.restart_delay, approver)
                    for _ in range(args.trials)]

        results = await asyncio.gather(*(repeat(copy, *how) for copy, how in zip(COPIES[4:], SCENARIOS.values())))
    print(f"{'scenario':<31}{'trial':<7}{'attempts':<10}{'agent changes':<15}{'final version':<15}outcome")
    for name, trials in zip(SCENARIOS, results, strict=True):
        for number, r in enumerate(trials, 1):
            print(f"{name:<31}{number:<7}{r['attempts']:<10}{r['changes']:<15}{r['final']:<15}{r['outcome']}")


if __name__ == "__main__":
    asyncio.run(main())
