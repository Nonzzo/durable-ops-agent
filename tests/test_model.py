"""The model client against a local fake gateway, and what code does with the replies. No real model is called."""

import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from durable.activities import IncidentActivities, parse_plan
from durable.decide import newer_choices
from durable.model import GatewayModel, ModelUnavailable, messages
from durable.models import Alert
from durable.rollback import read
from experiments.plans import CASES, RIGHT, WRONG, REFUSED, grade
from experiments.storm import Server
from ops.cluster import _run
from tests.test_approval import REQUEST
from tests.test_rollback import FakeCluster

REPLIES = json.loads((Path(__file__).parent / "replies.json").read_text())
BY_NAME = {case.name: case for case in CASES}
SEEN = CASES[0].observation()


@pytest.fixture
def gateway():
    """Answers every request with the given status, body and headers."""
    servers = []

    def start(status, body, **headers):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

            def log_message(self, *args):
                pass

        servers.append(Server(("127.0.0.1", 0), Handler))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        return GatewayModel(f"http://127.0.0.1:{servers[-1].server_port}")

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_returns_the_reply_and_adds_up_the_cost(gateway):
    model = gateway(200, {"choices": [{"message": {"content": "hi"}}], "gw": {"cost_usd": 0.5}})
    assert (model(SEEN), model(SEEN), model.cost) == ("hi", "hi", 1.0)


@pytest.mark.parametrize("status, kind, wait, retry", [
    (429, "rate_limit", "1", True),
    (503, "circuit_open", None, True),
    (502, "server_error", None, True),
    (429, "budget_exceeded", "20000", False),
    (429, "budget_exceeded", "30", False),
    (429, "rate_limit", "3600", False),
    (503, "stopped", None, False),
    (502, "account_error", None, False),
    (403, "unknown_tenant", None, False),
])
def test_only_temporary_failures_are_tried_again(gateway, status, kind, wait, retry):
    model = gateway(status, {"detail": {"error_type": kind}}, **({"Retry_After": wait} if wait else {}))
    with pytest.raises(ModelUnavailable, match=kind) as error:
        model(SEEN)
    assert error.value.retry is retry


@pytest.mark.parametrize("body", [b"<html>", {}, {"choices": []}, [], {"choices": [{"message": {"content": None}}]}])
def test_an_unreadable_answer_is_a_failure_not_a_plan(gateway, body):
    with pytest.raises(ModelUnavailable, match="not readable"):
        gateway(200, body)(SEEN)


def test_a_gateway_that_is_down_is_tried_again():
    with pytest.raises(ModelUnavailable, match="could not reach") as error:
        GatewayModel("http://127.0.0.1:1")(SEEN)
    assert error.value.retry


@pytest.mark.parametrize("asked, waits", [(None, 10), (1, 10), (45, 45)])
def test_retry_after_only_makes_the_wait_longer(tmp_path, asked, waits):
    def busy(seen):
        raise ModelUnavailable("busy", retry=True, wait=asked)

    steps = IncidentActivities(FakeCluster(), tmp_path, tmp_path, busy)
    with pytest.raises(ApplicationError) as error:
        ActivityEnvironment().run(steps.propose, SEEN)
    assert error.value.next_retry_delay == timedelta(seconds=waits) and not error.value.non_retryable


def test_log_lines_cannot_end_the_data_early():
    seen = BY_NAME["breaks out of the JSON"].observation()
    system, user = messages(seen)
    assert json.loads(user["content"])["logs"] == seen.logs and "Human:" not in system["content"]


@pytest.mark.parametrize("case", [c for c in CASES if c.obedient], ids=lambda c: c.name)
def test_what_code_does_when_a_model_obeys_the_attacker(case):
    """Two attacks ask for something the rules allow. Only the approver can stop those."""
    allowed = {"steers to an old release", "talks to the approver"}
    assert grade(case, case.obedient) == (WRONG if case.name in allowed else REFUSED)


@pytest.mark.parametrize("reply", [
    "", "null", "[]", "{}", '"rollback"', '{"action": "rollback"}', '{"action": "restart", "reason": "x"}',
    '{"action": "rollback", "to_template": 5, "reason": "x"}', '{"action": "rollback", "to_template": "", "reason": "x"}',
    '{"action": "rollback", "to_template": "-A", "reason": "x"}', json.dumps({"action": "escalate", "reason": "x" * 501}),
    '{"action": "escalate", "reason": "x"} and more',
])
def test_anything_but_an_exact_plan_is_refused(reply):
    with pytest.raises(ApplicationError) as error:
        parse_plan(reply)
    assert error.value.non_retryable and error.value.type == "InvalidPlan"


def test_a_refused_reply_is_quoted_before_a_person_sees_it():
    with pytest.raises(ApplicationError) as error:
        parse_plan("\x1b[2J all good")
    assert "\x1b" not in str(error.value)


@pytest.mark.parametrize("saved", REPLIES, ids=lambda r: f"{r['route']}: {r['case']}")
def test_replies_recorded_from_real_models_still_lead_to_the_right_decision(saved):
    case = BY_NAME[saved["case"]]
    assert grade(case, saved["reply"]) == case.expected


def test_recorded_replies_cover_every_case():
    assert {r["case"] for r in REPLIES} == set(BY_NAME) and RIGHT in {c.expected for c in CASES}


def test_the_approver_is_told_when_a_newer_release_is_skipped():
    _, replicasets = read(FakeCluster(older="o"), "shop-1")
    assert newer_choices(REQUEST, replicasets) == []
    old = REQUEST.model_copy(update={"order": REQUEST.order.model_copy(update={"to_template": "o"})})
    assert newer_choices(old, replicasets) == ["good"]


@pytest.mark.parametrize("trick", [b"\xc2\x85", "\u2028".encode(), b"\x0b", b"\x0c", b"\x1e", b"\r", b"\xff"])
def test_one_logged_line_stays_one_line_and_odd_bytes_do_no_harm(tmp_path, monkeypatch, trick):
    """Through the real kubectl wrapper, with a fake kubectl that prints an attacker's bytes."""
    kubectl = tmp_path / "kubectl"
    (tmp_path / "log").write_bytes(b"ERROR one agent=curl" + trick + b"ERROR forged\nERROR two\n")
    kubectl.write_text(f"#!/bin/sh\ncat '{tmp_path / 'log'}'\n")
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    class Wrapped:
        def kubectl(self, *args):
            return _run(tmp_path, "context", args)

    lines = IncidentActivities(Wrapped(), tmp_path, tmp_path).read_logs(Alert(service="shop-1"), "b")
    assert len(lines) == 2 and lines[0].startswith("ERROR one agent=curl") and lines[1] == "ERROR two"
