"""Days of waiting, in seconds: the server moves each workflow's clock forward, and ours moves with it."""

import asyncio
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from temporalio.common import TimeSkippingConfig
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from durable import activities, approval, timeline
from durable.activities import IncidentActivities
from durable.client import queue, start_incident
from durable.models import Alert, ApprovalPolicy
from durable.workflow import IncidentWorkflow
from experiments.approver import pending, send
from tests.test_rollback import FakeCluster
from tests.test_workflow import KEY, TRUSTED, pytestmark  # noqa: F401

DAY = timedelta(days=1)
# The server has this feature (experimental), but switched off.
TIME_SKIPPING = ["--dynamic-config-value", "frontend.WorkflowTimeSkippingEnabled=true"]


@pytest.fixture
def wait(monkeypatch, tmp_path):
    """Opens an incident that may wait 7 days, skips `days`, then lets `decide` act. Returns (outcome, cluster, timeline)."""
    monkeypatch.setattr(activities, "sustained_failures", lambda copy: 10)
    monkeypatch.setattr(activities, "settles_to", lambda *a, **k: True)
    monkeypatch.setattr(IncidentActivities, "_rolled_out", lambda *a: True)
    (tmp_path / "trusted").write_text(json.dumps(TRUSTED))

    def run(days, decide=None, restart=False):
        cluster, clock = FakeCluster(), {"skipped": timedelta()}

        def now():
            return datetime.now(UTC) + clock["skipped"]

        steps = IncidentActivities(cluster, tmp_path / "trusted", tmp_path / "audit", now=now)

        async def go():
            async with await WorkflowEnvironment.start_time_skipping_v2(
                ts_config=TimeSkippingConfig(enabled=False), dev_server_existing_path=shutil.which("temporal"),
                data_converter=pydantic_data_converter, dev_server_extra_args=TIME_SKIPPING,
            ) as env:
                alert = Alert(service="shop-1", policy=ApprovalPolicy(wait_seconds=7 * 86400))
                handle = await start_incident(env.client, alert)
                with ThreadPoolExecutor(4) as pool:
                    def worker():
                        return Worker(env.client, task_queue=queue("shop-1"), workflows=[IncidentWorkflow],
                                      activity_executor=pool, activities=steps.all())

                    async def skip(duration):
                        await env.fast_forward(handle, duration)  # None: until the incident ends
                        clock["skipped"] += duration or timedelta()

                    async with worker():
                        request = await pending(handle, 10)
                        if not restart:
                            await skip(days and days * DAY)
                    if restart:
                        await skip(days * DAY)  # nobody is running while the days pass
                    async with worker():
                        if decide:
                            decision = approval.sign(request, "ada", "approve", KEY, now())
                            await decide(handle, decision, skip)
                        outcome = await asyncio.wait_for(handle.result(), 30)
                return outcome, cluster, timeline.read(await handle.fetch_history())

        return asyncio.run(go())

    return run


async def approve(handle, decision, skip):
    assert (await send(handle, decision)).accepted


@pytest.mark.parametrize("restart", [False, True], ids=["worker stays up", "no worker for days"])
def test_an_approval_after_six_days_still_works(wait, restart):
    outcome, cluster, story = wait(6, approve, restart)
    assert (outcome.status, cluster.patches) == ("resolved", 1)
    assert story.waited >= 6 * DAY and story.worked(story.closed) < timedelta(minutes=1)


def test_nobody_answering_for_a_week_changes_nothing(wait):
    outcome, cluster, story = wait(None)
    assert (outcome.detail, cluster.patches) == ("nobody decided in time", 0)
    assert story.waited >= 7 * DAY and story.error == ""


def test_a_decision_signed_before_the_weekend_is_not_used_after_it(wait):
    """The signature reaches the agent three days after it was made."""
    async def late(handle, decision, skip):
        await skip(3 * DAY)
        assert (await send(handle, decision)).accepted

    outcome, cluster, _ = wait(1, late)
    assert "too old to act on" in outcome.detail and cluster.patches == 0
