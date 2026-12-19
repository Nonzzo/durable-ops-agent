"""A simple agent that saves its progress after each step and resumes from there when restarted.

The gap: the rollback and the note saying it happened are two separate writes.
"""

import argparse
import json
from pathlib import Path

from ops.cluster import AGENT_KUBECONFIG, Cluster
from ops.faults import FaultyCluster
from ops.service import COPIES, failures, settles_to


def run(copy: int, journal: Path, rollback: list[str], crash: str) -> bool:
    cluster = FaultyCluster(Cluster(AGENT_KUBECONFIG), crash)
    done = json.loads(journal.read_text()) if journal.exists() else {}

    def record(step: str, result) -> None:
        done[step] = result
        temporary = journal.with_suffix(".tmp")
        temporary.write_text(json.dumps(done))
        temporary.replace(journal)

    if "investigate" not in done:
        record("investigate", {"failed_requests": failures(copy)})
        print("investigate: checkout is failing, the last deploy is the suspect", flush=True)

    if "rollback" not in done:
        output = cluster.kubectl("rollout", "undo", f"deployment/shop-{copy}", *rollback)
        print(f"rollback: {output}", flush=True)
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
    parser.add_argument("--crash", default="", help="stop this agent around the rollback; see ops/faults.py")
    args = parser.parse_args()
    target = [f"--to-revision={args.to_revision}"] if args.to_revision else []
    raise SystemExit(0 if run(args.copy, args.journal, target, args.crash) else 1)
