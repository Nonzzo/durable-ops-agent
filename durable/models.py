"""Everything that crosses a step boundary. Typed, so a malformed plan fails before it reaches the cluster."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

# The name ends up in kubectl's arguments, so nothing that could be read as an option is allowed.
Service = Annotated[str, Field(pattern=r"^shop-([1-9]|1[0-8])$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Alert(Strict):
    service: Service


class Release(Strict):
    """A release is named by its pod template hash, which survives a rollback. Revision numbers don't."""

    template: str
    revision: int
    image: str


class Evidence(Strict):
    deployment_uid: str
    current: str
    releases: list[Release]
    failed_requests: int


class RollbackPlan(Strict):
    action: Literal["rollback"]
    to_template: str
    reason: str


class RollbackOrder(Strict):
    """An exact change to an exact observed state, with a key that the cluster stores alongside the change."""

    service: Service
    deployment_uid: str
    from_template: str
    to_template: str
    key: str


class Outcome(Strict):
    status: Literal["resolved", "no_action", "needs_human"]
    detail: str
