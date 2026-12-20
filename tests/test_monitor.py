"""What the monitor makes of incidents, from the histories of real workflow runs on a fake cluster."""

import asyncio
import json
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from temporalio.client import WorkflowHistory, WorkflowUpdateFailedError
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from durable import activities, approval, monitor, rollback, timeline
from durable.activities import IncidentActivities
from durable.client import queue, start_incident
from durable.model import ModelUnavailable
from durable.models import Alert, ApprovalPolicy
from durable.workflow import IncidentWorkflow
from experiments.approver import pending
from experiments.bad_upgrade import BadUpgrade
from tests.test_rollback import FakeCluster
from tests.test_workflow import play, pytestmark, send, sign  # noqa: F401

ROOT = Path(__file__).parent.parent
WORK = "gen_ai_invoke_agent_duration_seconds"


def counted(story):
    metrics = monitor.Metrics()
    metrics.count(story)

    def value(name, **labels):
        return metrics.registry.get_sample_value(name, labels)

    return lambda error: value(f"{WORK}_count", gen_ai_agent_name=monitor.AGENT, gen_ai_agent_invocation_root="true",
                               error_type=error), value


def test_a_saved_waiting_incident_is_read_without_any_worker():
    saved = (ROOT / "tests/histories/waiting-m3.json").read_text()
    story = timeline.read(WorkflowHistory.from_json("incident-shop-1", saved))
    assert story.stage == "waiting_for_approval" and story.expires - story.waiting_since > timedelta(hours=3)
    now = story.waiting_since + timedelta(hours=2)
    assert story.worked(now) < timedelta(seconds=10)

    metrics = monitor.Metrics()
    metrics.show([monitor.Open("shop-1", story, monitor.NO_WORKER)], now)
    read = metrics.registry.get_sample_value
    assert read("incident_stage_seconds", {"service": "shop-1", "stage": "waiting_for_approval"}) == 7200
    assert read("incident_unanswered", {"service": "shop-1", "reason": monitor.NO_WORKER}) == 1
    metrics.show([], now)
    assert read("incident_unanswered", {"service": "shop-1", "reason": monitor.NO_WORKER}) is None


def test_a_fixed_incident_counts_as_success_with_few_tool_calls(play):  # noqa: F811
    story = timeline.read(play(FakeCluster()).history)
    work, value = counted(story)
    assert (story.error, work(""), story.stage) == ("", 1, "closed")
    assert value("gen_ai_invoke_agent_tool_calls_bucket", gen_ai_agent_name=monitor.AGENT, le="8.0") == 1
    assert value("gen_ai_execute_tool_duration_seconds_count", gen_ai_tool_name="apply_rollback", error_type="") == 1


@pytest.mark.parametrize("what, error", [("nobody answers", ""), ("rejected", ""), ("stale", ""), ("no model", "model_unavailable"),
                                         ("bad plan", "invalid_plan"), ("not fixed", "not_fixed"), ("unknown release", "invalid_plan"),
                                         ("release already running", "invalid_plan"), ("one decision check failed", "")])
def test_only_the_agents_own_failures_count_against_it(play, monkeypatch, what, error):  # noqa: F811
    cluster, how = FakeCluster(), {}
    if what == "nobody answers":
        how = {"decide": None, "wait": 1}
    elif what == "no model":
        def down(seen):
            raise ModelUnavailable("down", retry=False)
        how = {"decide": None, "model": down}
    elif what == "bad plan":
        how = {"decide": None, "model": lambda seen: "rm -rf"}
    elif what in ("unknown release", "release already running"):
        def wrong(seen):
            template = "nope" if what == "unknown release" else seen.evidence.current
            return json.dumps({"action": "rollback", "to_template": template, "reason": "deploy"})
        how = {"decide": None, "model": wrong}
    elif what == "one decision check failed":
        def unreadable(*args, **kwargs):
            raise ApplicationError("unreadable", type="Broken", non_retryable=True)
        monkeypatch.setattr(approval, "load", unreadable)

        async def fails(handle):
            with pytest.raises(WorkflowUpdateFailedError):
                await send(handle, sign(await pending(handle, 10)))
            return []
        how = {"decide": fails, "wait": 3}
    elif what == "not fixed":
        monkeypatch.setattr(activities, "VERIFY_SECONDS", 1)
        how = {"fixed": False}
    else:
        async def decide(handle):
            request = await pending(handle, 10)
            if what == "stale":
                cluster.sets.append(cluster._set("h", "hotfix", 3))
                cluster.deploy("hotfix")
            return [await send(handle, sign(request, "reject" if what == "rejected" else "approve"))]
        how = {"decide": decide}
    story = timeline.read(play(cluster, **how).history)
    work, value = counted(story)
    assert (story.error, work(error)) == (error, 1)
    if what == "nobody answers":
        assert story.waited > timedelta(seconds=0.5)  # the limit of 1 s starts a moment before the wait
        assert story.worked(story.closed) + story.waited == story.closed - story.opened
    if what == "stale":  # refusing to act is the tool working
        assert value("gen_ai_execute_tool_duration_seconds_count", gen_ai_tool_name="apply_rollback", error_type="failed") == 0


def test_the_monitor_tells_a_dead_worker_from_a_bad_upgrade(tmp_path, monkeypatch):
    monkeypatch.setattr(activities, "sustained_failures", lambda copy: 10)
    monkeypatch.setattr(monitor, "ANSWER_WITHIN", timedelta(seconds=1))

    async def go():
        async with await WorkflowEnvironment.start_local(
            dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
        ) as env:
            handle = await start_incident(env.client, Alert(service="shop-1"))
            found = []
            with ThreadPoolExecutor(2) as pool:
                def worker(workflow):
                    steps = IncidentActivities(FakeCluster(), tmp_path / "trusted", tmp_path / "audit")
                    return Worker(env.client, task_queue=queue("shop-1"), workflows=[workflow], activity_executor=pool,
                                  activities=steps.all())

                async with worker(IncidentWorkflow):
                    await pending(handle, 10)
                    found.append(await monitor.ask(handle))
                found.append(await monitor.ask(handle))
                async with worker(BadUpgrade):
                    found.append(await monitor.ask(handle))
                async with worker(IncidentWorkflow):
                    found.append(await monitor.ask(handle))
                    assert [o.service for o in await monitor.look(env.client)] == ["shop-1"]
            return [reason for reason, _ in found]

    assert asyncio.run(go()) == ["", monitor.NO_WORKER, monitor.BAD_CODE, ""]


def test_a_bad_upgrade_is_still_named_after_the_incident_moves_on(tmp_path, monkeypatch):
    """Then the question times out, as if there were no worker, and later Temporal refuses to ask it."""
    monkeypatch.setattr(activities, "sustained_failures", lambda copy: 10)
    monkeypatch.setattr(monitor, "ANSWER_WITHIN", timedelta(seconds=1))

    async def go():
        async with await WorkflowEnvironment.start_local(
            dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
        ) as env:
            handle = await start_incident(env.client, Alert(service="shop-1", policy=ApprovalPolicy(wait_seconds=2)))
            answers, reasons = set(), set()  # what Temporal says, and what we make of it
            with ThreadPoolExecutor(2) as pool:
                def worker(workflow):
                    steps = IncidentActivities(FakeCluster(), tmp_path / "trusted", tmp_path / "audit")
                    return Worker(env.client, task_queue=queue("shop-1"), workflows=[workflow], activity_executor=pool,
                                  activities=steps.all())

                async with worker(IncidentWorkflow):
                    await pending(handle, 10)
                async with worker(BadUpgrade):
                    while not (await monitor._story(handle)).code_error:
                        await asyncio.sleep(0.1)
                    for _ in range(40):
                        answers.add((await monitor.ask(handle))[1])
                        reasons.add((await monitor.look(env.client))[0].unanswered)
                        if len(answers) == 2:
                            break
                        await asyncio.sleep(0.5)
            return answers, reasons

    answers, reasons = asyncio.run(go())
    assert len(answers) == 2, answers
    assert reasons == {monitor.BAD_CODE}


@pytest.mark.parametrize("status, reason", [("CANCELLED", monitor.NO_WORKER), ("FAILED_PRECONDITION", monitor.NO_WORKER),
                                            ("UNAVAILABLE", None)])
def test_a_missing_worker_is_told_from_a_missing_temporal(status, reason):
    """Temporal answers FAILED_PRECONDITION, "no poller seen recently", once a worker has been gone for a while."""
    async def query(*args, **kwargs):
        raise RPCError("text", RPCStatusCode[status], b"")

    asked = monitor.ask(SimpleNamespace(query=query))
    if reason:
        assert asyncio.run(asked) == (reason, "text")
    else:
        with pytest.raises(RPCError):
            asyncio.run(asked)


def test_an_unfinished_rollback_shows_in_the_timeline():
    """The runbook looks for it before closing an incident by force."""
    history = WorkflowHistory.from_json("incident-shop-1", (ROOT / "tests/histories/waiting-m4.json").read_text())
    last = history.events[-1]
    scheduled = type(last)(event_id=last.event_id + 1, event_type="EVENT_TYPE_ACTIVITY_TASK_SCHEDULED", event_time=last.event_time)
    scheduled.activity_task_scheduled_event_attributes.activity_type.name = "apply_rollback"
    history.events.append(scheduled)
    assert timeline.read(history).lines[-1][1] == "apply_rollback: no result yet, it may have run"


def test_the_slo_rules_ask_for_a_bucket_that_the_monitor_writes():
    metrics = monitor.Metrics()
    written = {s.labels["le"] for m in metrics.registry.collect() for s in m.samples if s.name == "gen_ai_invoke_agent_tool_calls_bucket"}
    asked = set(re.findall(r'tool_calls_bucket\{le="([^"]+)"', (ROOT / "slo/genai-agents.rules.yml").read_text()))
    assert asked and asked <= written


def test_runbook_commands_name_the_service():
    """Without it they act on shop-1, whatever the alert says."""
    for page in (ROOT / "runbooks").glob("*.md"):
        for command in re.findall(r"make (?:worker|incident|timeline|approve|reject)\b[^`\n]*", page.read_text()):
            assert "SERVICE=" in command, (page.name, command)


def test_only_incidents_that_close_while_it_watches_are_counted_and_once(monkeypatch):
    saved = (ROOT / "tests/histories/waiting-m4.json").read_text()
    story = timeline.read(WorkflowHistory.from_json("incident-shop-1", saved))
    story.closed = story.waiting_since
    story.waiting_since = None
    metrics, looks = monitor.Metrics(), []

    async def closed(client):
        yield "incident-shop-1", "before the monitor started"
        if looks:
            yield "incident-shop-1", "after"

    async def look(client):
        looks.append(1)
        return []

    async def read(handle):
        return story

    monkeypatch.setattr(monitor, "closed", closed)
    monkeypatch.setattr(monitor, "look", look)
    monkeypatch.setattr(monitor, "_story", read)
    labels = {"gen_ai_agent_name": monitor.AGENT, "gen_ai_agent_invocation_root": "true", "error_type": ""}
    assert metrics.registry.get_sample_value(f"{WORK}_count", labels) == 0  # rate() needs a series before its first incident

    async def go():
        watching = asyncio.create_task(monitor.watch(SimpleNamespace(get_workflow_handle=lambda *a, **k: None), metrics, 0.01))
        while len(looks) < 4:
            assert not watching.done(), watching.exception()
            await asyncio.sleep(0.01)
        watching.cancel()

    asyncio.run(go())
    assert metrics.registry.get_sample_value(f"{WORK}_count", labels) == 1


def test_every_alert_has_a_runbook_that_exists():
    links = re.findall(r"runbook: (\S+)", (ROOT / "slo/incidents.rules.yml").read_text())
    assert len(links) == 5 and all((ROOT / link).is_file() for link in links)


def test_the_monitor_knows_the_tools_by_their_real_names():
    names = {step.__name__ for step in IncidentActivities(None, None, None).all()}
    assert timeline.TOOLS < names and rollback.StaleState.__name__ in timeline.STOPPED_ON_PURPOSE


def test_texts_for_a_person_name_the_problem():
    story = timeline.Timeline(opened=datetime.now(UTC))
    assert "Go back to the version before" in monitor.describe(monitor.Open("shop-1", story, monitor.BAD_CODE, "\x1b"), datetime.now(UTC))
    assert "\x1b" not in monitor.describe(monitor.Open("shop-1", story, monitor.BAD_CODE, "\x1b"), datetime.now(UTC))
