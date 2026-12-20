"""Everything that crosses a step boundary. Typed, so a malformed plan fails before it reaches the cluster."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

# The name ends up in kubectl's arguments, so nothing that could be read as an option is allowed.
Service = Annotated[str, Field(pattern=r"^shop-([1-9]|1[0-8])$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApprovalPolicy(Strict):
    wait_seconds: int = Field(default=4 * 3600, ge=1, le=7 * 86400)
    act_within_seconds: int = Field(default=600, ge=1, le=3600)


class Alert(Strict):
    service: Service
    policy: ApprovalPolicy = ApprovalPolicy()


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


class Observation(Strict):
    """What the model is shown. Log lines are whatever the service printed, so anyone who can reach it can write them."""

    service: Service
    evidence: Evidence
    logs: list[str]


class RollbackPlan(Strict):
    action: Literal["rollback"]
    to_template: str = Field(pattern=r"^[a-z0-9]{1,20}$")
    reason: str = Field(max_length=500)


class Escalation(Strict):
    action: Literal["escalate"]
    reason: str = Field(max_length=500)


# The only things a model can ask for. Anything else is refused before it reaches the workflow.
Plan = Annotated[RollbackPlan | Escalation, Field(discriminator="action")]


class RollbackOrder(Strict):
    """An exact change to an exact observed state, with a key that the cluster stores alongside the change."""

    service: Service
    deployment_uid: str
    from_template: str
    from_revision: int
    to_template: str
    key: str


class ApprovalRequest(Strict):
    """Everything the approver is shown, and exactly what their signature covers."""

    order: RollbackOrder
    from_image: str
    to_image: str
    reason: str
    failed_requests: int
    expires_at: AwareDatetime
    act_within_seconds: int


class Decision(Strict):
    digest: str
    approver: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")
    verdict: Literal["approve", "reject"]
    signed_at: AwareDatetime
    signature: str = Field(max_length=200)


class SignedRequest(Strict):
    request: ApprovalRequest
    decision: Decision


class Reply(Strict):
    accepted: bool
    detail: str


class AuditEvent(Strict):
    id: str
    incident: str
    actor: str
    event: str
    detail: str


class Outcome(Strict):
    status: Literal["resolved", "no_action", "rejected", "needs_human"]
    detail: str
