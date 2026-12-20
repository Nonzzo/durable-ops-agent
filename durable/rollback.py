"""Reads releases and rolls back in a way that is safe to run any number of times."""

import copy
import json

from durable.models import ApprovalRequest, Release

KEY = "ops-agent/last-action"
HASH = "pod-template-hash"


class StaleState(Exception):
    """The system is not in the state this change was planned for. Retrying can't help; a person should look."""


class NotApproved(Exception):
    """There is no valid approval for this change, and no earlier attempt made it."""


def _template(replicaset: dict) -> dict:
    template = copy.deepcopy(replicaset["spec"]["template"])
    template["metadata"]["labels"].pop(HASH, None)
    return template


def read(cluster, service: str) -> tuple[dict, dict[str, dict]]:
    """The Deployment and its ReplicaSets by template hash."""
    deployment = json.loads(cluster.kubectl("get", "deployment", service, "-o", "json"))
    found = json.loads(cluster.kubectl("get", "replicasets", "-l", f"app={service}", "-o", "json"))["items"]
    uid = deployment["metadata"]["uid"]
    owned = [r for r in found if any(o["uid"] == uid for o in r["metadata"].get("ownerReferences", []))]
    return deployment, {r["metadata"]["labels"][HASH]: r for r in owned}


def current(deployment: dict, replicasets: dict[str, dict]) -> str | None:
    """Compare the templates themselves: the revision annotation lags behind the spec."""
    live = deployment["spec"]["template"]
    return next((name for name, r in replicasets.items() if _template(r) == live), None)


def revision(replicaset: dict) -> int:
    return int(replicaset["metadata"]["annotations"]["deployment.kubernetes.io/revision"])


def settled(deployment: dict) -> bool:
    """True once the controller has processed the latest spec, so that revision numbers are up to date."""
    return deployment["status"].get("observedGeneration", 0) >= deployment["metadata"]["generation"]


def image(replicaset: dict) -> str:
    return replicaset["spec"]["template"]["spec"]["containers"][0]["image"]


def mislabelled(request: ApprovalRequest, replicasets: dict[str, dict]) -> str | None:
    """The approver reads image names, but release names decide what happens. They must mean the same thing."""
    for name, shown in ((request.order.from_template, request.from_image), (request.order.to_template, request.to_image)):
        if name not in replicasets:
            return f"release {name} no longer exists"
        if (real := image(replicasets[name])) != shown:
            return f"the approver was shown {shown} for release {name}, but it is {real}"
    return None


def releases(replicasets: dict[str, dict]) -> list[Release]:
    return sorted(
        (Release(
            template=name,
            revision=revision(r),
            image=image(r),
        ) for name, r in replicasets.items()),
        key=lambda release: release.revision,
    )


def rollback(cluster, request: ApprovalRequest, refused: str | None = None) -> str:
    """`refused` says why the approval is not valid. An earlier attempt is still reported, but nothing is written."""
    order = request.order
    deployment, replicasets = read(cluster, order.service)
    metadata = deployment["metadata"]
    now = current(deployment, replicasets)
    if metadata["uid"] != order.deployment_uid:
        raise StaleState("the deployment was deleted and recreated")
    if order.to_template not in replicasets:
        raise StaleState(f"release {order.to_template} no longer exists")

    if metadata["annotations"].get(KEY) == order.key:
        if now == order.to_template:
            return "already applied by an earlier attempt"
        raise StaleState("an earlier attempt applied this, then someone changed the release again")
    # Decided on the same read as the write below. With a second read, the key could disappear in between.
    if refused:
        raise NotApproved(refused)
    if now == order.to_template:
        return "already on the target release, changed by someone else"
    if now != order.from_template:
        raise StaleState(f"expected release {order.from_template}, found {now}")
    if not settled(deployment):
        raise RuntimeError("the controller has not caught up with the latest change yet")
    # A redeployed release gets a new revision, so this notices a release that went away and came back.
    if (found := revision(replicasets[now])) != order.from_revision:
        raise StaleState(f"release {now} was redeployed: expected revision {order.from_revision}, found {found}")
    if problem := mislabelled(request, replicasets):
        raise StaleState(problem)

    # One write: the API server applies all of it or none, and refuses if anything changed since the read above.
    cluster.kubectl("patch", "deployment", order.service, "--type=json", "-p", json.dumps([
        {"op": "test", "path": "/metadata/resourceVersion", "value": metadata["resourceVersion"]},
        {"op": "replace", "path": "/spec/template", "value": _template(replicasets[order.to_template])},
        {"op": "add", "path": "/metadata/annotations/" + KEY.replace("/", "~1"), "value": order.key},
    ]))
    return "applied"
