import pytest

from ops.cluster import Cluster, UnsafeCluster, check_config


def config(context="kind-durable-ops", server="https://127.0.0.1:6443", **cluster):
    return {
        "current-context": context,
        "contexts": [{"name": context, "context": {"cluster": "c", "user": "u"}}],
        "clusters": [{"name": "c", "cluster": {"server": server, **cluster}}],
    }


def test_accepts_the_project_cluster():
    assert check_config(config()) == "kind-durable-ops"


@pytest.mark.parametrize("bad", [
    config(context="prod"),
    config(context=""),
    config(server="https://ABC.eks.amazonaws.com"),
    config(server="https://127.0.0.1.example.com"),
    config(**{"proxy-url": "http://example.com"}),
])
def test_refuses_anything_else(bad):
    with pytest.raises(UnsafeCluster):
        check_config(bad)


def test_refuses_a_missing_kubeconfig(tmp_path):
    with pytest.raises(UnsafeCluster):
        Cluster(tmp_path / "none")


def test_refuses_a_different_cluster_with_the_right_name(tmp_path, monkeypatch):
    import json
    kubeconfig, identity = tmp_path / "kubeconfig", tmp_path / "id"
    kubeconfig.write_text(json.dumps({"apiVersion": "v1", "kind": "Config", **config()}))
    identity.write_text("ours")
    monkeypatch.setattr("ops.cluster.CLUSTER_ID", identity)
    monkeypatch.setattr(Cluster, "identity", lambda self: "theirs")
    with pytest.raises(UnsafeCluster, match="not the cluster"):
        Cluster(kubeconfig)
    monkeypatch.setattr(Cluster, "identity", lambda self: "ours")
    Cluster(kubeconfig)
