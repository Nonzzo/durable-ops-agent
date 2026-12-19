"""The same workflow and retries as the durable agent, but with a plain `kubectl rollout undo`. Unsafe on purpose."""

import asyncio

from temporalio import activity

from durable.activities import IncidentActivities
from durable.models import RollbackOrder
from durable.worker import main


class UndoActivities(IncidentActivities):
    @activity.defn
    def apply_rollback(self, order: RollbackOrder) -> str:
        return self.cluster.kubectl("rollout", "undo", f"deployment/{order.service}")


if __name__ == "__main__":
    asyncio.run(main(UndoActivities))
