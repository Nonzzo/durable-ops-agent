"""Runs the real workflow on a private Temporal server, with a fake cluster."""

import asyncio
import shutil
from concurrent.futures import ThreadPoolExecutor

import pytest
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from durable import activities
from durable.activities import IncidentActivities, scripted_model
from durable.client import queue, start_incident
from durable.models import Alert
from durable.workflow import IncidentWorkflow
from tests.test_rollback import FakeCluster

pytestmark = pytest.mark.skipif(not shutil.which("temporal"), reason="needs the Temporal CLI")
ALERT = Alert(service="shop-1")


def play(monkeypatch, cluster, model=scripted_model, failed=10, fixed=True, alerts=1):
    monkeypatch.setattr(activities, "failures", lambda copy: failed)
    monkeypatch.setattr(activities, "settles_to", lambda *a, **k: fixed)
    monkeypatch.setattr(IncidentActivities, "_rolled_out", lambda *a: True)
    steps = IncidentActivities(cluster, model)

    async def go():
        async with await WorkflowEnvironment.start_local(
            dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
        ) as env:
            handles = [await start_incident(env.client, ALERT) for _ in range(alerts)]
            with ThreadPoolExecutor(4) as pool:
                async with Worker(
                    env.client, task_queue=queue("shop-1"), workflows=[IncidentWorkflow], activity_executor=pool,
                    activities=[steps.investigate, steps.propose, steps.apply_rollback, steps.verify],
                ):
                    outcome = await handles[0].result()
            return outcome, await handles[0].fetch_history(), {h.result_run_id for h in handles}

    return asyncio.run(go())


def test_resolves_an_incident_and_its_history_replays(monkeypatch):
    cluster = FakeCluster()
    outcome, history, _ = play(monkeypatch, cluster)
    assert (outcome.status, cluster.patches) == ("resolved", 1)
    replayer = Replayer(workflows=[IncidentWorkflow], data_converter=pydantic_data_converter)
    asyncio.run(replayer.replay_workflow(history))


def test_a_repeated_alert_joins_the_open_incident(monkeypatch):
    cluster = FakeCluster()
    _, _, runs = play(monkeypatch, cluster, alerts=3)
    assert (len(runs), cluster.patches) == (1, 1)


@pytest.mark.parametrize("plan, detail", [
    ({"action": "rollback", "to_template": "nope", "reason": ""}, "unknown release"),
    ({"action": "rollback", "to_template": "b", "reason": ""}, "already running"),
])
def test_code_refuses_a_bad_plan(monkeypatch, plan, detail):
    cluster = FakeCluster()
    outcome, _, _ = play(monkeypatch, cluster, model=lambda evidence: plan)
    assert outcome.status == "needs_human" and detail in outcome.detail
    assert cluster.patches == 0


def test_a_healthy_service_is_left_alone(monkeypatch):
    cluster = FakeCluster()
    outcome, _, _ = play(monkeypatch, cluster, failed=0)
    assert (outcome.status, cluster.patches) == ("no_action", 0)


def test_a_fix_that_does_not_work_goes_to_a_person(monkeypatch):
    cluster = FakeCluster()
    monkeypatch.setattr(activities.time, "monotonic", iter(range(0, 10_000, 30)).__next__)
    outcome, _, _ = play(monkeypatch, cluster, fixed=False)
    assert outcome.status == "needs_human" and "still fails" in outcome.detail
    assert cluster.patches == 1
