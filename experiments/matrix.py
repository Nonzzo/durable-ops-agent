"""Milestone 2: stop three agents at the same points around a rollback, many times, and count the damage.

naive            saves progress to a file, runs `kubectl rollout undo`
temporal + undo  the Temporal workflow, running `kubectl rollout undo`
durable          the Temporal workflow, with the guarded rollback
"""

import argparse
import asyncio
import json
import random
import shutil
import signal
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from durable.client import start_incident
from durable.models import Alert
from experiments.approver import Approver
from experiments.durable_crash import deployment, rollback_attempts, worker
from experiments.rollback_crash import GOOD, break_service
from ops.cluster import ADMIN_KUBECONFIG, VAR, Cluster
from ops.service import COPIES, settles_to
from ops.setup import issue_agent_kubeconfig

AGENTS = ("naive", "temporal + undo", "durable")
# How long after the trigger the kill may land. A rollback command takes 30 to 100 ms.
POINTS = {"none": None, "before-rollback": None, "during-rollback": 0.1, "after-rollback": None,
          "during-verify": 3.0, "pause-rollback": None}
RESULTS = Path(__file__).resolve().parent.parent / "results"
RESTART_DELAY = 2


async def stopped(process: subprocess.Popen, paused: bool) -> None:
    """Wait until the fault has happened, and fail the trial if something else ended the process."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            if process.returncode == -signal.SIGKILL and not paused:
                return
            raise RuntimeError(f"expected the fault, got exit code {process.returncode}")
        if paused:
            state = subprocess.run(["ps", "-o", "state=", "-p", str(process.pid)], capture_output=True, text=True).stdout
            if state.startswith("T"):
                return
        await asyncio.sleep(0.05)
    raise RuntimeError("the fault never happened")


async def finish(process: subprocess.Popen, timeout: float) -> int | None:
    try:
        return await asyncio.wait_for(asyncio.to_thread(process.wait, timeout), timeout + 1)
    except (subprocess.TimeoutExpired, TimeoutError):
        return None


async def run_naive(copy: int, fault: str, log) -> tuple[str, int | None]:
    journal = VAR / f"journal-{copy}.json"
    journal.unlink(missing_ok=True)
    command = [sys.executable, "-m", "naive.agent", "--copy", str(copy), "--journal", str(journal)]
    said = {0: "fixed", 1: "not fixed", None: "nothing"}
    started = [subprocess.Popen([*command, "--crash", fault], stdout=log, stderr=log)]
    try:
        if fault:
            paused = fault.startswith("pause")
            await stopped(started[0], paused)
            await asyncio.sleep(RESTART_DELAY)
            started.append(subprocess.Popen(command, stdout=log, stderr=log))
            code = await finish(started[1], 90)
            if paused:
                started[0].send_signal(signal.SIGCONT)
                await finish(started[0], 90)
        else:
            code = await finish(started[0], 90)
        return said.get(code, "error"), None
    finally:
        for process in started:
            process.kill()
            process.wait()


async def run_temporal(copy: int, fault: str, log, client, address: str, module: str,
                       approver: Approver) -> tuple[str, int]:
    service = f"shop-{copy}"
    started = [worker(service, address, fault, log, module)]
    try:
        handle = await start_incident(client, Alert(service=service))
        approved = asyncio.create_task(approver.approve(handle))
        paused = fault.startswith("pause")
        if fault:
            await stopped(started[0], paused)
            await asyncio.sleep(RESTART_DELAY)
            started.append(worker(service, address, "", log, module))
        try:
            outcome = await asyncio.wait_for(handle.result(), 150)
            await approved
            said = {"resolved": "fixed", "needs_human": "not fixed"}.get(outcome.status, outcome.status)
        except TimeoutError:
            said = "nothing"
            await handle.terminate("the trial ran out of time")
        if paused:
            started[0].send_signal(signal.SIGCONT)
            await asyncio.sleep(5)
        return said, await rollback_attempts(handle)
    finally:
        for process in started:
            process.kill()
            process.wait()


async def trial(cluster: Cluster, env, approver: Approver, agent: str, point: str, delay: float | None, copy: int) -> dict:
    service = f"shop-{copy}"
    await asyncio.to_thread(break_service, cluster, copy)
    before = await asyncio.to_thread(deployment, cluster, service)
    fault = "" if point == "none" else point if delay is None else f"{point}:{delay:.3f}"
    with open(VAR / f"matrix-{copy}.log", "w") as log:
        if agent == "naive":
            said, attempts = await run_naive(copy, fault, log)
        else:
            module = "durable.worker" if agent == "durable" else "experiments.undo_worker"
            address = env.client.service_client.config.target_host
            said, attempts = await run_temporal(copy, fault, log, env.client, address, module, approver)
    after = await asyncio.to_thread(deployment, cluster, service)
    healthy = after["spec"]["template"]["spec"]["containers"][0]["image"] == GOOD
    if not await asyncio.to_thread(settles_to, copy, healthy):
        raise RuntimeError("traffic does not match the deployed image")
    return {"agent": agent, "point": point, "delay": delay, "said": said, "attempts": attempts,
            "changes": after["metadata"]["generation"] - before["metadata"]["generation"],
            "final": "good" if healthy else "bad"}


def summarise(results: list[dict]) -> str:
    groups = defaultdict(list)
    for r in results:
        groups[r["agent"], r["point"]].append(r)
    lines = ["| Stopped | Agent | Trials | Changed twice | Broken version left running | Said fixed, but broken | No answer |",
             "|---|---|---|---|---|---|---|"]
    for point in POINTS:
        for agent in AGENTS:
            if group := groups.get((agent, point)):
                broken = [r for r in group if r["final"] == "bad"]
                lines.append(f"| {point} | {agent} | {len(group)} | {sum(r['changes'] > 1 for r in group)} | {len(broken)} "
                             f"| {sum(r['said'] == 'fixed' for r in broken)} | {sum(r['said'] == 'nothing' for r in group)} |")
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trials", type=int, default=1, help="trials for each agent at each point")
    parser.add_argument("--agent", choices=AGENTS, help="only this agent")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()

    chance = random.Random(args.seed)
    plan = [(agent, point, window and round(chance.uniform(0, window), 3))
            for _ in range(args.trials) for point, window in POINTS.items() for agent in AGENTS if args.agent in (None, agent)]
    chance.shuffle(plan)  # so that load on the laptop affects every agent alike
    total = len(plan)
    cluster = Cluster(ADMIN_KUBECONFIG)
    issue_agent_kubeconfig(cluster)
    approver = Approver()
    RESULTS.mkdir(exist_ok=True)
    output = RESULTS / f"matrix-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    results, failed = [], []

    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
    ) as env:
        async def lane(copy: int) -> None:
            while plan:
                agent, point, delay = plan.pop()
                try:
                    result = await trial(cluster, env, approver, agent, point, delay, copy)
                except Exception as error:  # a trial that could not be judged is reported, never counted as a pass
                    failed.append(f"{agent}, {point}: {error}")
                    continue
                results.append(result)
                with output.open("a") as file:
                    file.write(json.dumps(result) + "\n")

        await asyncio.gather(*(lane(copy) for copy in COPIES))

    print(summarise(results))
    print(f"\n{len(results)} of {total} trials judged, saved to {output.relative_to(RESULTS.parent)}")
    for problem in failed:
        print(f"not judged: {problem}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
