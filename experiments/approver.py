"""Throwaway approvers for experiments, kept apart from the real trust list."""

import asyncio
import base64
import json
from datetime import UTC, datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from temporalio.service import RPCError

from durable import approval
from durable.models import ApprovalRequest, Decision, Reply
from durable.workflow import IncidentWorkflow
from ops.cluster import VAR

TRUSTED = VAR / "experiment-approvers.json"
AUDIT = VAR / "experiment-audit.jsonl"
WORKER_FLAGS = ["--approvers", str(TRUSTED), "--audit", str(AUDIT)]


class Approver:
    def __init__(self, name: str = "tester", trusted: bool = True):
        self.name, self.key = name, Ed25519PrivateKey.generate()
        if trusted:
            public = base64.b64encode(self.key.public_key().public_bytes_raw()).decode()
            TRUSTED.write_text(json.dumps({name: public}))

    def sign(self, request: ApprovalRequest, verdict: str = "approve") -> Decision:
        return approval.sign(request, self.name, verdict, self.key, datetime.now(UTC))

    async def approve(self, handle) -> Reply:
        return await send(handle, self.sign(await pending(handle)))


async def pending(handle, timeout: float = 60) -> ApprovalRequest:
    async with asyncio.timeout(timeout):
        while True:
            try:
                if request := await handle.query(IncidentWorkflow.pending):
                    return request
            except RPCError:
                pass  # the worker is still starting
            await asyncio.sleep(0.1)


async def send(handle, decision: Decision) -> Reply:
    return await handle.execute_update(IncidentWorkflow.decide, decision)
