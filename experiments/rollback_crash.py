"""Milestone 0: does a rollback that is retried after a crash bring the broken version back?"""

import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ops.cluster import ADMIN_KUBECONFIG, VAR, Cluster
from ops.service import COPIES, settles_to
from ops.setup import issue_agent_kubeconfig

MANIFEST = Path(__file__).resolve().parent.parent / "deploy" / "shop.yaml"
GOOD, BAD = "durable-ops/shop:1.0.0", "durable-ops/shop:1.1.0"
SCENARIOS = {
    "undo, no crash": [],
    "undo, killed before": ["--crash", "before-rollback"],
    "undo, killed after": ["--crash", "after-rollback"],
    "to-revision=1, killed after": ["--to-revision", "1", "--crash", "after-rollback"],
}


def wait(cluster: Cluster, copy: int) -> None:
    cluster.kubectl("rollout", "status", f"deployment/shop-{copy}", "--timeout=60s")


def break_service(cluster: Cluster, copy: int) -> None:
    """Start again from a good release (revision 1) followed by a broken one (revision 2)."""
    cluster.kubectl("delete", "deployment", f"shop-{copy}", "--ignore-not-found", "--cascade=foreground", "--timeout=60s")
    cluster.kubectl("apply", "-f", "-", stdin=MANIFEST.read_text().replace("COPY", str(copy)).replace("NODEPORT", str(30080 + copy)))
    wait(cluster, copy)
    cluster.kubectl("set", "image", f"deployment/shop-{copy}", f"shop={BAD}")
    wait(cluster, copy)
    if not settles_to(copy, healthy=False):
        raise RuntimeError("the broken release is not failing, so this trial would prove nothing")


def trial(cluster: Cluster, copy: int, flags: list[str], restart_delay: float) -> dict:
    break_service(cluster, copy)
    journal = VAR / f"journal-{copy}.json"
    journal.unlink(missing_ok=True)
    command = [sys.executable, "-m", "naive.agent", "--copy", str(copy), "--journal", str(journal)]
    before = json.loads(cluster.kubectl("get", "deployment", f"shop-{copy}", "-o", "json"))["metadata"]["generation"]

    result = subprocess.run(command + flags, capture_output=True, text=True)
    crashed = result.returncode == -9
    log = result.stdout
    if ("--crash" in flags) != crashed:
        raise RuntimeError(f"crash did not happen as planned: {result}")
    if crashed:
        time.sleep(restart_delay)
        retry_flags = flags[: flags.index("--crash")]
        result = subprocess.run(command + retry_flags, capture_output=True, text=True)
        log += "-- killed, restarted --\n" + result.stdout

    wait(cluster, copy)
    after = json.loads(cluster.kubectl("get", "deployment", f"shop-{copy}", "-o", "json"))
    image = after["spec"]["template"]["spec"]["containers"][0]["image"]
    healthy = image == GOOD
    if not settles_to(copy, healthy):
        raise RuntimeError(f"traffic does not match the deployed image {image}")
    error = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else ""
    return {
        "changes": after["metadata"]["generation"] - before,
        "final": "good" if healthy else "BROKEN",
        "agent": "error" if error else ("fixed" if result.returncode == 0 else "not fixed"),
        "log": log + error,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--restart-delay", type=float, default=2)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    cluster = Cluster(ADMIN_KUBECONFIG)
    issue_agent_kubeconfig(cluster)
    print(f"{'scenario':<30}{'trial':<7}{'changes':<9}{'final version':<15}agent says")

    def run(copy: int, flags: list[str]) -> list[dict]:
        return [trial(cluster, copy, flags, args.restart_delay) for _ in range(args.trials)]

    with ThreadPoolExecutor(len(SCENARIOS)) as pool:
        pending = {name: pool.submit(run, copy, flags) for copy, (name, flags) in zip(COPIES, SCENARIOS.items())}
        for name, future in pending.items():
            for number, result in enumerate(future.result(), 1):
                print(f"{name:<30}{number:<7}{result['changes']:<9}{result['final']:<15}{result['agent']}", flush=True)
                if args.verbose:
                    print("    " + result["log"].strip().replace("\n", "\n    "), flush=True)


if __name__ == "__main__":
    main()
