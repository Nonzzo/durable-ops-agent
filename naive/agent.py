"""A simple agent that saves its progress after each step and resumes from there when restarted.

The gap: the rollback and the note saying it happened are two separate writes.
"""

import argparse
import json
import os
import signal
from pathlib import Path

from ops.cluster import AGENT_KUBECONFIG, Cluster
from ops.service import COPIES, failures, settles_to


def run(copy: int, journal: Path, rollback: list[str], crash: str) -> bool:
    cluster = Cluster(AGENT_KUBECONFIG)
    done = json.loads(journal.read_text()) if journal.exists() else {}

    def record(step: str, result) -> None:
        done[step] = result
        temporary = journal.with_suffix(".tmp")
        temporary.write_text(json.dumps(done))
        temporary.replace(journal)

    def crash_point(name: str) -> None:
        if crash == name:
            os.kill(os.getpid(), signal.SIGKILL)

    if "investigate" not in done:
        record("investigate", {"failed_requests": failures(copy)})
        print("investigate: checkout is failing, the last deploy is the suspect", flush=True)

    if "rollback" not in done:
        crash_point("before-rollback")
        output = cluster.kubectl("rollout", "undo", f"deployment/shop-{copy}", *rollback)
        print(f"rollback: {output}", flush=True)
        crash_point("after-rollback")
        record("rollback", output)

    cluster.kubectl("rollout", "status", f"deployment/shop-{copy}", "--timeout=60s")
    fixed = settles_to(copy, healthy=True)
    print(f"verify: {'fixed' if fixed else 'STILL BROKEN'}", flush=True)
    return fixed


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--copy", type=int, required=True, choices=COPIES)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--to-revision", type=int)
    parser.add_argument("--crash", default="", choices=["", "before-rollback", "after-rollback"])
    args = parser.parse_args()
    target = [f"--to-revision={args.to_revision}"] if args.to_revision else []
    raise SystemExit(0 if run(args.copy, args.journal, target, args.crash) else 1)
