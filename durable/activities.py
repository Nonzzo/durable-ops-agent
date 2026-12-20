"""Steps that touch the outside world. Temporal may run any of them more than once."""

import time
from datetime import UTC, datetime
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from durable import approval, audit, rollback
from durable.models import Alert, AuditEvent, Evidence, RollbackPlan, SignedRequest
from ops.service import settles_to, sustained_failures

VERIFY_SECONDS = 45


def scripted_model(evidence: Evidence) -> dict:
    """Stands in for the real model until milestone 4: suggest the release before the current one."""
    older = [r for r in evidence.releases if r.template != evidence.current]
    return {"action": "rollback", "to_template": older[-1].template if older else "none",
            "reason": "checkout started failing after the last deploy"}


class IncidentActivities:
    def __init__(self, cluster, approvers: Path, audit_log: Path, model=scripted_model):
        self.cluster, self.approvers, self.audit_log, self.model = cluster, approvers, audit_log, model

    def all(self) -> list:
        return [self.investigate, self.propose, self.check_decision, self.record, self.apply_rollback, self.verify]

    @activity.defn
    def investigate(self, alert: Alert) -> Evidence:
        deployment, replicasets = rollback.read(self.cluster, alert.service)
        current = rollback.current(deployment, replicasets)
        if current is None or not rollback.settled(deployment):
            raise RuntimeError("the controller has not caught up with the latest change yet")
        return Evidence(
            deployment_uid=deployment["metadata"]["uid"],
            current=current,
            releases=rollback.releases(replicasets),
            failed_requests=sustained_failures(self._copy(alert)),
        )

    @activity.defn
    def propose(self, evidence: Evidence) -> RollbackPlan:
        return RollbackPlan.model_validate(self.model(evidence))

    @activity.defn
    def check_decision(self, signed: SignedRequest) -> str | None:
        return approval.problem(signed.request, signed.decision, approval.load(self.approvers), datetime.now(UTC))

    @activity.defn
    def record(self, event: AuditEvent) -> None:
        audit.append(self.audit_log, event)

    @activity.defn
    def apply_rollback(self, signed: SignedRequest) -> str:
        """Checks the approval again here, next to the write, so no path to the cluster can skip it."""
        refused = approval.problem(signed.request, signed.decision, approval.load(self.approvers), datetime.now(UTC),
                                   to_act=True)
        try:
            return rollback.rollback(self.cluster, signed.request, refused)
        except (rollback.NotApproved, rollback.StaleState) as stop:
            raise ApplicationError(str(stop), type=type(stop).__name__, non_retryable=True) from stop

    @activity.defn
    def verify(self, alert: Alert) -> bool:
        deadline = time.monotonic() + VERIFY_SECONDS
        while time.monotonic() < deadline:
            activity.heartbeat()
            if self._rolled_out(alert.service) and settles_to(self._copy(alert), healthy=True, timeout=5):
                return True
            time.sleep(0.5)
        return False

    def _rolled_out(self, service: str) -> bool:
        deployment, _ = rollback.read(self.cluster, service)
        status, wanted = deployment["status"], deployment["spec"]["replicas"]
        return (status.get("observedGeneration", 0) >= deployment["metadata"]["generation"]
                and status.get("updatedReplicas", 0) == status.get("availableReplicas", 0)
                == status.get("replicas", 0) == wanted)

    @staticmethod
    def _copy(alert: Alert) -> int:
        return int(alert.service.removeprefix("shop-"))
