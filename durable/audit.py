"""An append-only record of who proposed, approved and did what.

Each line holds the hash of the line before it, so editing or removing an earlier line is detectable. Someone who can
write the file could still rebuild the whole chain, or cut lines off the end.
"""

import argparse
import fcntl
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from durable.models import AuditEvent
from ops.cluster import VAR

START = "0" * 64


class BrokenChain(Exception):
    pass


def check(lines: list[bytes]) -> list[dict]:
    previous, entries = START, []
    for number, line in enumerate(lines, 1):
        entry = json.loads(line)
        if entry["previous"] != previous:
            raise BrokenChain(f"line {number} does not follow the line before it")
        previous = hashlib.sha256(line).hexdigest()
        entries.append(entry)
    return entries


def append(path: Path, event: AuditEvent) -> None:
    """Safe to repeat: an event that is already recorded is not written twice."""
    with open(path, "a+b") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0)
        lines = file.read().splitlines()
        if any(entry["id"] == event.id for entry in check(lines)):
            return
        previous = hashlib.sha256(lines[-1]).hexdigest() if lines else START
        entry = {"at": datetime.now(UTC).isoformat(timespec="seconds"), **event.model_dump(), "previous": previous}
        file.write(json.dumps(entry).encode() + b"\n")
        file.flush()
        os.fsync(file.fileno())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Show the audit log and check that nothing in it was altered.")
    parser.add_argument("--audit", type=Path, default=VAR / "audit.jsonl")
    args = parser.parse_args()
    recorded = check(args.audit.read_bytes().splitlines()) if args.audit.is_file() else []
    for e in recorded:
        print(f"{e['at']}  {e['incident']}  {e['actor']:<12} {e['event']:<10} {json.dumps(e['detail'])}")
    print(f"{len(recorded)} entries, chain intact")
