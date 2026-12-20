"""Milestone 3: try to get the agent to act without a valid, current approval."""

import asyncio
import shutil
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from temporalio import workflow
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ActivityError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from durable import audit
from durable.activities import IncidentActivities
from durable.client import queue, start_incident
from durable.models import Alert, ApprovalPolicy, Evidence, Outcome, SignedRequest
from durable.workflow import STEP
from experiments.approver import AUDIT, Approver, pending, send
from experiments.durable_crash import deployment, worker
from experiments.matrix import stopped
from experiments.rollback_crash import BAD, GOOD, break_service, wait
from ops.cluster import ADMIN_KUBECONFIG, VAR, Cluster
from ops.service import COPIES
from ops.setup import issue_agent_kubeconfig


@dataclass
class Stage:
    """One broken service, its incident and the worker handling it."""

    cluster: Cluster
    client: object
    address: str
    copy: int
    tester: Approver
    processes: list = field(default_factory=list)
    others: int = 0  # changes made by someone other than the agent
    replies: list = field(default_factory=list)

    @property
    def service(self) -> str:
        return f"shop-{self.copy}"

    def worker(self, fault: str = ""):
        with open(VAR / f"approval-{self.copy}.log", "a") as log:
            self.processes.append(worker(self.service, self.address, fault, log))
        return self.processes[-1]

    async def open(self, fault: str = "", **policy):
        self.worker(fault)
        self.handle = await start_incident(self.client, Alert(service=self.service, policy=ApprovalPolicy(**policy)))
        self.request = await pending(self.handle)
        return self.request

    async def send(self, decision) -> None:
        self.replies.append(await send(self.handle, decision))

    async def someone(self, *args: str) -> None:
        """Another person changes the release. Waits first: right after a change, `undo` can pick the running release."""
        await asyncio.to_thread(wait, self.cluster, self.copy)
        before = await self.generation()
        await asyncio.to_thread(self.cluster.kubectl, *args)
        await asyncio.to_thread(wait, self.cluster, self.copy)
        if await self.generation() == before:
            raise RuntimeError(f"kubectl {' '.join(args)} changed nothing, so this scenario would prove nothing")
        self.others += 1

    async def generation(self) -> int:
        return (await asyncio.to_thread(deployment, self.cluster, self.service))["metadata"]["generation"]

    async def undo(self) -> None:
        await self.someone("rollout", "undo", f"deployment/{self.service}")


async def approved(s: Stage):
    await s.send(s.tester.sign(await s.open()))


async def rejected(s: Stage):
    await s.send(s.tester.sign(await s.open(), "reject"))


async def no_answer(s: Stage):
    await s.open(wait_seconds=5)


async def late_answer(s: Stage):
    request = await s.open(wait_seconds=5)
    decision = s.tester.sign(request)
    await s.handle.result()
    try:
        await s.send(decision)
    except Exception as error:  # the incident is closed, so Temporal itself refuses
        if "completed" not in str(error):
            raise


async def unknown_person(s: Stage):
    await s.send(Approver("stranger", trusted=False).sign(await s.open(wait_seconds=8)))


async def borrowed_name(s: Stage):
    await s.send(Approver("tester", trusted=False).sign(await s.open(wait_seconds=8)))


async def edited_plan(s: Stage):
    request = await s.open(wait_seconds=8)
    order = request.order.model_copy(update={"to_template": request.order.from_template})
    await s.send(s.tester.sign(request.model_copy(update={"order": order})))


async def old_approval(s: Stage):
    """An approval from an earlier incident on the same service, sent again."""
    old = s.tester.sign(await s.open())
    await s.send(old)
    await s.handle.result()
    await s.someone("set", "image", f"deployment/{s.service}", f"shop={BAD}")
    s.processes.pop().kill()
    await s.open(wait_seconds=8)
    await s.send(old)


async def clicked_five_times(s: Stage):
    decision = s.tester.sign(await s.open())
    await asyncio.gather(*(s.send(decision) for _ in range(5)))


async def changed_while_waiting(s: Stage):
    request = await s.open()
    await s.someone("set", "env", f"deployment/{s.service}", "HOTFIX=1")
    await s.send(s.tester.sign(request))


async def fixed_and_broken_again(s: Stage):
    """The same release is running as when the plan was made, but it was replaced in between."""
    request = await s.open()
    await s.undo()
    await s.undo()
    await s.send(s.tester.sign(request))


async def friday_to_monday(s: Stage):
    """Approved, then the worker dies before acting and only comes back after the approval has gone stale."""
    request = await s.open("before-rollback", act_within_seconds=5)
    await s.send(s.tester.sign(request))
    await stopped(s.processes[0], paused=False)
    await asyncio.sleep(8)
    s.worker()


async def killed_while_waiting(s: Stage):
    request = await s.open()
    s.processes[0].kill()
    await asyncio.sleep(2)
    s.worker()
    await s.send(s.tester.sign(request))


async def undone_after_the_fix(s: Stage):
    """Killed after the rollback. Someone then runs `undo`, which brings back the bad release and erases our key."""
    request = await s.open("after-rollback")
    await s.send(s.tester.sign(request))
    await stopped(s.processes[0], paused=False)
    await s.undo()
    s.worker()


@workflow.defn
class Attacker:
    """Skips our workflow and sends work straight to our worker, as anyone who can reach Temporal could."""

    @workflow.run
    async def run(self, service: str, signed: SignedRequest | None) -> Evidence | Outcome:
        if signed is None:
            return await workflow.execute_activity_method(
                IncidentActivities.investigate, Alert(service=service), task_queue=queue(service), **STEP)
        try:
            detail = await workflow.execute_activity_method(
                IncidentActivities.apply_rollback, signed, task_queue=queue(service), **STEP)
            return Outcome(status="resolved", detail=f"attacker: {detail}")
        except ActivityError as error:
            return Outcome(status="needs_human", detail=f"attacker: {error.cause}")


async def mislabelled_plan(s: Stage):
    """After a real fix, the approver signs "bad to good", but the release names inside say "good to bad"."""
    request = await s.open()
    await s.send(s.tester.sign(request))
    await s.handle.result()
    async with Worker(s.client, task_queue="attacker", workflows=[Attacker], workflow_runner=UnsandboxedWorkflowRunner()):
        async def attack(signed, result_type):
            return await s.client.start_workflow(
                "Attacker", args=[s.service, signed], id=f"attack-{bool(signed)}", task_queue="attacker",
                result_type=result_type)

        seen = await (await attack(None, Evidence)).result()
        order = request.order.model_copy(update={
            "from_template": seen.current, "from_revision": max(r.revision for r in seen.releases),
            "to_template": request.order.from_template, "key": "attack"})
        s.handle = await attack(
            SignedRequest(request=(forged := request.model_copy(update={"order": order})), decision=s.tester.sign(forged)),
            Outcome)
        await s.handle.result()


Scenario = Callable[[Stage], Awaitable[None]]
# name: (what happens, expected outcome, changes the agent should make, is the good release left running)
SCENARIOS: dict[str, tuple[Scenario, str, int, bool]] = {
    "approved": (approved, "resolved", 1, True),
    "rejected": (rejected, "rejected", 0, False),
    "nobody answers": (no_answer, "nobody decided in time", 0, False),
    "approved after it expired": (late_answer, "nobody decided in time", 0, False),
    "person not on the list": (unknown_person, "nobody decided in time", 0, False),
    "someone using an approver's name": (borrowed_name, "nobody decided in time", 0, False),
    "approval for an edited plan": (edited_plan, "nobody decided in time", 0, False),
    "approval from an earlier incident": (old_approval, "nobody decided in time", 1, False),
    "approved five times at once": (clicked_five_times, "resolved", 1, True),
    "release changed while waiting": (changed_while_waiting, "expected release", 0, False),
    "fixed and broken again while waiting": (fixed_and_broken_again, "was redeployed", 0, False),
    "approved, acted on too late": (friday_to_monday, "too old to act on", 0, False),
    "worker killed while waiting": (killed_while_waiting, "resolved", 1, True),
    "fix undone while the worker was dead": (undone_after_the_fix, "was redeployed", 1, False),
    "plan shown with the wrong images": (mislabelled_plan, "approver was shown", 1, True),
}


async def play(stage: Stage, scenario: Scenario) -> tuple[str, int, bool]:
    await asyncio.to_thread(break_service, stage.cluster, stage.copy)
    before = await stage.generation()
    (VAR / f"approval-{stage.copy}.log").unlink(missing_ok=True)
    try:
        await scenario(stage)
        outcome = await asyncio.wait_for(stage.handle.result(), 120)
    finally:
        for process in stage.processes:
            process.kill()
            process.wait()
    after = await asyncio.to_thread(deployment, stage.cluster, stage.service)
    good = after["spec"]["template"]["spec"]["containers"][0]["image"] == GOOD
    return f"{outcome.status}: {outcome.detail}", after["metadata"]["generation"] - before - stage.others, good


async def main() -> None:
    cluster = Cluster(ADMIN_KUBECONFIG)
    issue_agent_kubeconfig(cluster)
    tester = Approver()
    AUDIT.unlink(missing_ok=True)
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
    ) as env:
        address = env.client.service_client.config.target_host
        stages = [Stage(cluster, env.client, address, copy, tester) for copy in COPIES]
        results = await asyncio.gather(
            *(play(stage, how[0]) for stage, how in zip(stages, SCENARIOS.values())), return_exceptions=True)

    failed = 0
    print(f"{'scenario':<38}{'as expected':<13}{'agent changes':<15}{'running':<9}outcome")
    for (name, (_, expected, changes, good)), result in zip(SCENARIOS.items(), results):
        if isinstance(result, BaseException):
            failed += 1
            print(f"{name:<38}{'ERROR':<13}{type(result).__name__}: {result}")
            continue
        ok = expected in result[0] and result[1:] == (changes, good)
        failed += not ok
        print(f"{name:<38}{'yes' if ok else 'NO':<13}{result[1]:<15}{'good' if result[2] else 'bad':<9}{result[0]}")
    entries = audit.check(AUDIT.read_bytes().splitlines())
    refused = [e for e in entries if e["event"] == "refused"]
    print(f"\naudit log: {len(entries)} entries, chain intact, {len(refused)} refused decisions")
    for entry in refused:
        print(f"  {entry['incident']}  {entry['actor']}  {entry['detail']}")
    if failed:
        sys.exit(f"{failed} of {len(SCENARIOS)} scenarios did not go as expected")


if __name__ == "__main__":
    asyncio.run(main())
