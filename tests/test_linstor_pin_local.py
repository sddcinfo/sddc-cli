"""Hermetic tests for the diskful-local pin (LINSTOR perf redesign).

Why this exists: the DAP image-loader runs *diskless* on its host with
DRBD synchronously replicating every write to 2 remote nodes over a
1 GbE-class fabric (~48 MB/s measured), which cannot finish the EO
loader's hard-coded 2400 s deadline. `pin_diskful_local` converges the
runner volume to ONE diskful replica on its own node (all I/O = local
NVMe). These pin the resolution + convergence + idempotency contract.

No network, no controller: `_linstor_ctl` is patched.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands import linstor as linstor_mod
from sddc.commands.linstor import (
    _rd_for_incus_volume,
    _resource_node_states,
    pin_diskful_local,
    pin_local,
)

RES = "incus-volume-32b2ee0131d5441ca40c6549d750617b"
OTHER = "incus-volume-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def _rd_list_table() -> str:
    return (
        "+----+\n"
        "| ResourceName | ResourceGroup | Layers | State |\n"
        "|====|\n"
        f"| {OTHER} | linstor-pool | DRBD,STORAGE | ok |\n"
        f"| {RES} | linstor-pool | DRBD,STORAGE | ok |\n"
        "+----+\n"
    )


def _props_table(volume: str, vtype: str) -> str:
    return (
        "+----+\n"
        "| Key | Value |\n"
        "|====|\n"
        f"| Aux/Incus/name | incus-volume-{volume} |\n"
        f"| Aux/Incus/type | {vtype} |\n"
        "| DrbdOptions/Resource/quorum | majority |\n"
        "+----+\n"
    )


def _res_list_table(states: dict[str, str]) -> str:
    rows = "".join(
        f"| {RES} | {node} | DRBD,STORAGE | Unused | Ok | {st} | 2026-05-17 |\n" for node, st in states.items()
    )
    return "+----+\n| ResourceName | Node | Layers | Usage | Conns | State | CreatedOn |\n|====|\n" + rows + "+----+\n"


class FakeCtl:
    """Stateful fake for `_linstor_ctl`. Tracks calls + mutates replica map."""

    def __init__(self, states: dict[str, str], rd_props=("dap-runner", "virtual-machines")):
        self.states = dict(states)
        self.rd_props = rd_props
        self.calls: list[list[str]] = []

    def __call__(self, args, timeout=30):
        self.calls.append(list(args))
        a = [x for x in args if x != "--no-color"]
        if a[:2] == ["resource-definition", "list"]:
            return True, _rd_list_table(), ""
        if a[:2] == ["resource-definition", "list-properties"]:
            rd = a[2]
            if rd == RES:
                return True, _props_table(*self.rd_props), ""
            return True, _props_table("something-else", "custom"), ""
        if a[:2] == ["resource", "list"]:
            return True, _res_list_table(self.states), ""
        if a[:2] == ["resource", "toggle-disk"]:
            node = a[2]
            self.states[node] = "UpToDate"
            return True, "", ""
        if a[:2] == ["resource", "create"]:
            node = a[2]
            self.states[node] = "UpToDate"
            return True, "", ""
        if a[:2] == ["resource", "delete"]:
            node = a[2]
            self.states.pop(node, None)
            return True, "", ""
        return True, "", ""

    def count(self, *prefix) -> int:
        return sum(1 for c in self.calls if [x for x in c if x != "--no-color"][: len(prefix)] == list(prefix))


# --------------------------------------------------------------------------
# resolution
# --------------------------------------------------------------------------


def test_rd_resolved_by_aux_incus_properties() -> None:
    ctl = FakeCtl({"node1": "Diskless", "node2": "UpToDate"})
    with patch.object(linstor_mod, "_linstor_ctl", ctl):
        res, err = _rd_for_incus_volume("dap-runner", "virtual-machines")
    assert err is None
    assert res == RES


def test_rd_resolution_fails_cleanly_when_no_match() -> None:
    ctl = FakeCtl({"node1": "Diskless"}, rd_props=("not-the-runner", "custom"))
    with patch.object(linstor_mod, "_linstor_ctl", ctl):
        res, err = _rd_for_incus_volume("dap-runner", "virtual-machines")
    assert res is None
    assert "Aux/Incus/name=incus-volume-dap-runner" in err


def test_resource_node_states_parses_table() -> None:
    ctl = FakeCtl({"node1": "Diskless", "node3": "UpToDate"})
    with patch.object(linstor_mod, "_linstor_ctl", ctl):
        st = _resource_node_states(RES)
    assert st == {"node1": "Diskless", "node3": "UpToDate"}


# --------------------------------------------------------------------------
# convergence
# --------------------------------------------------------------------------


def test_pin_converts_diskless_consumer_and_drops_remote() -> None:
    """node1 (consumer) diskless + node2/node3 remote diskful ->
    toggle node1 diskful, then delete node2 & node3 -> only node1."""
    ctl = FakeCtl({"node1": "Diskless", "node2": "UpToDate", "node3": "UpToDate"})
    with patch.object(linstor_mod, "_linstor_ctl", ctl), patch.object(linstor_mod.time, "sleep"):
        ok, detail = pin_diskful_local("dap-runner", "node1", storage_pool="nvme-pool")
    assert ok, detail
    assert ctl.states == {"node1": "UpToDate"}
    assert ctl.count("resource", "toggle-disk", "node1") == 1
    assert ctl.count("resource", "delete", "node2") == 1
    assert ctl.count("resource", "delete", "node3") == 1
    # never toggles/deletes the target itself
    assert ctl.count("resource", "delete", "node1") == 0


def test_pin_is_idempotent_when_already_local_only() -> None:
    """Already converged (node1 sole UpToDate): no toggle, no create,
    no delete - just confirms."""
    ctl = FakeCtl({"node1": "UpToDate"})
    with patch.object(linstor_mod, "_linstor_ctl", ctl), patch.object(linstor_mod.time, "sleep"):
        ok, detail = pin_diskful_local("dap-runner", "node1")
    assert ok, detail
    assert ctl.count("resource", "toggle-disk") == 0
    assert ctl.count("resource", "create") == 0
    assert ctl.count("resource", "delete") == 0


def test_pin_creates_replica_when_target_has_no_assignment() -> None:
    """node1 absent entirely (only remote replicas) -> `resource create`
    a diskful replica on node1, then drop the remotes."""
    ctl = FakeCtl({"node2": "UpToDate", "node4": "UpToDate"})
    with patch.object(linstor_mod, "_linstor_ctl", ctl), patch.object(linstor_mod.time, "sleep"):
        ok, detail = pin_diskful_local("dap-runner", "node1")
    assert ok, detail
    assert ctl.count("resource", "create", "node1") == 1
    assert ctl.count("resource", "toggle-disk") == 0
    assert ctl.states == {"node1": "UpToDate"}


def test_pin_fails_if_local_never_syncs() -> None:
    """toggle-disk succeeds but the local replica never reaches UpToDate
    -> abort BEFORE deleting any remote replica (no data-loss window)."""

    class NeverSync(FakeCtl):
        def __call__(self, args, timeout=30):
            a = [x for x in args if x != "--no-color"]
            if a[:2] == ["resource", "toggle-disk"]:
                self.calls.append(list(args))
                return True, "", ""  # but DON'T flip state to UpToDate
            return super().__call__(args, timeout)

    ctl = NeverSync({"node1": "Diskless", "node2": "UpToDate"})
    with patch.object(linstor_mod, "_linstor_ctl", ctl), patch.object(linstor_mod.time, "sleep"):
        ok, detail = pin_diskful_local("dap-runner", "node1", sync_timeout=1)
    assert not ok
    assert "UpToDate" in detail
    assert ctl.count("resource", "delete") == 0  # no remote dropped


# --------------------------------------------------------------------------
# CLI surface
# --------------------------------------------------------------------------


def test_pin_local_cli_ok() -> None:
    ctl = FakeCtl({"node1": "Diskless", "node2": "UpToDate"})
    with patch.object(linstor_mod, "_linstor_ctl", ctl), patch.object(linstor_mod.time, "sleep"):
        r = CliRunner().invoke(pin_local, ["--volume", "dap-runner", "--node", "node1"])
    assert r.exit_code == 0, r.output
    assert "pin-local OK" in r.output


def test_pin_local_cli_errors_on_unresolvable_volume() -> None:
    ctl = FakeCtl({"node1": "Diskless"}, rd_props=("ghost", "custom"))
    with patch.object(linstor_mod, "_linstor_ctl", ctl), patch.object(linstor_mod.time, "sleep"):
        r = CliRunner().invoke(pin_local, ["--volume", "dap-runner"])
    assert r.exit_code != 0


# --------------------------------------------------------------------------
# config safety guard: dap-staging=1, lab-current MUST stay 2
# --------------------------------------------------------------------------


def test_cluster_config_redundancy_invariants() -> None:
    cfg = json.loads((Path(__file__).resolve().parents[1] / "config" / "cluster-config.json").read_text())

    def _linstor_blocks(node, found):
        if isinstance(node, dict):
            if "linstor" in node and isinstance(node["linstor"], dict):
                kube = node.get("kubernetes", {}).get("cluster_name", "")
                found.append((kube, node["linstor"].get("replica_count")))
            for v in node.values():
                _linstor_blocks(v, found)
        elif isinstance(node, list):
            for v in node:
                _linstor_blocks(v, found)

    found: list = []
    _linstor_blocks(cfg, found)
    by_kube = {k: rc for k, rc in found}
    # dap-staging (the disposable test cluster) = single replica for perf.
    assert by_kube.get("sddc-dap-k8s") == 1, found
    # lab-current (live) MUST remain replicated - never collapse it.
    assert by_kube.get("sddc-k8s") == 2, found
