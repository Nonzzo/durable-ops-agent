import copy
import json

import pytest

from durable.models import RollbackOrder
from durable.rollback import KEY, StaleState, current, read, releases, rollback


def template(image, hashed=None):
    labels = {"app": "shop-1"} | ({"pod-template-hash": hashed} if hashed else {})
    return {"metadata": {"labels": labels}, "spec": {"containers": [{"name": "shop", "image": image}]}}


class FakeCluster:
    """Behaves like the API server for the two calls we make, including refusing a stale resourceVersion."""

    def __init__(self):
        self.version, self.patches, self.after_read = 1, 0, None
        self.deployment = {"metadata": {"uid": "d1", "annotations": {}}, "spec": {"template": template("bad")}}
        self.sets = [self._set("g", "good", 1), self._set("b", "bad", 2)]

    @staticmethod
    def _set(name, image, revision):
        return {"metadata": {"labels": {"app": "shop-1", "pod-template-hash": name}, "ownerReferences": [{"uid": "d1"}],
                             "annotations": {"deployment.kubernetes.io/revision": str(revision)}},
                "spec": {"template": template(image, name)}}

    def deploy(self, image):
        self.version += 1
        self.deployment["spec"]["template"] = template(image)

    def kubectl(self, verb, kind, *args):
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
        return "patched"


ORDER = RollbackOrder(service="shop-1", deployment_uid="d1", from_template="b", to_template="g", key="incident/1")


@pytest.fixture
def cluster():
    return FakeCluster()


def running(cluster):
    return current(*read(cluster, "shop-1"))


def test_a_retry_after_success_changes_nothing(cluster):
    assert rollback(cluster, ORDER) == "applied"
    assert "already applied" in rollback(cluster, ORDER)
    assert (running(cluster), cluster.patches) == ("g", 1)


def test_the_target_does_not_depend_on_revision_numbers(cluster):
    rollback(cluster, ORDER)
    cluster.sets[0]["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "3"
    assert "already applied" in rollback(cluster, ORDER)
    assert releases(read(cluster, "shop-1")[1])[-1].template == "g"


def test_a_retry_does_not_override_someone_who_redeployed(cluster):
    """The release matches the plan again, so only the key shows that this change was already made."""
    rollback(cluster, ORDER)
    cluster.deploy("bad")
    with pytest.raises(StaleState, match="earlier attempt"):
        rollback(cluster, ORDER)
    assert cluster.patches == 1


def test_refuses_when_another_release_is_running(cluster):
    cluster.sets.append(cluster._set("h", "hotfix", 3))
    cluster.deploy("hotfix")
    with pytest.raises(StaleState, match="expected release b, found h"):
        rollback(cluster, ORDER)
    assert cluster.patches == 0


def test_refuses_a_recreated_deployment(cluster):
    with pytest.raises(StaleState, match="recreated"):
        rollback(cluster, ORDER.model_copy(update={"deployment_uid": "other"}))
    assert cluster.patches == 0


def test_leaves_a_fix_made_by_someone_else(cluster):
    cluster.deploy("good")
    assert "someone else" in rollback(cluster, ORDER)
    assert cluster.patches == 0


def test_a_change_between_read_and_write_blocks_the_write(cluster):
    """Also covers a paused worker that wakes up after its replacement has acted."""
    cluster.after_read = lambda: cluster.deploy("bad")
    with pytest.raises(RuntimeError, match="rejected"):
        rollback(cluster, ORDER)
    assert cluster.patches == 0
