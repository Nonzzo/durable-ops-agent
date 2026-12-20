"""Tomorrow's version of the agent, with the classic mistake: a new step, and no `workflow.patched`. Unsafe on purpose."""

import asyncio

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from durable.activities import IncidentActivities
    from durable.models import Alert, Outcome
    from durable.workflow import STEP, IncidentWorkflow


@workflow.defn(name="IncidentWorkflow")
class BadUpgrade(IncidentWorkflow):
    @workflow.run
    async def run(self, alert: Alert) -> Outcome:
        await workflow.execute_activity_method(IncidentActivities.read_logs, args=[alert, "new"], **STEP)
        return await super().run(alert)


if __name__ == "__main__":
    from durable import worker
    from experiments.bad_upgrade import BadUpgrade as Importable  # Temporal can't load a workflow from __main__

    worker.IncidentWorkflow = Importable
    asyncio.run(worker.main())
