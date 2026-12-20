"""Runs the real workflow on a private Temporal server, with a fake cluster and real signatures."""

import asyncio
import base64
import itertools
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from durable import activities, approval, audit
from durable.activities import IncidentActivities
from durable.client import queue, start_incident
from durable.model import scripted_model
from durable.models import Alert, ApprovalPolicy, ApprovalRequest, SignedRequest
from durable.workflow import IncidentWorkflow
from experiments.approver import pending, send
from tests.test_rollback import ORDER, FakeCluster

pytestmark = pytest.mark.skipif(not shutil.which("temporal"), reason="needs the Temporal CLI")
KEY = Ed25519PrivateKey.generate()
TRUSTED = {"ada": base64.b64encode(KEY.public_key().public_bytes_raw()).decode()}
LIVE_REQUEST = ApprovalRequest(order=ORDER, from_image="bad", to_image="good", reason="deploy", failed_requests=10,
                               expires_at=datetime.now(UTC) + timedelta(hours=1), act_within_seconds=600)


def sign(request, verdict="approve", name="ada", key=KEY):
    return approval.sign(request, name, verdict, key, datetime.now(UTC))


async def approve(handle):
    return [await send(handle, sign(await pending(handle, 10)))]


class Played:
    pass


@pytest.fixture
def play(monkeypatch, tmp_path):
    def run(cluster, decide=approve, model=scripted_model, failed=10, fixed=True, alerts=1, wait=60, audit_log=None):
        samples = iter(failed) if isinstance(failed, list) else itertools.repeat(failed)
        monkeypatch.setattr(activities, "sustained_failures", lambda copy: next(samples))
        monkeypatch.setattr(activities, "settles_to", lambda *a, **k: fixed)
        monkeypatch.setattr(IncidentActivities, "_rolled_out", lambda *a: True)
        (tmp_path / "trusted").write_text(json.dumps(TRUSTED))
        log = audit_log or tmp_path / "audit"
        steps = IncidentActivities(cluster, tmp_path / "trusted", log, model)
        alert = Alert(service="shop-1", policy=ApprovalPolicy(wait_seconds=wait))
        played = Played()

        async def go():
            async with await WorkflowEnvironment.start_local(
                dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
            ) as env:
                handles = [await start_incident(env.client, alert) for _ in range(alerts)]
                with ThreadPoolExecutor(4) as pool:
                    async with Worker(env.client, task_queue=queue("shop-1"), workflows=[IncidentWorkflow],
                                      activity_executor=pool, activities=steps.all()):
                        played.replies = await decide(handles[0]) if decide else []
                        played.outcome = await asyncio.wait_for(handles[0].result(), 60)
                played.history = await handles[0].fetch_history()
                played.runs = {h.result_run_id for h in handles}

        asyncio.run(go())
        played.audit = [(e["actor"], e["event"]) for e in audit.check(log.read_bytes().splitlines())] if log.is_file() else []
        return played

    return run


def test_resolves_an_approved_incident_and_its_history_replays(play):
    cluster = FakeCluster()
    played = play(cluster)
    assert (played.outcome.status, cluster.patches) == ("resolved", 1)
    assert played.audit == [("model", "proposed"), ("ada", "approve"), ("agent", "rollback"), ("agent", "closed")]
    replayer = Replayer(workflows=[IncidentWorkflow], data_converter=pydantic_data_converter)
    asyncio.run(replayer.replay_workflow(played.history))


@pytest.mark.parametrize("version", ["m3", "m4"])
def test_an_incident_opened_by_an_earlier_version_still_replays(version):
    """Saved while it waited for approval. Temporal replays it when an upgraded worker picks it up."""
    saved = (Path(__file__).parent / "histories" / f"waiting-{version}.json").read_text()
    replayer = Replayer(workflows=[IncidentWorkflow], data_converter=pydantic_data_converter)
    asyncio.run(replayer.replay_workflow(WorkflowHistory.from_json("incident-shop-1", saved)))


def test_a_repeated_alert_joins_the_open_incident(play):
    cluster = FakeCluster()
    assert (len(play(cluster, alerts=3).runs), cluster.patches) == (1, 1)


@pytest.mark.parametrize("plan, detail", [
    ({"action": "rollback", "to_template": "nope", "reason": ""}, "unknown release"),
    ({"action": "rollback", "to_template": "b", "reason": ""}, "already running"),
])
def test_code_refuses_a_bad_plan_before_asking_anyone(play, plan, detail):
    cluster = FakeCluster()
    played = play(cluster, decide=None, model=lambda seen: json.dumps(plan))
    assert played.outcome.status == "needs_human" and detail in played.outcome.detail
    assert cluster.patches == 0


def test_a_healthy_service_is_left_alone(play):
    cluster = FakeCluster()
    assert (play(cluster, decide=None, failed=0).outcome.status, cluster.patches) == ("no_action", 0)


def test_a_fix_that_does_not_work_goes_to_a_person(play, monkeypatch):
    cluster = FakeCluster()
    monkeypatch.setattr(activities, "VERIFY_SECONDS", 1)
    played = play(cluster, fixed=False)
    assert played.outcome.status == "needs_human" and "still fails" in played.outcome.detail
    assert cluster.patches == 1


def test_nobody_answering_changes_nothing(play):
    cluster = FakeCluster()
    played = play(cluster, decide=None, wait=1)
    assert (played.outcome.detail, cluster.patches) == ("nobody decided in time", 0)


def test_a_rejection_changes_nothing_and_is_final(play):
    async def decide(handle):
        request = await pending(handle, 10)
        return [await send(handle, sign(request, "reject"))]

    cluster = FakeCluster()
    played = play(cluster, decide)
    assert (played.outcome.status, cluster.patches) == ("rejected", 0)
    assert ("ada", "reject") in played.audit


def test_bad_decisions_are_refused_and_recorded_without_blocking_a_good_one(play):
    async def decide(handle):
        request = await pending(handle, 10)
        edited = request.model_copy(update={"to_image": "x"})
        stranger = sign(request, name="eve", key=Ed25519PrivateKey.generate())
        return [await send(handle, d) for d in (stranger, sign(edited), sign(request))]

    cluster = FakeCluster()
    played = play(cluster, decide)
    assert [r.accepted for r in played.replies] == [False, False, True]
    assert (played.outcome.status, cluster.patches) == ("resolved", 1)
    assert played.audit.count(("claims eve", "refused")) == 1 and played.audit.count(("claims ada", "refused")) == 1


def test_clicking_twice_acts_once_and_a_second_opinion_is_too_late(play):
    async def decide(handle):
        request = await pending(handle, 10)
        yes = sign(request)
        first = await asyncio.gather(*(send(handle, yes) for _ in range(5)))
        return [*first, await send(handle, sign(request, "reject"))]

    cluster = FakeCluster()
    played = play(cluster, decide)
    assert [r.accepted for r in played.replies] == [True] * 5 + [False]
    assert "ada already decided: approve" in played.replies[-1].detail
    assert cluster.patches == 1


def test_a_service_that_recovers_while_waiting_is_left_alone(play):
    cluster = FakeCluster()
    played = play(cluster, failed=[10, 0])
    assert (played.outcome.status, cluster.patches) == ("no_action", 0)


def test_nothing_is_changed_if_the_audit_log_cannot_be_written(play, tmp_path, monkeypatch):
    monkeypatch.setattr("durable.workflow.RETRY.maximum_attempts", 1)
    cluster = FakeCluster()
    (tmp_path / "folder").mkdir()
    real = audit.append

    def full(path, event):
        if event.event == "approve":
            raise OSError("disk full")
        real(path, event)

    monkeypatch.setattr(audit, "append", full)
    played = play(cluster)
    assert played.outcome.status == "needs_human" and "disk full" in played.outcome.detail
    assert cluster.patches == 0


def test_calling_the_rollback_step_directly_still_needs_an_approval(tmp_path):
    """Skips the workflow, as someone with access to Temporal could."""
    from tests.test_approval import REQUEST
    (tmp_path / "trusted").write_text(json.dumps(TRUSTED))
    cluster = FakeCluster()
    steps = IncidentActivities(cluster, tmp_path / "trusted", tmp_path / "audit")
    forged = approval.sign(REQUEST, "ada", "approve", Ed25519PrivateKey.generate(), datetime.now(UTC))
    with pytest.raises(ApplicationError, match="signature is not ada's"):
        steps.apply_rollback(SignedRequest(request=REQUEST, decision=forged))
    assert cluster.patches == 0


@pytest.fixture
def step(tmp_path):
    """The rollback step, called directly with a decision that has the given key."""
    (tmp_path / "trusted").write_text(json.dumps(TRUSTED))

    def run(cluster, request, key=KEY):
        signed = SignedRequest(request=request, decision=sign(request, key=key))
        return IncidentActivities(cluster, tmp_path / "trusted", tmp_path / "audit").apply_rollback(signed)

    return run


def test_refuses_a_signed_plan_whose_images_do_not_match_its_releases(step):
    """The approver was shown "bad to good", but the release names say "good to bad"."""
    cluster = FakeCluster()
    cluster.deploy("good")
    order = ORDER.model_copy(update={"from_template": "g", "from_revision": 3, "to_template": "b"})
    with pytest.raises(ApplicationError, match="approver was shown"):
        step(cluster, LIVE_REQUEST.model_copy(update={"order": order}))
    assert (cluster.patches, cluster.deployment["spec"]["template"]["spec"]["containers"][0]["image"]) == (0, "good")


def test_a_refused_approval_cannot_write_even_if_the_key_disappears_midway(step):
    """Someone runs `undo`, which erases our key, just after a forged request has read it."""
    cluster = FakeCluster()
    step(cluster, LIVE_REQUEST)

    def undo():
        cluster.deployment["metadata"]["annotations"].clear()
        cluster.deploy("bad")

    cluster.after_read = undo
    forged = LIVE_REQUEST.model_copy(update={"order": ORDER.model_copy(update={"from_revision": 4})})
    try:
        step(cluster, forged, key=Ed25519PrivateKey.generate())
    except ApplicationError:
        pass
    assert cluster.patches == 1
    with pytest.raises(ApplicationError, match="signature is not ada's"):
        step(cluster, forged, key=Ed25519PrivateKey.generate())


def test_a_retry_after_the_approval_expired_still_reports_the_change_it_made(step):
    cluster = FakeCluster()
    step(cluster, LIVE_REQUEST)
    assert "already applied" in step(cluster, LIVE_REQUEST, key=Ed25519PrivateKey.generate())
    assert cluster.patches == 1
