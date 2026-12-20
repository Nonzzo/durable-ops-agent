"""Signed approvals. A signature covers one exact request and one verdict, so it can't be reused, edited or borrowed."""

import base64
import binascii
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from durable.models import ApprovalRequest, Decision

CLOCK_SKEW = timedelta(seconds=30)


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(request: ApprovalRequest) -> str:
    return hashlib.sha256(canonical(request.model_dump(mode="json"))).hexdigest()


def _message(decision: Decision) -> bytes:
    return b"durable-ops-agent approval v1\n" + canonical(decision.model_dump(mode="json", exclude={"signature"}))


def sign(request: ApprovalRequest, approver: str, verdict: str, key: Ed25519PrivateKey, now: datetime) -> Decision:
    unsigned = Decision(digest=digest(request), approver=approver, verdict=verdict, signed_at=now, signature="")
    return unsigned.model_copy(update={"signature": base64.b64encode(key.sign(_message(unsigned))).decode()})


def load(path: Path) -> dict[str, str]:
    """Trusted approvers and their public keys. Read every time, so removing someone takes effect at once."""
    return json.loads(path.read_text()) if path.is_file() else {}


def problem(request: ApprovalRequest, decision: Decision, approvers: dict[str, str], now: datetime,
            to_act: bool = False) -> str | None:
    """Why this decision can't be accepted, or None. With `to_act`, whether it allows the change right now."""
    if decision.approver not in approvers:
        return f"{decision.approver} is not an approver"
    try:
        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(approvers[decision.approver]))
        public.verify(base64.b64decode(decision.signature, validate=True), _message(decision))
    except (InvalidSignature, binascii.Error):
        return f"the signature is not {decision.approver}'s"
    if decision.digest != digest(request):
        return "the signature is for a different plan"
    if decision.signed_at > now + CLOCK_SKEW:
        return "the decision is dated in the future"
    if decision.signed_at >= request.expires_at:
        return "the request had already expired"
    if to_act:
        if decision.verdict != "approve":
            return "the plan was rejected"
        if now > decision.signed_at + timedelta(seconds=request.act_within_seconds):
            return "the approval is too old to act on"
    elif now >= request.expires_at:
        return "the request has expired"
    return None
