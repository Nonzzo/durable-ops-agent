"""Milestone 5: incidents get stuck while they wait for approval. Does an alert fire, and does the runbook fix it?

Three incidents wait on the real cluster. One loses its worker, one gets a bad upgrade, and one is left alone and must
not alert. The monitor, Prometheus and the alert rules are the real ones, on other ports.
"""

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from durable import monitor, timeline
from durable.client import start_incident
from durable.models import Alert
from experiments import trajectory
from experiments.approver import Approver, pending, send
from experiments.durable_crash import deployment, worker
from experiments.rollback_crash import GOOD, break_service
from experiments.storm import free_port
from ops.cluster import ADMIN_KUBECONFIG, VAR, Cluster
from ops.setup import issue_agent_kubeconfig

SLO = Path(__file__).resolve().parent.parent / "slo"
NAME, IMAGE = "durable-ops-prometheus-test", "prom/prometheus:v3.17.0"
DEAD, BAD, FINE = "shop-1", "shop-2", "shop-3"


def prometheus(folder: Path, metrics: int, port: int) -> subprocess.Popen:
    """The real config and rules, pointed at this run's monitor."""
    for rules in SLO.glob("*.rules.yml"):
        shutil.copy(rules, folder)
    config = (SLO / "prometheus.yml").read_text()
    assert str(monitor.PORT) in config
    (folder / "prometheus.yml").write_text(config.replace(str(monitor.PORT), str(metrics)))
    return subprocess.Popen(
        ["docker", "run", "--rm", "--name", NAME, "-p", f"127.0.0.1:{port}:9090", "-v", f"{folder}:/slo:ro", IMAGE,
         "--config.file=/slo/prometheus.yml"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def firing(port: int) -> dict[str, str]:
    """service: reason, for every IncidentUnanswered alert that is firing. Raises if any other alert fires."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/alerts", timeout=5) as response:
        alerts = [a for a in json.load(response)["data"]["alerts"] if a["state"] == "firing"]
    if other := {a["labels"]["alertname"] for a in alerts} - {"IncidentUnanswered"}:
        raise RuntimeError(f"unexpected alerts: {other}")
    return {a["labels"]["service"]: a["labels"]["reason"] for a in alerts}


async def until(read, wanted, limit: float) -> float:
    """Seconds until `read` returns what is wanted."""
    started, seen = time.monotonic(), "nothing"
    while time.monotonic() - started < limit:
        try:
            if (seen := await asyncio.to_thread(read)) == wanted:
                return time.monotonic() - started
        except (urllib.error.URLError, ConnectionError):
            pass  # Prometheus is still starting
        await asyncio.sleep(0.5)
    raise RuntimeError(f"wanted {wanted} within {limit:.0f} s, last saw {seen}")


async def main() -> None:
    if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode:
        subprocess.run(["docker", "pull", "-q", IMAGE], check=True)  # now, so the download isn't timed as a slow start
    cluster = Cluster(ADMIN_KUBECONFIG)
    issue_agent_kubeconfig(cluster)
    approver = Approver()
    await asyncio.gather(*(asyncio.to_thread(break_service, cluster, int(s.removeprefix("shop-"))) for s in (DEAD, BAD, FINE)))
    before = {s: deployment(cluster, s)["metadata"]["generation"] for s in (DEAD, BAD, FINE)}
    started: list[subprocess.Popen] = []
    with tempfile.TemporaryDirectory(dir=VAR) as folder, open(VAR / "stuck.log", "w") as log:
        async with await WorkflowEnvironment.start_local(
            dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
        ) as env:
            address = env.client.service_client.config.target_host

            def run(service: str, module: str = "durable.worker") -> subprocess.Popen:
                started.append(worker(service, address, "", log, module))
                return started[-1]

            try:
                metrics, port = free_port(), free_port()
                started.append(subprocess.Popen([sys.executable, "-m", "durable.monitor", "--address", address, "--port",
                                                 str(metrics), "--every", "5"], stdout=log, stderr=log))
                started.append(prometheus(Path(folder), metrics, port))
                workers = {s: run(s) for s in (DEAD, BAD, FINE)}
                handles = {s: await start_incident(env.client, Alert(service=s)) for s in workers}
                requests = {s: await pending(h) for s, h in handles.items()}
                await until(lambda: firing(port), {}, 30)

                for service in (DEAD, BAD):
                    workers[service].kill()
                    workers[service].wait()
                workers[BAD] = run(BAD, "experiments.bad_upgrade")
                expected = {DEAD: monitor.NO_WORKER, BAD: monitor.BAD_CODE}
                seconds = await until(lambda: firing(port), expected, 90)
                print(f"both alerts fired {seconds:.0f} s after the workers changed; nothing fired for {FINE}\n")

                print("runbook step 1, look:")
                for incident in sorted(await monitor.look(env.client), key=lambda o: o.service):
                    print("  " + monitor.describe(incident, datetime.now(UTC)).replace("\n", "\n  "))

                print("\nrunbook step 2, start the worker that fits:")
                workers[BAD].kill()
                workers[BAD].wait()
                run(BAD)
                run(DEAD)
                print(f"  both alerts cleared after {await until(lambda: firing(port), {}, 60):.0f} s\n")

                print("runbook step 3, the incidents carry on:")
                failed = []
                for service, handle in handles.items():
                    await send(handle, approver.sign(requests[service]))
                for service, handle in handles.items():
                    outcome = await asyncio.wait_for(handle.result(), 90)
                    history = await handle.fetch_history()
                    after = deployment(cluster, service)
                    changes = after["metadata"]["generation"] - before[service]
                    good = after["spec"]["template"]["spec"]["containers"][0]["image"] == GOOD
                    problems = trajectory.problems(trajectory.steps(history))
                    print(f"  {service}: {outcome.status}: {outcome.detail}, {changes} change {problems or ''}")
                    if outcome.status != "resolved" or changes != 1 or not good or problems:
                        failed.append(service)
                    if service == DEAD:
                        story = timeline.read(history)
                print(f"\nwhat happened to {DEAD}:")
                for at, text in story.lines:
                    print(f"  +{(at - story.opened).total_seconds():>6.1f}s  {text}")
                if failed:
                    sys.exit(f"not resolved as expected: {failed}")
            finally:
                for process in started:
                    process.kill()
                    process.wait()
                subprocess.run(["docker", "rm", "-f", NAME], capture_output=True)  # it outlives the docker command


if __name__ == "__main__":
    asyncio.run(main())
