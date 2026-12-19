import signal

import pytest

from experiments.matrix import summarise
from ops import faults
from ops.faults import FaultyCluster


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setattr(faults, "stop", lambda how: seen.append(how))
    monkeypatch.setattr(faults, "stop_after", lambda seconds: seen.append(seconds))
    return seen


class Recorder:
    def __init__(self, events):
        self.events = events

    def kubectl(self, *args):
        self.events.append(args[0])


UNDO = ("rollout", "undo", "deployment/shop-1")
PATCH = ("patch", "deployment", "shop-1")
KILL, PAUSE = signal.SIGKILL, signal.SIGSTOP


@pytest.mark.parametrize("write", [UNDO, PATCH])
@pytest.mark.parametrize("fault, expected", [
    ("", ["get", "W", "rollout", "get"]),
    ("before-rollback", ["get", KILL, "W", "rollout", "get"]),
    ("pause-rollback", ["get", PAUSE, "W", "rollout", "get"]),
    ("during-rollback:0.05", ["get", 0.05, "W", "rollout", "get"]),
    ("after-rollback", ["get", "W", KILL, "rollout", "get"]),
    ("during-verify:2", ["get", "W", 2.0, "rollout", "get"]),
])
def test_every_agent_is_stopped_at_the_same_point(events, write, fault, expected):
    cluster = FaultyCluster(Recorder(events), fault)
    for call in (("get",), write, ("rollout", "status"), ("get",)):
        cluster.kubectl(*call)
    assert events == [write[0] if e == "W" else e for e in expected]


def test_rejects_an_unknown_fault():
    with pytest.raises(ValueError, match="unknown fault"):
        FaultyCluster(None, "after-rollbck")


def test_summary_counts_damage():
    bad = {"agent": "naive", "point": "after-rollback", "changes": 2, "final": "bad"}
    table = summarise([{**bad, "said": "fixed"}, {**bad, "said": "nothing"}, {**bad, "said": "fixed", "changes": 1, "final": "good"}])
    assert "| after-rollback | naive | 3 | 2 | 2 | 1 | 1 |" in table
