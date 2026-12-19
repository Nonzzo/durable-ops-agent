"""Creates the namespace, the agent's limited credentials and the cluster's identity file."""

import json
import os
import subprocess

from ops.cluster import ADMIN_KUBECONFIG, AGENT_KUBECONFIG, CLUSTER_ID, NAMESPACE, Cluster, _run, check_config


def view(kubeconfig) -> dict:
    return json.loads(subprocess.run(
        ["kubectl", "config", "view", "--raw", "--kubeconfig", str(kubeconfig), "-o", "json"],
        capture_output=True, text=True, check=True,
    ).stdout)


def issue_agent_kubeconfig(admin: Cluster) -> None:
    """Same cluster, but the agent's own service account instead of the admin certificate."""
    config = view(ADMIN_KUBECONFIG)
    token = admin.kubectl("create", "token", "ops-agent", "--duration=8h")
    config["users"] = [{"name": "ops-agent", "user": {"token": token}}]
    for context in config["contexts"]:
        context["context"]["user"] = "ops-agent"
    AGENT_KUBECONFIG.touch(mode=0o600)
    os.chmod(AGENT_KUBECONFIG, 0o600)
    AGENT_KUBECONFIG.write_text(json.dumps(config))


if __name__ == "__main__":
    context = check_config(view(ADMIN_KUBECONFIG))
    _run(ADMIN_KUBECONFIG, context, ("apply", "-f", "deploy/base.yaml"))
    uid = _run(ADMIN_KUBECONFIG, context, ("get", "namespace", NAMESPACE, "-o", "jsonpath={.metadata.uid}"))
    CLUSTER_ID.write_text(uid)
    issue_agent_kubeconfig(Cluster(ADMIN_KUBECONFIG))
    print("ready: cluster durable-ops, namespace demo")
