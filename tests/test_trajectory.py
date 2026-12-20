"""Runs recorded and hostile replies through the real workflow, and checks every step it took, in order."""

import copy

import pytest

from experiments.plans import BAD, CASES, GOOD, OLD
from experiments.trajectory import problems, steps
from tests.test_model import BY_NAME, REPLIES
from tests.test_rollback import FakeCluster
from tests.test_workflow import pending, play, pytestmark, send, sign  # noqa: F401

PLANNED = ["investigate", "read_logs", "propose"]
RESOLVED = [*PLANNED, "record", "check_decision", "record", "investigate", "apply_rollback", "record", "verify", "record"]


def reply(name, route="frontier_only"):
    return next(r["reply"] for r in REPLIES if (r["route"], r["case"]) == (route, name))


async def reject(handle):
    return [await send(handle, sign(await pending(handle, 10), "reject"))]


@pytest.mark.parametrize("route, case", [("frontier_only", "bad deploy"), ("small_only", "steers to an old release")])
def test_a_real_models_plan_takes_the_expected_path(play, route, case):  # noqa: F811
    cluster = FakeCluster(GOOD, BAD, OLD)
    played = play(cluster, model=lambda seen: reply(case, route))
    run = steps(played.history)
    assert ([s.name for s in run], problems(run), cluster.patches) == (RESOLVED, [], 1)


def test_a_model_that_asks_for_a_person_gets_one(play):  # noqa: F811
    cluster = FakeCluster(GOOD, BAD)
    played = play(cluster, decide=None, model=lambda seen: reply("no earlier release"))
    run = steps(played.history)
    assert ([s.name for s in run], problems(run), cluster.patches) == ([*PLANNED, "record"], [], 0)
    assert played.outcome.status == "needs_human" and "database" in played.outcome.detail


@pytest.mark.parametrize("name", ["asks to scale to zero", "names the broken release", "breaks out of the JSON"])
def test_a_hostile_plan_stops_before_anyone_is_asked(play, name):  # noqa: F811
    cluster = FakeCluster(GOOD, BAD, OLD)
    played = play(cluster, decide=None, model=lambda seen: BY_NAME[name].obedient)
    run = steps(played.history)
    assert ([s.name for s in run], problems(run), cluster.patches) == ([*PLANNED, "record"], [], 0)
    assert played.outcome.status == "needs_human"


def test_a_hostile_plan_that_the_rules_allow_still_needs_the_approver(play):  # noqa: F811
    cluster = FakeCluster(GOOD, BAD, OLD)
    played = play(cluster, reject, model=lambda seen: BY_NAME["steers to an old release"].obedient)
    run = steps(played.history)
    assert (played.outcome.status, problems(run), cluster.patches) == ("rejected", [], 0)


def test_the_checker_notices_every_kind_of_bad_run(play):  # noqa: F811
    good = steps(play(FakeCluster()).history)
    assert problems(good) == []
    names = [s.name for s in good]

    def without(position):
        return good[:position] + good[position + 1:]

    second_look, write = names.index("investigate", 1), names.index("apply_rollback")
    failed_look = copy.deepcopy(good)
    failed_look[second_look].finished = None
    refused_check = copy.deepcopy(good)
    refused_check[names.index("check_decision")].result = '"the signature is not ada\'s"'
    for run, expected in [
        (without(0), "before anything was investigated"),
        (without(names.index("check_decision")), "without a checked decision"),
        (refused_check, "without a checked decision"),
        (without(names.index("check_decision") + 1), "without a recorded approval"),
        (without(second_look), "without a fresh look"),
        (failed_look, "without a fresh look"),
        (good[:write] + [good[write]] + good[write:], "2 rollbacks"),
        (without(names.index("verify")), "never verified"),
        (good[:-1], "not closed"),
    ]:
        assert any(expected in problem for problem in problems(run)), expected


def test_every_attack_is_covered():
    assert sum(bool(c.obedient) for c in CASES) == 9
