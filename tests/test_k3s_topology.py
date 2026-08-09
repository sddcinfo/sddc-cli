"""Tests for ``sddc k3s topology`` data collection.

The collector folds kubectl + helm JSON into the admin-console shape. Pins:
the ``state`` pill token (error when kubectl is down, ok only when every node
is Ready and there are no problem pods), Succeeded pods count as done not a
fault, GPU is detected from ``runtimeClassName: nvidia`` (the passthrough
model), and the ReplicaSet hash is stripped from a pod's owner.
"""

from __future__ import annotations

from sddc.commands.k3s import topology


def _node(name="n1", ready=True, gpu=0):
    cap = {"cpu": "20", "memory": "131932064Ki"}
    if gpu:
        cap["nvidia.com/gpu"] = str(gpu)
    return {
        "metadata": {
            "name": name,
            "labels": {"node-role.kubernetes.io/control-plane": "true"},
            "creationTimestamp": "2026-06-02T07:34:37Z",
        },
        "status": {
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "addresses": [{"type": "InternalIP", "address": "192.168.1.168"}],
            "capacity": cap,
            "nodeInfo": {
                "kubeletVersion": "v1.35.5+k3s1",
                "osImage": "Ubuntu 24.04",
                "containerRuntimeVersion": "containerd://2.2",
                "architecture": "arm64",
            },
        },
    }


def _pod(
    name,
    ns="meeting-scribe",
    ready=True,
    phase="Running",
    restarts=0,
    gpu=False,
    owner_kind="ReplicaSet",
    owner_name=None,
):
    owner_name = owner_name or f"{name}-7d9c8f"
    return {
        "metadata": {
            "name": name,
            "namespace": ns,
            "ownerReferences": [{"kind": owner_kind, "name": owner_name}],
            "creationTimestamp": "2026-06-07T10:32:01Z",
        },
        "spec": {
            "nodeName": "n1",
            "containers": [{"name": "c", "image": "img:1"}],
            **({"runtimeClassName": "nvidia"} if gpu else {}),
        },
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{"ready": ready, "restartCount": restarts}],
        },
    }


def _install(monkeypatch, nodes=None, pods=None, services=None, helm=None):
    docs = {
        "nodes": {"items": nodes if nodes is not None else [_node()]},
        "pods": {"items": pods if pods is not None else []},
        "services": {"items": services if services is not None else []},
    }

    def fake_kubectl(args, timeout=15):
        if "nodes" in args:
            return docs["nodes"]
        if "pods" in args:
            return docs["pods"]
        if "services" in args:
            return docs["services"]
        return {"items": []}

    monkeypatch.setattr(topology, "_kubectl_json", fake_kubectl)
    monkeypatch.setattr(topology, "_helm_json", lambda args, timeout=15: helm or [])


def test_kubectl_unavailable_is_error(monkeypatch):
    monkeypatch.setattr(topology, "_kubectl_json", lambda args, timeout=15: None)
    monkeypatch.setattr(topology, "_helm_json", lambda args, timeout=15: None)
    d = topology._collect_topology()
    assert d["state"] == "error" and d["nodes"] == [] and d["totals"]["pods"] == 0


def test_all_ready_is_ok(monkeypatch):
    _install(monkeypatch, pods=[_pod("a"), _pod("b")])
    d = topology._collect_topology()
    assert d["state"] == "ok"
    assert d["totals"] == {"nodes": 1, "nodes_ready": 1, "pods": 2, "pods_ready": 2, "pods_done": 0, "pods_problem": 0}


def test_succeeded_pod_is_done_not_problem(monkeypatch):
    _install(monkeypatch, pods=[_pod("job", ready=False, phase="Succeeded")])
    d = topology._collect_topology()
    assert d["state"] == "ok"
    assert d["totals"]["pods_done"] == 1 and d["totals"]["pods_problem"] == 0


def test_crashing_pod_is_problem_and_warn(monkeypatch):
    _install(monkeypatch, pods=[_pod("bad", ready=False, phase="Running", restarts=7)])
    d = topology._collect_topology()
    assert d["state"] == "warn" and d["totals"]["pods_problem"] == 1


def test_notready_node_is_warn(monkeypatch):
    _install(monkeypatch, nodes=[_node(ready=False)], pods=[_pod("a")])
    assert topology._collect_topology()["state"] == "warn"


def test_no_nodes_is_down(monkeypatch):
    _install(monkeypatch, nodes=[])
    assert topology._collect_topology()["state"] == "down"


def test_gpu_detected_from_runtime_class(monkeypatch):
    _install(monkeypatch, pods=[_pod("vllm", gpu=True), _pod("web")])
    d = topology._collect_topology()
    assert d["gpu"]["in_use"] == 1
    ms = d["namespaces"]["meeting-scribe"]
    assert any(p["gpu"] for p in ms) and not all(p["gpu"] for p in ms)


def test_gpu_succeeded_pod_not_counted_in_use(monkeypatch):
    _install(monkeypatch, pods=[_pod("train", gpu=True, ready=False, phase="Succeeded")])
    assert topology._collect_topology()["gpu"]["in_use"] == 0


def test_owner_strips_replicaset_hash(monkeypatch):
    _install(monkeypatch, pods=[_pod("tts", owner_name="meeting-scribe-tts-7d9c8f")])
    d = topology._collect_topology()
    assert d["namespaces"]["meeting-scribe"][0]["owner"] == "meeting-scribe-tts"


def test_namespace_grouping(monkeypatch):
    _install(monkeypatch, pods=[_pod("a", ns="autosre"), _pod("b", ns="meeting-scribe")])
    d = topology._collect_topology()
    assert set(d["namespaces"]) == {"autosre", "meeting-scribe"}


def test_gpu_summary_phrasing_passthrough(monkeypatch):
    _install(monkeypatch, nodes=[_node(gpu=0)], pods=[_pod("vllm", gpu=True)])
    d = topology._collect_topology()
    assert "passthrough" in d["summary"]


def test_gpu_summary_phrasing_with_capacity(monkeypatch):
    _install(monkeypatch, nodes=[_node(gpu=2)], pods=[_pod("vllm", gpu=True)])
    d = topology._collect_topology()
    assert "1/2 allocated" in d["summary"]
