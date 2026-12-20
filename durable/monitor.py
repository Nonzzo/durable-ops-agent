"""Watches open incidents from outside, and serves metrics about them.

A dead worker can't report that it is dead, so this is a separate process that reads Temporal itself. It also asks every
open incident a question. Answering forces a worker to replay the incident with the code it runs now, which finds a bad
deploy while the incident is still waiting, before anyone tries to approve it.
"""

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from prometheus_client import CollectorRegistry, Gauge, Histogram, start_http_server
from temporalio.client import Client, WorkflowQueryFailedError
from temporalio.service import RPCError, RPCStatusCode

from durable import timeline
from durable.client import ADDRESS, connect
from durable.workflow import IncidentWorkflow

PORT = 9464
AGENT = "durable-ops-agent"
INCIDENTS = "WorkflowType = 'IncidentWorkflow'"
ANSWER_WITHIN = timedelta(seconds=5)
NO_WORKER, BAD_CODE = "no_worker", "code_does_not_fit"


@dataclass
class Open:
    service: str
    story: timeline.Timeline
    unanswered: str = ""
    detail: str = ""


async def ask(handle) -> tuple[str, str]:
    """Why the incident doesn't answer, or empty."""
    try:
        await handle.query(IncidentWorkflow.pending, rpc_timeout=ANSWER_WITHIN)
        return "", ""
    except WorkflowQueryFailedError as error:
        return BAD_CODE, str(error)
    except RPCError as error:
        # The last one is for a worker that has been gone for a while, but also for code that keeps failing. See look().
        if error.status in (RPCStatusCode.CANCELLED, RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.FAILED_PRECONDITION):
            return NO_WORKER, error.message
        raise


async def look(client: Client) -> list[Open]:
    async def one(found) -> Open | None:
        handle = client.get_workflow_handle(found.id, run_id=found.run_id)
        story, (unanswered, detail) = await asyncio.gather(_story(handle), ask(handle))
        if story.closed:  # it closed while we looked
            return None
        if unanswered and story.code_error:  # only the history tells failing code from a missing worker
            unanswered, detail = BAD_CODE, story.code_error
        return Open(found.id.removeprefix("incident-"), story, unanswered, detail)

    running = [found async for found in client.list_workflows(f"{INCIDENTS} AND ExecutionStatus = 'Running'")]
    return [o for o in await asyncio.gather(*(one(f) for f in running)) if o]


async def _story(handle) -> timeline.Timeline:
    return timeline.read(await handle.fetch_history())


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()

        def gauge(name: str, text: str, *labels: str) -> Gauge:
            return Gauge(name, text, labels, registry=self.registry)

        self.stage = gauge("incident_stage_seconds", "Time since an open incident last moved", "service", "stage")
        self.left = gauge("incident_approval_seconds_left", "Time until a waiting request expires", "service")
        self.unanswered = gauge("incident_unanswered", "1 if no worker can continue this incident", "service", "reason")
        self.success = gauge("incident_monitor_last_success_timestamp_seconds", "When Temporal was last read")
        # The names and labels of the OpenTelemetry GenAI conventions, so agent-gateway's SLO pack works unchanged.
        agent = ("gen_ai_agent_name", "gen_ai_agent_invocation_root", "error_type")
        self.work = Histogram("gen_ai_invoke_agent_duration_seconds", "The agent's own time, without waiting for people",
                              agent, registry=self.registry, buckets=(5, 10, 30, 60, 120, 300, 600, 1800))
        self.calls = Histogram("gen_ai_invoke_agent_tool_calls", "Tool calls in one incident", agent[:1],
                               registry=self.registry, buckets=(1, 2, 4, 8, 16, 32))
        self.tools = Histogram("gen_ai_execute_tool_duration_seconds", "One tool call, retries included",
                               ("gen_ai_tool_name", "error_type"), registry=self.registry, buckets=(1, 5, 10, 30, 60, 120))
        # Start every series at zero. rate() can't see the first value of a series that appears with it.
        for error in ("", *timeline.ERRORS):
            self.work.labels(AGENT, "true", error)
        self.calls.labels(AGENT)
        for tool in timeline.TOOLS:
            for error in ("", "failed"):
                self.tools.labels(tool, error)

    def show(self, incidents: list[Open], now: datetime) -> None:
        for gauge in (self.stage, self.left, self.unanswered):
            gauge.clear()
        for o in incidents:
            self.stage.labels(o.service, o.story.stage).set((now - o.story.stage_since).total_seconds())
            if o.story.expires:
                self.left.labels(o.service).set((o.story.expires - now).total_seconds())
            if o.unanswered:
                self.unanswered.labels(o.service, o.unanswered).set(1)

    def count(self, story: timeline.Timeline) -> None:
        """One closed incident."""
        self.work.labels(AGENT, "true", story.error).observe(story.worked(story.closed).total_seconds())
        tools = [s for s in story.steps if s.name in timeline.TOOLS and s.finished]
        self.calls.labels(AGENT).observe(len(tools))
        for step in tools:
            # Refusing to act on a changed system is the tool working, not failing.
            failed = step.error and step.error not in timeline.STOPPED_ON_PURPOSE
            self.tools.labels(step.name, "failed" if failed else "").observe((step.finished - step.scheduled).total_seconds())


def describe(o: Open, now: datetime) -> str:
    since = now - o.story.stage_since
    text = f"{o.service}: {o.story.stage.replace('_', ' ')}, last moved {timedelta(seconds=int(since.total_seconds()))} ago"
    if o.story.expires:
        text += f", request expires in {timedelta(seconds=int((o.story.expires - now).total_seconds()))}"
    if o.unanswered == NO_WORKER:
        return text + "\n  PROBLEM: no worker answers. Start one, see runbooks/incident-unanswered.md"
    if o.unanswered == BAD_CODE:
        return (text + "\n  PROBLEM: the worker's code does not fit this incident. Go back to the version before, see"
                f" runbooks/incident-unanswered.md\n  {json.dumps(o.detail[:300])}")
    return text + ", answers normally"


async def closed(client: Client):
    async for found in client.list_workflows(f"{INCIDENTS} AND ExecutionStatus != 'Running'"):
        yield found.id, found.run_id


async def watch(client: Client, metrics: Metrics, every: float) -> None:
    """Counts only incidents that close from now on, so a restart never counts one twice."""
    counted: set | None = None
    while True:
        started = time.monotonic()
        try:
            if counted is None:
                counted = {found async for found in closed(client)}
            metrics.show(await look(client), datetime.now(UTC))
            for found in [f async for f in closed(client) if f not in counted]:
                metrics.count(await _story(client.get_workflow_handle(found[0], run_id=found[1])))
                counted.add(found)
            metrics.success.set_to_current_time()
        except RPCError as error:
            print(f"could not read Temporal: {error.message}", file=sys.stderr, flush=True)
        await asyncio.sleep(max(0.0, every - (time.monotonic() - started)))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--address", default=ADDRESS)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--every", type=float, default=10, help="seconds between looks")
    parser.add_argument("--once", action="store_true", help="print the open incidents and stop")
    args = parser.parse_args()
    client = await connect(args.address)
    if args.once:
        incidents = await look(client)
        print("\n".join(describe(o, datetime.now(UTC)) for o in incidents) or "no open incidents")
        return
    metrics = Metrics()
    start_http_server(args.port, addr="127.0.0.1", registry=metrics.registry)
    print(f"metrics on http://127.0.0.1:{args.port}/metrics", flush=True)
    await watch(client, metrics, args.every)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
