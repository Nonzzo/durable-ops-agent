"""The incident, as decisions only. Temporal replays this code to rebuild its state after a crash, so it must make the
same choices every time: no clock, randomness or I/O here."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from durable.activities import IncidentActivities
    from durable.models import Alert, Evidence, Outcome, RollbackOrder, RollbackPlan

# Temporal's default is to retry forever.
RETRY = RetryPolicy(initial_interval=timedelta(seconds=1), maximum_interval=timedelta(seconds=10), maximum_attempts=5)


def refusal(plan: RollbackPlan, evidence: Evidence) -> str | None:
    """Code, not the model, decides whether a plan may run."""
    if plan.to_template not in {r.template for r in evidence.releases}:
        return f"plan names an unknown release: {plan.to_template}"
    if plan.to_template == evidence.current:
        return "plan rolls back to the release that is already running"
    return None


@workflow.defn
class IncidentWorkflow:
    @workflow.run
    async def run(self, alert: Alert) -> Outcome:
        try:
            return await self._handle(alert)
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            return Outcome(status="needs_human", detail=f"{error.activity_type}: {error.cause}")

    async def _handle(self, alert: Alert) -> Outcome:
        step = {"start_to_close_timeout": timedelta(seconds=30), "retry_policy": RETRY}
        evidence = await workflow.execute_activity_method(IncidentActivities.investigate, alert, **step)
        if evidence.failed_requests == 0:
            return Outcome(status="no_action", detail="checkout is healthy")

        plan = await workflow.execute_activity_method(IncidentActivities.propose, evidence, **step)
        if problem := refusal(plan, evidence):
            return Outcome(status="needs_human", detail=problem)

        info = workflow.info()
        order = RollbackOrder(
            service=alert.service,
            deployment_uid=evidence.deployment_uid,
            from_template=evidence.current,
            to_template=plan.to_template,
            key=f"{info.workflow_id}/{info.run_id}",
        )
        # A dead worker is only noticed when this timeout passes, so keep it short: three kubectl calls of 5 s at most.
        result = await workflow.execute_activity_method(
            IncidentActivities.apply_rollback, order,
            start_to_close_timeout=timedelta(seconds=20), retry_policy=RETRY,
        )
        fixed = await workflow.execute_activity_method(
            IncidentActivities.verify, alert,
            start_to_close_timeout=timedelta(seconds=70), heartbeat_timeout=timedelta(seconds=25), retry_policy=RETRY,
        )
        if not fixed:
            return Outcome(status="needs_human", detail=f"rollback {result}, but checkout still fails")
        return Outcome(status="resolved", detail=f"rollback {result}")
