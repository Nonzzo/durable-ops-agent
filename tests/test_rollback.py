import copy
import json
from datetime import UTC, datetime

import pytest

from durable.models import ApprovalRequest, RollbackOrder
from durable.rollback import KEY, NotApproved, StaleState, current, read, releases, rollback


def template(image, hashed=None):
    labels = {"app": "shop-1"} | ({"pod-template-hash": hashed} if hashed else {})
    return {"metadata": {"labels": labels}, "spec": {"containers": [{"name": "shop", "image": image}]}}


class FakeCluster:
    """Behaves like the API server for the two calls we make, including refusing a stale resourceVersion."""

    def __init__(self, good="g", bad="b", older=None):
        self.version, self.patches, self.after_read = 1, 0, None
        self.deployment = {"metadata": {"uid": "d1", "annotations": {}, "generation": 1}, "spec": {"template": template("bad")},
                           "status": {"observedGeneration": 1}}
        self.sets = [self._set(good, "good", 1), self._set(bad, "bad", 2)]
        if older:
            self.sets.append(self._set(older, "older", 0))

    @staticmethod
    def _set(name, image, revision):
        return {"metadata": {"labels": {"app": "shop-1", "pod-template-hash": name}, "ownerReferences": [{"uid": "d1"}],
                             "annotations": {"deployment.kubernetes.io/revision": str(revision)}},
                "spec": {"template": template(image, name)}}

    def deploy(self, image):
        self.version += 1
        self.deployment["spec"]["template"] = template(image)
        self._renumber()

    def _renumber(self):
        """Like the controller: the release that is deployed now gets the next revision number."""
        live = current(self.deployment, {s["metadata"]["labels"]["pod-template-hash"]: s for s in self.sets})
        newest = max(releases({s["metadata"]["labels"]["pod-template-hash"]: s for s in self.sets}), key=lambda r: r.revision)
        if live and live != newest.template:
            found = next(s for s in self.sets if s["metadata"]["labels"]["pod-template-hash"] == live)
            found["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = str(newest.revision + 1)

    def kubectl(self, verb, kind, *args):
        if verb == "logs":
            return "ERROR checkout failed"
        if verb == "get" and kind == "deployment":
            found = copy.deepcopy(self.deployment)
            found["metadata"]["resourceVersion"] = str(self.version)
            hook, self.after_read = self.after_read, None
            if hook:
                hook()
            return json.dumps(found)
        if verb == "get":
            return json.dumps({"items": self.sets})
        assert verb == "patch"
        test, replace, add = json.loads(args[-1])
        if test["value"] != str(self.version):
            raise RuntimeError("the server rejected our request: test failed")
        self.version, self.patches = self.version + 1, self.patches + 1
        self.deployment["spec"]["template"] = replace["value"]
        self.deployment["metadata"]["annotations"][KEY] = add["value"]
        self._renumber()
        return "patched"


ORDER = RollbackOrder(service="shop-1", deployment_uid="d1", from_template="b", from_revision=2, to_template="g",
                      key="incident/1")
REQUEST = ApprovalRequest(order=ORDER, from_image="bad", to_image="good", reason="deploy", failed_requests=10,
                          expires_at=datetime(2026, 12, 18, tzinfo=UTC), act_within_seconds=600)


@pytest.fixture
def cluster():
    return FakeCluster()


def running(cluster):
    return current(*read(cluster, "shop-1"))


def test_a_retry_after_success_changes_nothing(cluster):
    assert rollback(cluster, REQUEST) == "applied"
    assert "already applied" in rollback(cluster, REQUEST)
    assert (running(cluster), cluster.patches) == ("g", 1)


def test_the_target_does_not_depend_on_revision_numbers(cluster):
    rollback(cluster, REQUEST)
    assert releases(read(cluster, "shop-1")[1])[-1].model_dump() == {"template": "g", "revision": 3, "image": "good"}
    assert "already applied" in rollback(cluster, REQUEST)


def test_a_retry_does_not_override_someone_who_redeployed(cluster):
    """The release matches the plan again, so only the key shows that this change was already made."""
    rollback(cluster, REQUEST)
    cluster.deploy("bad")
    with pytest.raises(StaleState, match="earlier attempt"):
        rollback(cluster, REQUEST)
    assert cluster.patches == 1


def test_refuses_when_another_release_is_running(cluster):
    cluster.sets.append(cluster._set("h", "hotfix", 3))
    cluster.deploy("hotfix")
    with pytest.raises(StaleState, match="expected release b, found h"):
        rollback(cluster, REQUEST)
    assert cluster.patches == 0


def test_refuses_a_recreated_deployment(cluster):
    with pytest.raises(StaleState, match="recreated"):
        rollback(cluster, REQUEST.model_copy(update={"order": ORDER.model_copy(update={"deployment_uid": "other"})}))
    assert cluster.patches == 0


def test_leaves_a_fix_made_by_someone_else(cluster):
    cluster.deploy("good")
    assert "someone else" in rollback(cluster, REQUEST)
    assert cluster.patches == 0


def test_a_change_between_read_and_write_blocks_the_write(cluster):
    """Also covers a paused worker that wakes up after its replacement has acted."""
    cluster.after_read = lambda: cluster.deploy("bad")
    with pytest.raises(RuntimeError, match="rejected"):
        rollback(cluster, REQUEST)
    assert cluster.patches == 0


def test_refuses_when_the_fix_was_undone_and_the_key_erased(cluster):
    """`kubectl rollout undo` restores the bad release and drops our key. Only the new revision number shows it."""
    rollback(cluster, REQUEST)
    cluster.deployment["metadata"]["annotations"].clear()
    cluster.deploy("bad")
    with pytest.raises(StaleState, match="redeployed: expected revision 2, found 4"):
        rollback(cluster, REQUEST)
    assert cluster.patches == 1


def test_waits_for_the_controller_before_trusting_revision_numbers(cluster):
    cluster.deployment["metadata"]["generation"] = 2
    with pytest.raises(RuntimeError, match="caught up"):
        rollback(cluster, REQUEST)
    assert cluster.patches == 0


@pytest.mark.parametrize("shown", [{"from_image": "good"}, {"to_image": "bad"}])
def test_refuses_when_either_image_is_not_the_one_that_was_shown(cluster, shown):
    with pytest.raises(StaleState, match="approver was shown"):
        rollback(cluster, REQUEST.model_copy(update=shown))
    assert cluster.patches == 0


def test_a_refused_request_never_writes(cluster):
    with pytest.raises(NotApproved, match="too old"):
        rollback(cluster, REQUEST, refused="too old")
    assert cluster.patches == 0
