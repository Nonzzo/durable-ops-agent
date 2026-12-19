"""Steps that touch the outside world. Temporal may run any of them more than once."""

import os
import signal
import time

from temporalio import activity
from temporalio.exceptions import ApplicationError

from durable import rollback
from durable.models import Alert, Evidence, RollbackOrder, RollbackPlan
from ops.service import failures, settles_to

CRASH_POINTS = ("before-rollback", "after-rollback")


def scripted_model(evidence: Evidence) -> dict:
    """Stands in for the real model until milestone 4: suggest the release before the current one."""
    older = [r for r in evidence.releases if r.template != evidence.current]
    return {"action": "rollback", "to_template": older[-1].template if older else "none",
            "reason": "checkout started failing after the last deploy"}


class IncidentActivities:
    def __init__(self, cluster, model=scripted_model, crash: str = ""):
        self.cluster, self.model, self.crash = cluster, model, crash

    def _crash_point(self, name: str) -> None:
        """For tests: this process kills itself, so it can't hit anything else."""
        if self.crash == name:
            os.kill(os.getpid(), signal.SIGKILL)

    @activity.defn
    def investigate(self, alert: Alert) -> Evidence:
        deployment, replicasets = rollback.read(self.cluster, alert.service)
        current = rollback.current(deployment, replicasets)
        if current is None:
            raise RuntimeError("the current release has no ReplicaSet yet")
        return Evidence(
            deployment_uid=deployment["metadata"]["uid"],
            current=current,
            releases=rollback.releases(replicasets),
            failed_requests=failures(self._copy(alert)),
        )

    @activity.defn
    def propose(self, evidence: Evidence) -> RollbackPlan:
        return RollbackPlan.model_validate(self.model(evidence))

    @activity.defn
    def apply_rollback(self, order: RollbackOrder) -> str:
        self._crash_point("before-rollback")
        try:
            result = rollback.rollback(self.cluster, order)
        except rollback.StaleState as stale:
            raise ApplicationError(str(stale), type="StaleState", non_retryable=True) from stale
        self._crash_point("after-rollback")
        return result

    @activity.defn
    def verify(self, alert: Alert) -> bool:
        deadline = time.monotonic() + 45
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
