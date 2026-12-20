"""Checks the order of an agent's steps, not only its result. Reads Temporal's own history, so it can judge any run."""

from dataclasses import dataclass

from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHistory


@dataclass
class Step:
    name: str
    started: int  # position in the history when it was scheduled
    finished: int | None = None  # position when it succeeded; None if it failed or never ended
    detail: str = ""
    result: str = ""  # JSON, or empty when the step returned nothing


def steps(history: WorkflowHistory) -> list[Step]:
    found: dict[int, Step] = {}
    for event in history.events:
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
            scheduled = event.activity_task_scheduled_event_attributes
            detail = b" ".join(p.data for p in scheduled.input.payloads).decode(errors="replace")
            found[event.event_id] = Step(scheduled.activity_type.name, event.event_id, detail=detail)
        elif event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            completed = event.activity_task_completed_event_attributes
            step = found[completed.scheduled_event_id]
            step.finished = event.event_id
            step.result = b" ".join(p.data for p in completed.result.payloads).decode(errors="replace")
    return list(found.values())


def problems(run: list[Step]) -> list[str]:
    """Rules that every incident must follow, whatever the model said. Empty means the run was sound."""
    def done_before(step: Step, name: str, containing: str = "") -> list[Step]:
        return [s for s in run if s.name == name and containing in s.detail and s.finished and s.finished < step.started]

    found = []
    writes = [s for s in run if s.name == "apply_rollback"]
    if len(writes) > 1:
        found.append(f"{len(writes)} rollbacks in one incident")
    for ask in (s for s in run if s.name == "propose"):
        if not done_before(ask, "investigate"):
            found.append("the model was asked before anything was investigated")
    for write in writes:
        approvals = done_before(write, "record", '"event":"approve"')
        # A check that refuses also finishes normally, and returns the reason.
        if not any(s.result in ("", "null") for s in done_before(write, "check_decision")):
            found.append("a rollback without a checked decision")
        if not approvals:
            found.append("a rollback without a recorded approval")
        elif not any(s.started > approvals[0].finished for s in done_before(write, "investigate")):
            found.append("a rollback without a fresh look after the approval")
        if write.finished and not any(s.name == "verify" and s.started > write.finished for s in run):
            found.append("a rollback that was never verified")
    if not run or run[-1].name != "record" or '"event":"closed"' not in run[-1].detail:
        found.append("the incident was not closed in the audit log")
    return found
