"""Schema-pinning tests for the ``--json`` status commands the admin console
control cards consume (`sddc k3s status --json`, `sddc imagegen status --json`).

These pin the response shape: a stable ``state`` pill token plus a ``text``
summary, derived from canned kubectl/latch fixtures. The console maps ``state``
straight onto a CSS pill, so the contract must not drift.
"""

from __future__ import annotations

import json

from click.testing import CliRunner

import sddc.cli  # noqa: F401
from sddc.cli import cli
from sddc.commands.imagegen import _core as ig_core
from sddc.commands.imagegen import status as ig_status
from sddc.commands.k3s import status as k3s_status

_PILL_STATES = {
    "ok",
    "warn",
    "loading",
    "full",
    "on",
    "up",
    "portal",
    "limited",
    "none",
    "off",
    "down",
    "error",
    "idle",
    "booting",
    "active",
    "mismatch",
    "unknown",
    "running",
    "dedicated",  # imagegen tokens the console maps onward
}


def _node(name: str, ready: bool) -> dict:
    return {
        "metadata": {"name": name},
        "status": {
            "nodeInfo": {"kubeletVersion": "v1.35.5+k3s1"},
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


def _pod(name: str, ready: bool) -> dict:
    return {
        "metadata": {"name": name},
        "status": {
            "phase": "Running" if ready else "Pending",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


def _fake_kubectl(monkeypatch, nodes, pods, services) -> None:
    docs = {
        "nodes": {"items": nodes},
        "pods": {"items": pods},
        "services": {"items": services},
    }

    def fake_json(args: list[str]):
        kind = args[1]  # ["get", "<kind>", ...]
        return docs.get(kind)

    monkeypatch.setattr(k3s_status, "_kubectl_json", fake_json)
    monkeypatch.setattr(k3s_status, "_helm_release", lambda: {"release": "x", "status": "deployed"})


class TestK3sStatusJson:
    def test_ok_when_all_ready(self, monkeypatch) -> None:
        _fake_kubectl(
            monkeypatch,
            nodes=[_node("gb10", True)],
            pods=[_pod("a", True), _pod("b", True)],
            services=[{"metadata": {"name": "svc"}, "spec": {"type": "ClusterIP", "clusterIP": "10.0.0.1"}}],
        )
        res = CliRunner().invoke(cli, ["k3s", "status", "--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)
        assert data["state"] == "ok"
        assert data["state"] in _PILL_STATES
        assert data["pods"] == {"running": 2, "total": 2}
        assert len(data["nodes"]) == 1 and data["nodes"][0]["ready"] is True
        assert data["services"][0]["name"] == "svc"
        assert data["helm"]["status"] == "deployed"
        assert isinstance(data["text"], str) and data["text"]

    def test_warn_when_pod_not_ready(self, monkeypatch) -> None:
        _fake_kubectl(monkeypatch, nodes=[_node("gb10", True)], pods=[_pod("a", True), _pod("b", False)], services=[])
        data = json.loads(CliRunner().invoke(cli, ["k3s", "status", "--json"]).output)
        assert data["state"] == "warn"
        assert data["pods"] == {"running": 1, "total": 2}

    def test_error_when_kubectl_unreachable(self, monkeypatch) -> None:
        monkeypatch.setattr(k3s_status, "_kubectl_json", lambda args: None)
        data = json.loads(CliRunner().invoke(cli, ["k3s", "status", "--json"]).output)
        assert data["state"] == "error"
        assert data["nodes"] == [] and data["pods"] == {"running": 0, "total": 0}

    def test_down_when_no_nodes(self, monkeypatch) -> None:
        _fake_kubectl(monkeypatch, nodes=[], pods=[], services=[])
        data = json.loads(CliRunner().invoke(cli, ["k3s", "status", "--json"]).output)
        assert data["state"] == "down"

    def test_schema_keys_stable(self, monkeypatch) -> None:
        _fake_kubectl(monkeypatch, nodes=[_node("gb10", True)], pods=[], services=[])
        data = json.loads(CliRunner().invoke(cli, ["k3s", "status", "--json"]).output)
        assert set(data) == {"state", "text", "nodes", "pods", "services", "helm"}


class TestImagegenStatusJson:
    def _patch(self, monkeypatch, **truth_kw) -> None:
        t = ig_core.Truth(
            mode=truth_kw.get("mode", "imagegen"),
            phase=truth_kw.get("phase", "done"),
            replicas=truth_kw.get("replicas", 1),
            ready=truth_kw.get("ready", True),
        )
        monkeypatch.setattr(ig_status.c, "read_truth", lambda: t)
        monkeypatch.setattr(ig_status, "_models_status", lambda: [{"name": "m", "present": True, "repo": "r"}])

    def test_running_schema(self, monkeypatch) -> None:
        self._patch(monkeypatch)
        res = CliRunner().invoke(cli, ["imagegen", "status", "--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)
        assert data["state"] == "running"
        assert data["state"] in _PILL_STATES
        assert set(data) == {"state", "summary", "text", "mode", "phase", "replicas", "ready", "healthy", "models"}
        assert data["healthy"] is True
        assert data["models"][0]["present"] is True

    def test_off_when_shared_no_replicas(self, monkeypatch) -> None:
        self._patch(monkeypatch, mode="shared", phase="done", replicas=0, ready=False)
        data = json.loads(CliRunner().invoke(cli, ["imagegen", "status", "--json"]).output)
        assert data["state"] == "off"

    def test_dedicated(self, monkeypatch) -> None:
        self._patch(monkeypatch, mode="dedicated", phase="done", replicas=0, ready=False)
        data = json.loads(CliRunner().invoke(cli, ["imagegen", "status", "--json"]).output)
        assert data["state"] == "dedicated"
