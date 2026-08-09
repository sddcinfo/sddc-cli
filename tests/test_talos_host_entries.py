"""Hermetic tests for the Talos DAP host-entries fix.

The runner gets a /etc/hosts pin for registry.sddc.info, but the Talos
NODES did not - so containerd ImagePullBackOff'd every NEO/portal image.
These pin: (1) dap_host_records is correct + naturally cluster-scoped
(lab-current MUST stay empty), (2) extraHostEntries grouping, (3) the
idempotent `pin-host-entries` command (refuses lab-current, patches each
node with --mode=no-reboot, surfaces failures).
"""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.talos import lifecycle as lc
from sddc.commands.talos.lifecycle import (
    _dap_node_patch_ops,
    _dap_registries_config,
    _talos_extra_host_entries,
    pin_host_entries,
)
from sddc.config import dap_host_records, dap_registry_ca_b64, load_cluster_config
from tests.test_cluster_config_schema import REAL_CONFIG_DIR


class _Obj:
    def __init__(self, cluster):
        self.config_dir = str(REAL_CONFIG_DIR)
        self.cluster = cluster
        self.json_mode = False
        self.verbose = False


def _invoke(cluster):
    return CliRunner().invoke(pin_host_entries, [], obj=_Obj(cluster))


# --------------------------------------------------------------------------
# dap_host_records - single source of truth, cluster-scoped
# --------------------------------------------------------------------------


def test_dap_host_records_populated_for_dap_staging() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")
    rec = dap_host_records(cfg)
    assert rec.get("registry.sddc.info") == "10.10.1.85"
    # dap-orchestrator → ingress-nginx LB IP. NEO chart ships only an
    # nginx-class Ingress (no Istio Gateway), so pointing it at the
    # Istio LB gives a connection-refused (the bug we hit on the
    # 2026-05-18 install, see chart-bug #3).
    nginx = cfg["metallb"]["nginx_ingress_ip"]
    assert rec["dap-orchestrator.sddc.info"] == nginx
    # mtls-* still terminate at Istio for SPIRE-fronted mTLS.
    ii = cfg["metallb"]["istio_ingress_ip"]
    assert rec["mtls-dap-orchestrator.sddc.info"] == ii
    assert rec["mtls-recovery-dap-orchestrator.sddc.info"] == ii
    assert rec["dap-portal.sddc.info"] == cfg["metallb"]["portal_ip"]


def test_dap_host_records_empty_for_lab_current() -> None:
    """Regression guard: the LIVE cluster has no DAP metallb IPs, so it
    must never receive host pins / extraHostEntries."""
    cfg = load_cluster_config(str(REAL_CONFIG_DIR))  # default = lab-current
    assert dap_host_records(cfg) == {}
    assert _talos_extra_host_entries(cfg) == []


def test_extra_host_entries_grouped_by_ip() -> None:
    cfg = {
        "cluster": {"domain": "sddc.info"},
        "metallb": {
            "registry_ip": "10.10.1.85",
            "nginx_ingress_ip": "10.10.1.80",
            "istio_ingress_ip": "10.10.1.81",
            "portal_ip": "10.10.1.82",
        },
    }
    ehe = _talos_extra_host_entries(cfg)
    by_ip = {e["ip"]: e["aliases"] for e in ehe}
    assert by_ip["10.10.1.85"] == ["registry.sddc.info"]
    assert by_ip["10.10.1.82"] == ["dap-portal.sddc.info"]
    # dap-orchestrator → nginx ingress (chart ships nginx-class Ingress only)
    assert by_ip["10.10.1.80"] == ["dap-orchestrator.sddc.info"]
    # mtls aliases stay on the Istio LB
    assert sorted(by_ip["10.10.1.81"]) == [
        "mtls-dap-orchestrator.sddc.info",
        "mtls-recovery-dap-orchestrator.sddc.info",
    ]


# --------------------------------------------------------------------------
# pin-host-entries command
# --------------------------------------------------------------------------


def test_pin_host_entries_refuses_lab_current() -> None:
    with patch.object(lc, "talosctl_cmd") as m:
        r = _invoke("lab-current")
    assert r.exit_code != 0
    assert "Refusing" in (r.output + str(r.exception or ""))
    m.assert_not_called()


def test_pin_host_entries_patches_each_node_no_reboot() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")
    n_nodes = len(cfg["vms"]["control_plane"]) + len(cfg["vms"]["workers"])
    calls = []

    def fake(args, timeout=60, talosconfig=None):
        calls.append(args)
        return True, "", ""

    with patch.object(lc, "talosctl_cmd", side_effect=fake):
        r = _invoke("dap-staging")

    assert r.exit_code == 0, r.output + str(r.exception or "")
    assert len(calls) == n_nodes
    for args in calls:
        assert args[0:2] == ["patch", "machineconfig"]
        assert "--nodes" in args
        # extraHostEntries is runtime-applied - must never reboot the cluster
        assert args[args.index("--mode") + 1] == "no-reboot"
        patch_json = args[args.index("--patch") + 1]
        assert "/machine/network/extraHostEntries" in patch_json
        assert "registry.sddc.info" in patch_json
    assert "All nodes patched" in r.output


def test_dap_registry_ca_b64_none_without_cluster_or_file() -> None:
    # No cluster -> None; a cluster whose CA file doesn't exist -> None.
    assert dap_registry_ca_b64(None) is None
    assert dap_registry_ca_b64("definitely-not-a-real-cluster-xyz") is None


def test_registries_config_none_without_ca() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")
    with patch.object(lc, "dap_registry_ca_b64", return_value=None):
        assert _dap_registries_config(cfg, "dap-staging") is None
        # only the DNS op survives
        ops = _dap_node_patch_ops(cfg, "dap-staging")
    assert [o["path"] for o in ops] == ["/machine/network/extraHostEntries"]


def test_registries_config_and_ops_with_ca() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")
    with patch.object(lc, "dap_registry_ca_b64", return_value="RkFLRUNB"):
        reg = _dap_registries_config(cfg, "dap-staging")
        ops = _dap_node_patch_ops(cfg, "dap-staging")
    assert reg == {"config": {"registry.sddc.info": {"tls": {"ca": "RkFLRUNB"}}}}
    paths = [o["path"] for o in ops]
    assert "/machine/network/extraHostEntries" in paths
    assert "/machine/registries" in paths


def test_pin_host_entries_includes_registry_ca_when_available() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")
    n_nodes = len(cfg["vms"]["control_plane"]) + len(cfg["vms"]["workers"])
    calls = []

    def fake(args, timeout=60, talosconfig=None):
        calls.append(args)
        return True, "", ""

    with (
        patch.object(lc, "dap_registry_ca_b64", return_value="RkFLRUNB"),
        patch.object(lc, "talosctl_cmd", side_effect=fake),
    ):
        r = _invoke("dap-staging")

    assert r.exit_code == 0, r.output + str(r.exception or "")
    assert len(calls) == n_nodes
    for args in calls:
        assert args[args.index("--mode") + 1] == "no-reboot"
        pj = args[args.index("--patch") + 1]
        assert "/machine/network/extraHostEntries" in pj
        assert "/machine/registries" in pj
        assert "registry.sddc.info" in pj
        assert "RkFLRUNB" in pj  # the CA rides in the same atomic patch


def test_pin_host_entries_surfaces_per_node_failure() -> None:
    seen = {"n": 0}

    def flaky(args, timeout=60, talosconfig=None):
        seen["n"] += 1
        if seen["n"] == 2:  # second node fails
            return False, "", "rpc error: node unreachable"
        return True, "", ""

    with patch.object(lc, "talosctl_cmd", side_effect=flaky):
        r = _invoke("dap-staging")

    assert r.exit_code != 0
    assert "pin-host-entries failed" in (r.output + str(r.exception or ""))
    assert "[FAIL]" in r.output
