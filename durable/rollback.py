"""Reads releases and rolls back in a way that is safe to run any number of times."""

import copy
import json

from durable.models import Release, RollbackOrder

KEY = "ops-agent/last-action"
HASH = "pod-template-hash"


class StaleState(Exception):
    """The system is not in the state this change was planned for. Retrying can't help; a person should look."""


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


def releases(replicasets: dict[str, dict]) -> list[Release]:
    return sorted(
        (Release(
            template=name,
            revision=int(r["metadata"]["annotations"]["deployment.kubernetes.io/revision"]),
            image=r["spec"]["template"]["spec"]["containers"][0]["image"],
        ) for name, r in replicasets.items()),
        key=lambda release: release.revision,
    )


def rollback(cluster, order: RollbackOrder) -> str:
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
    if now == order.to_template:
        return "already on the target release, changed by someone else"
    if now != order.from_template:
        raise StaleState(f"expected release {order.from_template}, found {now}")

    # One write: the API server applies all of it or none, and refuses if anything changed since the read above.
    cluster.kubectl("patch", "deployment", order.service, "--type=json", "-p", json.dumps([
        {"op": "test", "path": "/metadata/resourceVersion", "value": metadata["resourceVersion"]},
        {"op": "replace", "path": "/spec/template", "value": _template(replicasets[order.to_template])},
        {"op": "add", "path": "/metadata/annotations/" + KEY.replace("/", "~1"), "value": order.key},
    ]))
    return "applied"
