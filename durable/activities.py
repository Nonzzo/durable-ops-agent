"""Steps that touch the outside world. Temporal may run any of them more than once."""

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import TypeAdapter, ValidationError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from durable import approval, audit, rollback
from durable.model import ModelUnavailable, scripted_model
from durable.models import Alert, AuditEvent, Evidence, Observation, Plan, SignedRequest
from ops.service import settles_to, sustained_failures

VERIFY_SECONDS = 45


LOG_LINES, LOG_WIDTH = 40, 300
MODEL_WAITS = (timedelta(seconds=10), timedelta(seconds=30))  # before the second and third try
PLAN = TypeAdapter(Plan)


def parse_plan(reply: str) -> Plan:
    """Raises ApplicationError for anything that isn't exactly an allowed plan."""
    try:
        return PLAN.validate_json(reply)
    except ValidationError as error:
        why = "; ".join(sorted({e["type"] for e in error.errors()}))
        # Quoted, because it ends up in a person's terminal.
        raise ApplicationError(f"the model's reply is not an allowed plan ({why}): {json.dumps(reply[:200])}",
                               type="InvalidPlan", non_retryable=True) from error


class IncidentActivities:
    def __init__(self, cluster, approvers: Path, audit_log: Path, model=scripted_model, now=lambda: datetime.now(UTC)):
        self.cluster, self.approvers, self.audit_log, self.model = cluster, approvers, audit_log, model
        self.now = now  # tests of long waits move it forward

    def all(self) -> list:
        return [self.investigate, self.read_logs, self.propose, self.check_decision, self.record, self.apply_rollback,
                self.verify]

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
    def read_logs(self, alert: Alert, template: str) -> list[str]:
        """Helpful, not essential: an incident goes on without them."""
        try:
            text = self.cluster.kubectl("logs", "-l", f"app={alert.service},{rollback.HASH}={template}",
                                        f"--tail={LOG_LINES}")
        except RuntimeError:
            return ["(the logs could not be read)"]
        # Not splitlines(): it also splits on characters that a user can put inside a line, which would forge a new one.
        return [line[:LOG_WIDTH] for line in text.split("\n")[-2 * LOG_LINES:]]

    @activity.defn
    def propose(self, seen: Observation) -> Plan:
        try:
            reply = self.model(seen)
        except ModelUnavailable as error:
            ours = MODEL_WAITS[min(activity.info().attempt, len(MODEL_WAITS)) - 1]
            # Retry-After may only make the wait longer. Obeying a short one used up every try within seconds.
            asked = timedelta(seconds=error.wait or 0)
            raise ApplicationError(str(error), type="ModelUnavailable", non_retryable=not error.retry,
                                   next_retry_delay=max(ours, asked)) from error
        return parse_plan(reply)

    @activity.defn
    def check_decision(self, signed: SignedRequest) -> str | None:
        return approval.problem(signed.request, signed.decision, approval.load(self.approvers), self.now())

    @activity.defn
    def record(self, event: AuditEvent) -> None:
        audit.append(self.audit_log, event)

    @activity.defn
    def apply_rollback(self, signed: SignedRequest) -> str:
        """Checks the approval again here, next to the write, so no path to the cluster can skip it."""
        refused = approval.problem(signed.request, signed.decision, approval.load(self.approvers), self.now(),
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
