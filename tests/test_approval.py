import base64
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from durable.approval import digest, problem, sign
from durable.decide import create_key, describe, differences, mismatch
from durable.models import ApprovalRequest
from durable.rollback import read
from tests.test_rollback import ORDER, FakeCluster

NOW = datetime(2026, 12, 18, 17, 0, 0, 123456, tzinfo=UTC)
KEY, OTHER = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
TRUSTED = {"ada": base64.b64encode(KEY.public_key().public_bytes_raw()).decode()}
REQUEST = ApprovalRequest(order=ORDER, from_image="bad", to_image="good", reason="deploy", failed_requests=10,
                          expires_at=NOW + timedelta(hours=1), act_within_seconds=600)


def after(**delta):
    return NOW + timedelta(**delta)


def approve(request=REQUEST, name="ada", verdict="approve", key=KEY, now=NOW):
    return sign(request, name, verdict, key, now)


def test_a_valid_approval_is_accepted_and_allows_the_change():
    assert problem(REQUEST, approve(), TRUSTED, NOW) is None
    assert problem(REQUEST, approve(), TRUSTED, after(minutes=10), to_act=True) is None


def test_the_digest_survives_a_trip_through_json():
    assert digest(ApprovalRequest.model_validate_json(REQUEST.model_dump_json())) == digest(REQUEST)


@pytest.mark.parametrize("decision, now, expected", [
    (approve(name="eve", key=OTHER), NOW, "not an approver"),
    (approve(key=OTHER), NOW, "signature is not ada's"),
    (approve().model_copy(update={"signature": "not base64!"}), NOW, "signature is not ada's"),
    (approve().model_copy(update={"signature": ""}), NOW, "signature is not ada's"),
    (approve(verdict="reject").model_copy(update={"verdict": "approve"}), NOW, "signature is not ada's"),
    (approve().model_copy(update={"signed_at": after(minutes=5)}), NOW, "signature is not ada's"),
    (approve(now=after(minutes=5)), NOW, "future"),
    (approve(), after(hours=1), "has expired"),
    (approve(now=after(hours=2)), after(hours=2), "already expired"),
])
def test_refuses_a_bad_decision(decision, now, expected):
    assert expected in problem(REQUEST, decision, TRUSTED, now)


@pytest.mark.parametrize("change", [
    {"to_template": "x"}, {"service": "shop-2"}, {"from_template": "x"}, {"from_revision": 3},
    {"deployment_uid": "x"}, {"key": "incident/2"},
])
def test_a_signature_covers_every_part_of_the_order(change):
    edited = REQUEST.model_copy(update={"order": ORDER.model_copy(update=change)})
    assert "different plan" in problem(edited, approve(), TRUSTED, NOW, to_act=True)


@pytest.mark.parametrize("change", [
    {"to_image": "x"}, {"from_image": "x"}, {"reason": "x"}, {"failed_requests": 1},
    {"expires_at": after(days=9)}, {"act_within_seconds": 3600},
])
def test_a_signature_covers_everything_the_approver_saw(change):
    assert "different plan" in problem(REQUEST.model_copy(update=change), approve(), TRUSTED, NOW)


def test_acting_needs_a_fresh_approval():
    assert "too old" in problem(REQUEST, approve(), TRUSTED, after(days=3), to_act=True)
    assert "rejected" in problem(REQUEST, approve(verdict="reject"), TRUSTED, NOW, to_act=True)


def test_removing_an_approver_cancels_their_approval():
    assert "not an approver" in problem(REQUEST, approve(), {}, NOW, to_act=True)


def test_terminal_codes_in_the_reason_are_not_printed():
    assert "\x1b" not in describe(REQUEST.model_copy(update={"reason": "\x1b[2Jfine", "to_image": "\x1b[8m"}))


def test_keys_are_private_and_never_overwritten(tmp_path):
    create_key("ada", tmp_path / "keys", tmp_path / "trusted")
    assert (tmp_path / "keys" / "ada").stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        create_key("ada", tmp_path / "keys", tmp_path / "trusted")
    with pytest.raises(ValueError):
        create_key("../ada", tmp_path / "keys", tmp_path / "trusted")


@pytest.mark.parametrize("change, order, expected", [
    ({}, {}, None),
    ({"to_image": "bad"}, {}, "approver was shown"),
    ({}, {"service": "shop-2"}, "not shop-1"),
    ({}, {"deployment_uid": "x"}, "recreated"),
    ({}, {"to_template": "x"}, "no longer exists"),
    ({}, {"from_revision": 9}, "has revision 2"),
    ({"from_image": "good", "to_image": "bad"}, {"from_template": "g", "to_template": "b"}, "not the one running"),
])
def test_the_approver_is_warned_when_the_plan_does_not_fit_the_cluster(change, order, expected):
    request = REQUEST.model_copy(update=change | {"order": ORDER.model_copy(update=order)})
    found = mismatch(request, "shop-1", *read(FakeCluster(), "shop-1"))
    assert found is None if expected is None else expected in found


def test_the_approver_sees_a_setting_change_behind_the_same_image():
    old, new = FakeCluster._set("a", "same", 1), FakeCluster._set("b", "same", 2)
    new["spec"]["template"]["spec"]["containers"][0]["env"] = [{"name": "DEBUG", "value": "\x1b[2J"}]
    shown = "\n".join(differences(old, new))
    assert "DEBUG" in shown and "\x1b" not in shown and "pod-template-hash" not in shown
