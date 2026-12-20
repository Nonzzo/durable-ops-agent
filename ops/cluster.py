"""The only way this project talks to Kubernetes. Refuses anything but its own disposable cluster."""

import json
import subprocess
from pathlib import Path
from urllib.parse import urlparse

VAR = Path(__file__).resolve().parent.parent / "var"
ADMIN_KUBECONFIG = VAR / "kubeconfig-admin"
AGENT_KUBECONFIG = VAR / "kubeconfig-agent"
CLUSTER_ID = VAR / "cluster-id"
NAMESPACE = "demo"
ALLOWED_CONTEXTS = frozenset({"kind-durable-ops"})
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


class UnsafeCluster(Exception):
    pass


def _run(kubeconfig: Path, context: str, args: tuple[str, ...], stdin: str | None = None,
         timeout: float = 120) -> str:
    try:
        result = subprocess.run(
            ["kubectl", "--kubeconfig", str(kubeconfig), "--context", context, "--cache-dir", str(VAR / "kube-cache"),
             "-n", NAMESPACE, *args],
            input=stdin.encode() if stdin is not None else None, capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"kubectl {' '.join(args[:3])}: no answer within {timeout:g} s") from None
    if result.returncode:
        problem = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"kubectl {' '.join(args)}: {problem}")
    # Decoded by hand: logs can hold any bytes, and text mode would also turn a lone \r into a new line.
    return result.stdout.decode(errors="replace").strip()


def check_config(config: dict) -> str:
    """Return the context name if the kubeconfig can only reach an allowed local cluster."""
    context = config.get("current-context", "")
    if context not in ALLOWED_CONTEXTS:
        raise UnsafeCluster(f"context {context!r} is not on the allowlist")
    contexts = {c["name"]: c["context"] for c in config["contexts"]}
    clusters = {c["name"]: c["cluster"] for c in config["clusters"]}
    cluster = clusters[contexts[context]["cluster"]]
    host = urlparse(cluster["server"]).hostname
    if host not in LOOPBACK or cluster.get("proxy-url"):
        raise UnsafeCluster(f"API server {cluster['server']!r} is not reached directly on loopback")
    return context


class Cluster:
    def __init__(self, kubeconfig: Path, timeout: float = 120):
        if not kubeconfig.is_file():
            raise UnsafeCluster(f"{kubeconfig} does not exist; run `make up`")
        config = json.loads(subprocess.run(
            ["kubectl", "config", "view", "--kubeconfig", str(kubeconfig), "-o", "json"],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout)
        self.kubeconfig = kubeconfig
        self.timeout = timeout
        self.context = check_config(config)
        expected = CLUSTER_ID.read_text().strip() if CLUSTER_ID.is_file() else ""
        if not expected or self.identity() != expected:
            raise UnsafeCluster("this is not the cluster that `make up` created")

    def identity(self) -> str:
        return _run(self.kubeconfig, self.context, ("get", "namespace", NAMESPACE, "-o", "jsonpath={.metadata.uid}"))

    def kubectl(self, *args: str, stdin: str | None = None) -> str:
        return _run(self.kubeconfig, self.context, args, stdin, self.timeout)
