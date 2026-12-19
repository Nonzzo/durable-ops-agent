from temporalio.client import Client, WorkflowHandle
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.contrib.pydantic import pydantic_data_converter

from durable.models import Alert
from durable.workflow import IncidentWorkflow

ADDRESS = "127.0.0.1:7233"


async def connect(address: str = ADDRESS) -> Client:
    return await Client.connect(address, data_converter=pydantic_data_converter)


def queue(service: str) -> str:
    return f"ops-{service}"


async def start_incident(client: Client, alert: Alert) -> WorkflowHandle:
    """One open incident per service: a repeated alert joins the incident that is already running."""
    return await client.start_workflow(
        IncidentWorkflow.run, alert, id=f"incident-{alert.service}", task_queue=queue(alert.service),
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
