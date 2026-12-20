"""The incident, as decisions only. Temporal replays this code to rebuild its state after a crash, so it must make the
same choices every time: no clock, randomness or I/O here."""

import asyncio
import json
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from durable.activities import MODEL_WAITS, IncidentActivities
    from durable import approval
    from durable.models import (
        Alert, ApprovalRequest, AuditEvent, Decision, Escalation, Evidence, Observation, Outcome, Reply, RollbackOrder,
        RollbackPlan, SignedRequest,
    )

# Temporal's default is to retry forever.
RETRY = RetryPolicy(initial_interval=timedelta(seconds=1), maximum_interval=timedelta(seconds=10), maximum_attempts=5)
STEP = {"start_to_close_timeout": timedelta(seconds=30), "retry_policy": RETRY}
# The gateway already tries each call up to three times, so every attempt here can mean three calls to the provider.
# Few attempts, far apart: after a burst of failures the gateway stops calling that provider for 30 seconds.
MODEL_STEP = {
    "start_to_close_timeout": timedelta(seconds=90),
    "retry_policy": RetryPolicy(initial_interval=MODEL_WAITS[0], backoff_coefficient=MODEL_WAITS[1] / MODEL_WAITS[0],
                                maximum_attempts=len(MODEL_WAITS) + 1),
}


def refusal(plan: RollbackPlan, evidence: Evidence) -> str | None:
    """Code, not the model, decides whether a plan may run."""
    if plan.to_template not in {r.template for r in evidence.releases}:
        return f"plan names an unknown release: {plan.to_template}"
    if plan.to_template == evidence.current:
        return "plan rolls back to the release that is already running"
    return None


@workflow.defn
class IncidentWorkflow:
    def __init__(self) -> None:
        self._request: ApprovalRequest | None = None
        self._decision: Decision | None = None
        self._open = False
        self._events = 0

    @workflow.query
    def pending(self) -> ApprovalRequest | None:
        return self._request if self._open else None

    @workflow.update
    async def decide(self, decision: Decision) -> Reply:
        """Takes the first valid decision. Anything else is refused, and recorded, without closing the request."""
        request = self._request
        if request is None:
            return Reply(accepted=False, detail="nothing is waiting for a decision")
        problem = await workflow.execute_activity_method(
            IncidentActivities.check_decision, SignedRequest(request=request, decision=decision), **STEP)
        # Other decisions may have arrived during that check, so look at the state only now.
        if problem is None and self._decision == decision:
            return Reply(accepted=True, detail="this decision was already recorded")
        if problem is None and self._decision is not None:
            problem = f"{self._decision.approver} already decided: {self._decision.verdict}"
        if problem is None and not self._open:
            problem = "the request has expired"
        if problem:
            await self._record(f"claims {decision.approver}", "refused", f"{decision.verdict}: {problem}")
            return Reply(accepted=False, detail=problem)
        self._decision, self._open = decision, False
        return Reply(accepted=True, detail=f"{decision.verdict} recorded")

    @workflow.run
    async def run(self, alert: Alert) -> Outcome:
        try:
            outcome = await self._handle(alert)
            await self._record("agent", "closed", f"{outcome.status}: {outcome.detail}")
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            outcome = Outcome(status="needs_human", detail=f"{error.activity_type}: {error.cause}")
            if error.activity_type != "record":
                try:
                    await self._record("agent", "closed", f"{outcome.status}: {outcome.detail}")
                except ActivityError:
                    outcome = Outcome(status="needs_human", detail=f"{outcome.detail}; the audit log also failed")
        self._open = False
        await workflow.wait_condition(workflow.all_handlers_finished)
        return outcome

    async def _record(self, actor: str, event: str, detail: str) -> None:
        self._events += 1
        info = workflow.info()
        await workflow.execute_activity_method(IncidentActivities.record, AuditEvent(
            id=f"{info.run_id}/{self._events}", incident=info.workflow_id, actor=actor, event=event, detail=detail,
        ), **STEP)

    async def _ask(self, alert: Alert, evidence: Evidence, plan: RollbackPlan) -> ApprovalRequest:
        info = workflow.info()
        by_template = {r.template: r for r in evidence.releases}
        request = ApprovalRequest(
            order=RollbackOrder(
                service=alert.service,
                deployment_uid=evidence.deployment_uid,
                from_template=evidence.current,
                from_revision=by_template[evidence.current].revision,
                to_template=plan.to_template,
                key=f"{info.workflow_id}/{info.run_id}",
            ),
            from_image=by_template[evidence.current].image,
            to_image=by_template[plan.to_template].image,
            reason=plan.reason,
            failed_requests=evidence.failed_requests,
            expires_at=workflow.now() + timedelta(seconds=alert.policy.wait_seconds),
            act_within_seconds=alert.policy.act_within_seconds,
        )
        await self._record("model", "proposed", f"roll back {alert.service} from {request.from_image} to"
                                                f" {request.to_image}, plan {approval.digest(request)}")
        self._request, self._open = request, True
        try:
            await workflow.wait_condition(lambda: self._decision is not None,
                                          timeout=request.expires_at - workflow.now())
        except asyncio.TimeoutError:
            self._open = False
        return request

    async def _handle(self, alert: Alert) -> Outcome:
        evidence = await workflow.execute_activity_method(IncidentActivities.investigate, alert, **STEP)
        if evidence.failed_requests == 0:
            return Outcome(status="no_action", detail="checkout is healthy")

        logs = []
        # Incidents opened by milestone 3 have no such step, and Temporal must be able to replay them.
        if workflow.patched("read-logs"):
            logs = await workflow.execute_activity_method(
                IncidentActivities.read_logs, args=[alert, evidence.current], **STEP)
        plan = await workflow.execute_activity_method(
            IncidentActivities.propose, Observation(service=alert.service, evidence=evidence, logs=logs), **MODEL_STEP)
        if isinstance(plan, Escalation):
            return Outcome(status="needs_human", detail=f"the model suggests no rollback: {json.dumps(plan.reason)}")
        if problem := refusal(plan, evidence):
            return Outcome(status="needs_human", detail=problem)

        request = await self._ask(alert, evidence, plan)
        if self._decision is None:
            return Outcome(status="needs_human", detail="nobody decided in time")
        # Recorded before acting: if the audit log can't be written, nothing is changed.
        await self._record(self._decision.approver, self._decision.verdict, f"plan {self._decision.digest}")
        if self._decision.verdict == "reject":
            return Outcome(status="rejected", detail=f"rejected by {self._decision.approver}")

        latest = await workflow.execute_activity_method(IncidentActivities.investigate, alert, **STEP)
        if latest.failed_requests == 0:
            return Outcome(status="no_action", detail="checkout recovered while waiting for approval")

        # A dead worker is only noticed when this timeout passes, so keep it short: four kubectl calls of 5 s at most.
        result = await workflow.execute_activity_method(
            IncidentActivities.apply_rollback, SignedRequest(request=request, decision=self._decision),
            start_to_close_timeout=timedelta(seconds=20), retry_policy=RETRY,
        )
        await self._record("agent", "rollback", result)
        fixed = await workflow.execute_activity_method(
            IncidentActivities.verify, alert,
            start_to_close_timeout=timedelta(seconds=70), heartbeat_timeout=timedelta(seconds=25), retry_policy=RETRY,
        )
        if not fixed:
            return Outcome(status="needs_human", detail=f"rollback {result}, but checkout still fails")
        return Outcome(status="resolved", detail=f"rollback {result}")
