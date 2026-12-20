"""The same workflow and retries as the durable agent, but with a plain `kubectl rollout undo`. Unsafe on purpose."""

import asyncio

from temporalio import activity

from durable.activities import IncidentActivities
from durable.models import SignedRequest
from durable.worker import main


class UndoActivities(IncidentActivities):
    @activity.defn
    def apply_rollback(self, signed: SignedRequest) -> str:
        return self.cluster.kubectl("rollout", "undo", f"deployment/{signed.request.order.service}")


if __name__ == "__main__":
    asyncio.run(main(UndoActivities))
