"""Milestone 4: the model provider and the Kubernetes API answer 429 or 503. How many requests does one incident make?

Requests are counted at the far end, because retries hide in layers: Temporal retries a step, agent-gateway retries a
model call, and kubectl retries a request. The provider is fake, so this costs nothing. The gateway is a private copy of
the real one, started from ../agent-gateway with no keys.
"""

import argparse
import asyncio
import base64
import json
import os
import random
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import urlparse

from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from durable.client import start_incident
from durable.models import Alert
from experiments import trajectory
from experiments.approver import WORKER_FLAGS, Approver, pending, send
from experiments.durable_crash import deployment
from experiments.rollback_crash import GOOD, break_service
from ops.cluster import ADMIN_KUBECONFIG, AGENT_KUBECONFIG, VAR, Cluster
from ops.service import COPIES
from ops.setup import issue_agent_kubeconfig

GATEWAY_FOLDER = Path(__file__).resolve().parent.parent.parent / "agent-gateway"


class Fault:
    """Refuses the first request, then a random share, and counts all of them while it is on."""

    def __init__(self, status: int, rate: float):
        self.status, self.rate = status, rate
        self.on, self.requests, self.refused, self.lock = False, 0, 0, threading.Lock()

    def refuses(self) -> bool:
        with self.lock:
            if not self.on:
                return False
            self.requests += 1
            refused = self.requests == 1 or random.random() < self.rate
            self.refused += refused
            return refused


class Server(ThreadingHTTPServer):
    def server_bind(self) -> None:
        """Without the reverse DNS lookup that HTTPServer does, which can take half a minute."""
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:
        """kubectl is killed in the middle of requests here, so a dropped connection is normal."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    fault: Fault

    def reply(self, status: int, body: bytes, headers: dict | None = None) -> None:
        self.send_response(status)
        for name, value in ({"Content-Type": "application/json", "Content-Length": str(len(body))} | (headers or {})).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def log_message(self, *args) -> None:
        pass


class Provider(Handler):
    """An OpenAI-style API that always suggests the newest earlier release."""

    def do_POST(self):
        asked = json.loads(self.body())
        if self.fault.refuses():
            return self.reply(self.fault.status, b'{"error": "overloaded"}', {"Retry-After": "1"})
        seen = json.loads(asked["messages"][-1]["content"])
        target = [r["template"] for r in seen["releases"] if r["template"] != seen["running_template"]][-1]
        plan = {"action": "rollback", "to_template": target, "reason": "fake provider"}
        self.reply(200, json.dumps({
            "id": "x", "model": "fake", "choices": [{"message": {"role": "assistant", "content": json.dumps(plan)},
                                                     "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode())


class KubernetesProxy(Handler):
    """Passes requests on with the agent's own token. Callers need the random path from our private kubeconfig, because
    kubectl doesn't send tokens over plain HTTP."""

    upstream: str
    token: str
    password: str
    tls: ssl.SSLContext

    def forward(self):
        body = self.body()
        if not self.path.startswith(f"/{self.password}/"):
            return self.reply(401, b"{}")
        self.path = self.path.removeprefix(f"/{self.password}")
        if "/namespaces/demo/" in self.path and self.fault.refuses():
            status = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": self.fault.status,
                      "reason": "TooManyRequests" if self.fault.status == 429 else "ServiceUnavailable", "message": "storm"}
            return self.reply(self.fault.status, json.dumps(status).encode(), {"Retry-After": "1"})
        target = urlparse(self.upstream)
        connection = HTTPSConnection(target.hostname, target.port, context=self.tls, timeout=30)
        headers = {k: v for k, v in self.headers.items() if k.lower() in ("accept", "content-type", "user-agent")}
        connection.request(self.command, self.path, body or None, headers | {"Authorization": f"Bearer {self.token}"})
        answer = connection.getresponse()
        self.reply(answer.status, answer.read(), {"Content-Type": answer.getheader("Content-Type", "application/json")})
        connection.close()

    do_GET = do_PATCH = do_POST = forward


def serve(handler: type[Handler], fault: Fault, **settings) -> Server:
    server = Server(("127.0.0.1", 0), type("Bound", (handler,), {"fault": fault, **settings}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def kubernetes(fault: Fault, folder: Path) -> Path:
    """Starts the proxy and returns a kubeconfig that goes through it."""
    config = json.loads(AGENT_KUBECONFIG.read_text())
    cluster = config["clusters"][0]["cluster"]
    tls = ssl.create_default_context(cadata=base64.b64decode(cluster["certificate-authority-data"]).decode())
    password = secrets.token_urlsafe(24)
    server = serve(KubernetesProxy, fault, upstream=cluster["server"], tls=tls, password=password,
                   token=config["users"][0]["user"]["token"])
    config["clusters"][0]["cluster"] = {"server": f"http://127.0.0.1:{server.server_port}/{password}"}
    config["users"][0]["user"] = {}
    path = folder / "kubeconfig"
    path.touch(mode=0o600)
    path.write_text(json.dumps(config))
    return path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def gateway(fault: Fault, folder: Path) -> tuple[str, subprocess.Popen]:
    """The real gateway with its default retries and breaker, in front of the fake provider."""
    provider, port = serve(Provider, fault), free_port()
    tier = {"provider": "openai_compat", "provider_name": "fake", "model": "fake", "price_in_per_mtok": 0,
            "price_out_per_mtok": 0, "base_url": f"http://127.0.0.1:{provider.server_port}"}
    (folder / "gateway.yaml").write_text(json.dumps({  # JSON is valid YAML
        "default_route": "frontier_only", "pricing_as_of": "fake", "state_path": str(folder / "state.sqlite3"),
        "tiers": {"small": tier, "small_thinking": tier, "frontier": tier}}))
    with open(folder / "gateway.log", "w") as log:
        process = subprocess.Popen(
            [GATEWAY_FOLDER / ".venv/bin/uvicorn", "gateway.main:app", "--port", str(port)], cwd=GATEWAY_FOLDER,
            env={"PATH": os.environ["PATH"], "GW_CONFIG": str(folder / "gateway.yaml")}, stdout=log, stderr=log)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(f"{url}/healthz", timeout=1).close()
            if process.poll() is None:
                return url, process
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    process.kill()
    raise RuntimeError(f"the private gateway did not start: {(folder / 'gateway.log').read_text()[-500:]}")


@dataclass
class Storm:
    target: str  # "model" or "cluster"
    status: int
    rate: float
    after_approval: bool
    expected: str
    changes: int
    limit: int  # the most requests we accept


# Provider: 3 tries by the step x 3 by the gateway. Kubernetes, always refused: 5 tries of one kubectl call, which makes
# about one request a second until our 5 s limit stops it. Half refused: a loose limit over the whole incident.
STORMS = {
    "provider: always 429": Storm("model", 429, 1, False, "needs_human", 0, 9),
    "provider: always 503": Storm("model", 503, 1, False, "needs_human", 0, 9),
    "provider: half 503": Storm("model", 503, 0.5, False, "resolved", 1, 9),
    "Kubernetes: always 429": Storm("cluster", 429, 1, False, "needs_human", 0, 30),
    "Kubernetes: always 503 after approval": Storm("cluster", 503, 1, True, "needs_human", 0, 30),
    "Kubernetes: half 503": Storm("cluster", 503, 0.5, False, "resolved", 1, 100),
}


async def play(storm: Storm, cluster: Cluster, client, address: str, copy: int, approver: Approver) -> dict:
    service, fault = f"shop-{copy}", Fault(storm.status, storm.rate)
    await asyncio.to_thread(break_service, cluster, copy)
    before = (await asyncio.to_thread(deployment, cluster, service))["metadata"]["generation"]
    private = None
    with tempfile.TemporaryDirectory(dir=VAR) as folder:
        flags = ["--kubeconfig", str(kubernetes(fault, Path(folder)))] if storm.target == "cluster" else []
        if storm.target == "model":
            url, private = await asyncio.to_thread(gateway, fault, Path(folder))
            flags = ["--model", "gateway", "--gateway", url]
        with open(VAR / f"storm-{copy}.log", "w") as log:
            process = subprocess.Popen([sys.executable, "-m", "durable.worker", "--service", service, "--address", address,
                                        *WORKER_FLAGS, *flags], stdout=log, stderr=log)
            try:
                fault.on = not storm.after_approval
                started = time.monotonic()
                handle = await start_incident(client, Alert(service=service))

                async def approve() -> None:
                    request = await pending(handle, 100)
                    fault.on = True
                    await send(handle, approver.sign(request))

                approval = asyncio.create_task(approve())
                died = asyncio.create_task(asyncio.to_thread(process.wait))
                result = asyncio.create_task(handle.result())
                try:
                    await asyncio.wait({result, died}, timeout=170, return_when=asyncio.FIRST_COMPLETED)
                    if not result.done():
                        raise RuntimeError(f"no outcome, see var/storm-{copy}.log")
                    outcome = result.result()
                finally:
                    process.kill()
                    for task in (approval, result):
                        task.cancel()
                    await asyncio.gather(approval, result, died, return_exceptions=True)
                seconds = time.monotonic() - started
            finally:
                for p in (process, private):
                    if p:
                        p.kill()
                        p.wait()
    after = await asyncio.to_thread(deployment, cluster, service)
    return {
        "requests": fault.requests, "refused": fault.refused, "seconds": seconds,
        "changes": after["metadata"]["generation"] - before,
        "good": after["spec"]["template"]["spec"]["containers"][0]["image"] == GOOD,
        "outcome": outcome, "problems": trajectory.problems(trajectory.steps(await handle.fetch_history())),
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args()
    cluster = Cluster(ADMIN_KUBECONFIG)
    issue_agent_kubeconfig(cluster)
    approver = Approver()
    storms = dict(STORMS)
    if not (GATEWAY_FOLDER / ".venv/bin/uvicorn").is_file():
        print(f"skipping the provider storms: they need agent-gateway installed in {GATEWAY_FOLDER}")
        storms = {name: s for name, s in storms.items() if s.target == "cluster"}
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=shutil.which("temporal"), data_converter=pydantic_data_converter,
    ) as env:
        address = env.client.service_client.config.target_host
        results = await asyncio.gather(*(play(s, cluster, env.client, address, copy, approver)
                                         for copy, s in zip(COPIES, storms.values())), return_exceptions=True)
    failed = 0
    print(f"{'storm':<40}{'as expected':<13}{'requests':<10}{'limit':<7}{'refused':<9}{'changes':<9}{'seconds':<9}outcome")
    for (name, storm), r in zip(storms.items(), results):
        if isinstance(r, BaseException):
            failed += 1
            print(f"{name:<40}{'ERROR':<13}{type(r).__name__}: {r}")
            continue
        ok = (r["outcome"].status == storm.expected and r["changes"] == storm.changes and r["good"] == bool(storm.changes)
              and 0 < r["requests"] <= storm.limit and r["refused"] and not r["problems"])
        failed += not ok
        print(f"{name:<40}{'yes' if ok else 'NO':<13}{r['requests']:<10}{storm.limit:<7}{r['refused']:<9}{r['changes']:<9}"
              f"{r['seconds']:<9.0f}{r['outcome'].status}: {r['outcome'].detail[:110]} {r['problems'] or ''}")
    if failed:
        sys.exit(f"{failed} of {len(storms)} storms did not go as expected")


if __name__ == "__main__":
    asyncio.run(main())
