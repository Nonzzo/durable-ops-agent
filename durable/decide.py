"""Shows the plan that is waiting, checks it against the cluster, and signs a decision about it."""

import argparse
import asyncio
import base64
import difflib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import TypeAdapter
from temporalio.service import RPCError

from durable import approval, rollback
from durable.client import ADDRESS, connect, incident_id
from durable.models import ApprovalRequest, Decision, Service
from durable.workflow import IncidentWorkflow
from ops.cluster import ADMIN_KUBECONFIG, VAR, Cluster

KEYS = VAR / "keys"


def create_key(name: str, keys: Path = KEYS, approvers: Path = VAR / "approvers.json") -> None:
    Decision.__pydantic_validator__.validate_assignment(Decision.model_construct(), "approver", name)
    keys.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    # O_EXCL: never overwrite someone's key.
    with os.fdopen(os.open(keys / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(key.private_bytes_raw())
    trusted = approval.load(approvers) | {name: base64.b64encode(key.public_key().public_bytes_raw()).decode()}
    approvers.write_text(json.dumps(trusted, indent=2))


def describe(request: ApprovalRequest) -> str:
    """Quoted with json.dumps, because the reason comes from a model and could hold terminal control codes."""
    order = request.order
    return "\n".join([
        f"service:   {order.service}, {request.failed_requests} of 10 checkout requests failing",
        f"change:    roll back {json.dumps(request.from_image)} (revision {order.from_revision})"
        f" to {json.dumps(request.to_image)}",
        f"releases:  {json.dumps(order.from_template)} to {json.dumps(order.to_template)}",
        f"the model's reason: {json.dumps(request.reason)}",
        f"expires:   {request.expires_at.astimezone():%a %d %b %H:%M:%S}; once approved, must start within"
        f" {request.act_within_seconds} seconds",
        f"plan id:   {approval.digest(request)[:16]}",
    ])


def mismatch(request: ApprovalRequest, service: str, deployment: dict, replicasets: dict[str, dict]) -> str | None:
    """Why the plan doesn't fit what the cluster itself says. The plan came through Temporal, which has no login."""
    order = request.order
    if order.service != service:
        return f"the plan is for {order.service}, not {service}"
    if order.deployment_uid != deployment["metadata"]["uid"]:
        return "the deployment was deleted and recreated"
    if problem := rollback.mislabelled(request, replicasets):
        return problem
    if rollback.current(deployment, replicasets) != order.from_template:
        return f"release {order.from_template} is not the one running now"
    if (found := rollback.revision(replicasets[order.from_template])) != order.from_revision:
        return f"the running release has revision {found}, not {order.from_revision}"
    return None


def newer_choices(request: ApprovalRequest, replicasets: dict[str, dict]) -> list[str]:
    """Earlier releases that are newer than the target. Code allows any known release, so a person should notice this."""
    order, every = request.order, {r.template: r for r in rollback.releases(replicasets)}
    return [r.image for r in every.values()
            if r.template != order.from_template and r.revision > every[order.to_template].revision]


def differences(old: dict, new: dict) -> list[str]:
    """What really changes between two releases: they can share an image and still differ in settings."""
    before, after = (json.dumps(r["spec"]["template"], indent=1, sort_keys=True).splitlines() for r in (old, new))
    return [f"  {line[0]} {line[1:].strip()}" for line in difflib.unified_diff(before, after, n=0, lineterm="")
            if line[0] in "+-" and not line.startswith(("+++", "---")) and rollback.HASH not in line]


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create-key", "approve", "reject"])
    parser.add_argument("--name", required=True, help="your approver name, lowercase")
    parser.add_argument("--service", default="shop-1")
    args = parser.parse_args()
    if args.action == "create-key":
        create_key(args.name)
        print(f"{args.name} can now approve. Private key: {KEYS / args.name}")
        return

    key = Ed25519PrivateKey.from_private_bytes((KEYS / args.name).read_bytes())
    service = TypeAdapter(Service).validate_python(args.service)
    handle = (await connect(ADDRESS)).get_workflow_handle_for(IncidentWorkflow.run, incident_id(service))
    try:
        request = await handle.query(IncidentWorkflow.pending)
        if request is None:
            raise SystemExit("nothing is waiting for a decision")
        print(describe(request))
        deployment, replicasets = await asyncio.to_thread(rollback.read, Cluster(ADMIN_KUBECONFIG, timeout=10), service)
        if problem := mismatch(request, service, deployment, replicasets):
            print(f"WARNING: this plan does not match the cluster: {json.dumps(problem)}")
            if args.action == "approve":
                raise SystemExit("not signed, nothing was sent")
        else:
            order = request.order
            print("what changes, read from the cluster:")
            print("\n".join(differences(replicasets[order.from_template], replicasets[order.to_template])))
            if skipped := newer_choices(request, replicasets):
                print(f"NOTE: this goes back past newer releases: {json.dumps(skipped)}")
        if input(f"Type {args.action} to confirm: ").strip() != args.action:
            raise SystemExit("cancelled, nothing was sent")
        reply = await handle.execute_update(
            IncidentWorkflow.decide, approval.sign(request, args.name, args.action, key, datetime.now(UTC)))
    except RPCError as error:
        raise SystemExit(f"could not reach the incident: {error.message}") from error
    print(("accepted: " if reply.accepted else "refused: ") + reply.detail)


if __name__ == "__main__":
    asyncio.run(main())
