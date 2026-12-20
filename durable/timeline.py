"""Rebuilds what happened in an incident from Temporal's history. It asks no worker, so it works when they are all dead."""

import argparse
import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from temporalio.api.enums.v1 import EventType, WorkflowTaskFailedCause
from temporalio.api.failure.v1 import Failure
from temporalio.client import WorkflowHistory

from durable.client import connect, incident_id

# What the agent does to the world. Asking the model, checking a signature and writing the audit log are not tools.
TOOLS = {"investigate", "read_logs", "apply_rollback", "verify"}
STOPPED_ON_PURPOSE = {"StaleState", "NotApproved"}
BLAME = {"ModelUnavailable": "model_unavailable", "InvalidPlan": "invalid_plan"}
ERRORS = ("model_unavailable", "invalid_plan", "step_failed", "not_fixed", "terminated")


@dataclass
class Step:
    name: str
    scheduled: datetime
    finished: datetime | None = None
    attempts: int = 1
    error: str = ""
    result: str = ""


@dataclass
class Timeline:
    opened: datetime
    closed: datetime | None = None
    steps: list[Step] = field(default_factory=list)
    lines: list[tuple[datetime, str]] = field(default_factory=list)
    waiting_since: datetime | None = None  # set while a person has not decided
    expires: datetime | None = None
    last_progress: datetime | None = None
    waited: timedelta = timedelta()
    outcome: dict = field(default_factory=dict)
    code_error: str = ""  # set while the newest try to run the workflow code has failed
    error: str = ""  # why the agent failed at its job; empty if it did it, or stopped on purpose

    def worked(self, now: datetime) -> timedelta:
        """The agent's own time. Waiting for a person is not the agent being slow."""
        waiting = now - self.waiting_since if self.waiting_since else timedelta()
        return (self.closed or now) - self.opened - self.waited - waiting

    @property
    def stage(self) -> str:
        return "closed" if self.closed else "waiting_for_approval" if self.waiting_since else "working"

    @property
    def stage_since(self) -> datetime:
        return self.waiting_since or self.last_progress or self.opened


def _failure(failure: Failure) -> tuple[str, str]:
    """(type, text). A timeout can carry the last real error, which says more. Other causes are only details."""
    while failure.HasField("timeout_failure_info") and failure.HasField("cause"):
        failure = failure.cause
    if failure.HasField("timeout_failure_info"):
        return "Timeout", "no answer in time, so its worker probably died or froze"
    return failure.application_failure_info.type or "Error", failure.message


def _text(payloads) -> str:
    return b" ".join(p.data for p in payloads.payloads).decode(errors="replace")


def read(history: WorkflowHistory) -> Timeline:
    events = history.events
    timeline = Timeline(opened=events[0].event_time.ToDatetime(UTC))
    steps: dict[int, Step] = {}
    worker = ""
    for event in events:
        at, kind = event.event_time.ToDatetime(UTC), EventType.Name(event.event_type).removeprefix("EVENT_TYPE_")
        say = lambda text: timeline.lines.append((at, text))  # noqa: B023, E731
        if kind == "WORKFLOW_EXECUTION_STARTED":
            say("alert received, incident opened")
        elif kind == "WORKFLOW_TASK_STARTED":
            identity = event.workflow_task_started_event_attributes.identity
            if worker and identity != worker:
                say(f"another worker took over ({worker} to {identity}) and replayed {event.event_id - 1} events")
            worker = identity
        elif kind == "WORKFLOW_TASK_FAILED":
            failed = event.workflow_task_failed_event_attributes
            cause = WorkflowTaskFailedCause.Name(failed.cause).removeprefix("WORKFLOW_TASK_FAILED_CAUSE_")
            timeline.code_error = failed.failure.message or cause.lower()
            say(f"the workflow code failed ({cause.lower()}): {failed.failure.message[:160]}")
        elif kind == "WORKFLOW_TASK_COMPLETED":
            timeline.code_error = ""
        elif kind == "ACTIVITY_TASK_SCHEDULED":
            steps[event.event_id] = Step(event.activity_task_scheduled_event_attributes.activity_type.name, at)
        elif kind == "ACTIVITY_TASK_STARTED":
            started = event.activity_task_started_event_attributes
            step = steps[started.scheduled_event_id]
            step.attempts = started.attempt
            if started.attempt > 1:
                say(f"{step.name}: attempt {started.attempt} started; the one before: {_failure(started.last_failure)[1][:160]}")
        elif kind == "ACTIVITY_TASK_COMPLETED":
            done = event.activity_task_completed_event_attributes
            step = steps[done.scheduled_event_id]
            step.finished, step.result = at, _text(done.result)
            if step.name not in ("record", "check_decision"):
                say(f"{step.name}: done" + (f", {step.result}" if step.name in ("apply_rollback", "verify") else ""))
        elif kind in ("ACTIVITY_TASK_FAILED", "ACTIVITY_TASK_TIMED_OUT"):
            failed = getattr(event, f"{kind.lower()}_event_attributes")
            step = steps[failed.scheduled_event_id]
            step.finished = at
            step.error, why = _failure(failed.failure)
            say(f"{step.name}: gave up, {why[:160]}")
        elif kind == "TIMER_STARTED":  # the workflow's only timer is the wait for a decision
            limit = event.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta()
            timeline.waiting_since, timeline.expires = at, at + limit
            say(f"waiting for a person, for at most {limit}")
        elif kind in ("TIMER_CANCELED", "TIMER_FIRED") and timeline.waiting_since:
            waited = at - timeline.waiting_since
            timeline.waited += waited
            timeline.waiting_since = timeline.expires = None
            say(("decision accepted" if kind == "TIMER_CANCELED" else "nobody decided in time") + f" after {waited}")
        elif kind == "WORKFLOW_EXECUTION_COMPLETED":
            timeline.closed = at
            timeline.outcome = json.loads(_text(event.workflow_execution_completed_event_attributes.result))
            say(f"closed: {timeline.outcome['status']}: {timeline.outcome['detail']}")
        elif kind in ("WORKFLOW_EXECUTION_TERMINATED", "WORKFLOW_EXECUTION_FAILED", "WORKFLOW_EXECUTION_CANCELED",
                      "WORKFLOW_EXECUTION_TIMED_OUT"):
            timeline.closed, timeline.error = at, "terminated"
            say(kind.removeprefix("WORKFLOW_EXECUTION_").lower().replace("_", " "))
        if not kind.startswith("WORKFLOW_TASK"):
            timeline.last_progress = at
    timeline.steps = list(steps.values())
    # Temporal records that a step started only once it ends, so this is all that shows of a step whose worker just died.
    timeline.lines += [(s.scheduled, f"{s.name}: no result yet, it may have run") for s in timeline.steps if not s.finished]
    timeline.lines.sort(key=lambda line: line[0])
    if timeline.closed and timeline.waiting_since:  # ended while waiting
        timeline.waited += timeline.closed - timeline.waiting_since
        timeline.waiting_since = None
    if timeline.outcome.get("status") == "needs_human":
        detail = timeline.outcome["detail"]
        # Other steps can fail without ending the incident, such as checking one person's decision.
        fatal = [s.error for s in timeline.steps if s.error and detail.startswith(f"{s.name}: ")]
        if fatal:
            timeline.error = "" if fatal[-1] in STOPPED_ON_PURPOSE else BLAME.get(fatal[-1], "step_failed")
        elif detail.startswith("plan "):  # refused by the workflow itself, so no step failed
            timeline.error = "invalid_plan"
        elif any(s.name == "verify" and s.result == "false" for s in timeline.steps):
            timeline.error = "not_fixed"
    return timeline


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--service", default="shop-1")
    args = parser.parse_args()
    timeline = read(await (await connect()).get_workflow_handle(incident_id(args.service)).fetch_history())
    for at, text in timeline.lines:
        # Quoted, because it can hold text from a model or an attacker.
        print(f"{at.astimezone():%d %b %H:%M:%S}  +{(at - timeline.opened).total_seconds():>7.1f}s  {json.dumps(text)[1:-1]}")
    now = datetime.now(UTC)
    worked = timeline.worked(now)
    waited = (timeline.closed or now) - timeline.opened - worked
    print(f"the agent worked for {worked.total_seconds():.0f} s and waited for a person for {waited.total_seconds():.0f} s")


if __name__ == "__main__":
    asyncio.run(main())
