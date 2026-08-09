"""Tests for the nested cluster-config.json schema resolver.

Covers the lab-current/dap-staging split introduced for the DAP
parallel-cluster build: default selection, named selection, and the
hard errors for a malformed or single-cluster file.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sddc.config import (
    ConfigError,
    get_default_cluster,
    list_clusters,
    load_cluster_config,
)

# The real shipped config - the source of truth the lab uses.
REAL_CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def _write(tmp_path: Path, doc: dict) -> str:
    (tmp_path / "cluster-config.json").write_text(json.dumps(doc))
    return str(tmp_path)


def test_real_config_has_both_clusters() -> None:
    assert set(list_clusters(str(REAL_CONFIG_DIR))) == {"lab-current", "dap-staging"}
    assert get_default_cluster(str(REAL_CONFIG_DIR)) == "lab-current"


def test_default_selection_returns_lab_current() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR))
    assert cfg["kubernetes"]["vip"] == "10.10.1.30"
    assert cfg["talos"]["version"] == "v1.13.0"


def test_named_selection_returns_dap_staging() -> None:
    cfg = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")
    assert cfg["kubernetes"]["vip"] == "10.10.1.130"
    assert cfg["talos"]["version"] == "v1.12.3"
    assert cfg["talos"]["kubernetes_version"] == "v1.34.3"
    # Disjoint MetalLB pool - must NOT overlap lab-current's 50-79.
    assert cfg["metallb"]["pool_start"] == "10.10.1.80"
    assert cfg["metallb"]["pool_end"] == "10.10.1.99"
    # Distinct talos image path so it can't clobber lab-current's.
    assert cfg["images"]["talos_image"] != load_cluster_config(str(REAL_CONFIG_DIR))["images"]["talos_image"]


def test_dap_staging_worker_capacity_exceeds_dap_floor() -> None:
    """5 workers × 256 GiB ≫ DAP's 850 GiB ephemeral floor."""
    workers = load_cluster_config(str(REAL_CONFIG_DIR), cluster="dap-staging")["vms"]["workers"]
    assert len(workers) == 5
    total_gib = sum(int(w["disk"].rstrip("GB")) for w in workers)
    assert total_gib >= 850


def test_unknown_cluster_raises(tmp_path: Path) -> None:
    cd = _write(tmp_path, {"default_cluster": "a", "clusters": {"a": {"x": 1}}})
    with pytest.raises(ConfigError, match="unknown cluster"):
        load_cluster_config(cd, cluster="does-not-exist")


def test_missing_clusters_key_raises(tmp_path: Path) -> None:
    cd = _write(tmp_path, {"cluster": {"name": "flat-legacy"}})
    with pytest.raises(ConfigError, match="nested"):
        load_cluster_config(cd)


def test_missing_default_cluster_raises(tmp_path: Path) -> None:
    cd = _write(tmp_path, {"clusters": {"a": {"x": 1}}})
    with pytest.raises(ConfigError, match="default_cluster"):
        load_cluster_config(cd)


def test_explicit_cluster_overrides_default(tmp_path: Path) -> None:
    cd = _write(
        tmp_path,
        {"default_cluster": "a", "clusters": {"a": {"v": "A"}, "b": {"v": "B"}}},
    )
    assert load_cluster_config(cd)["v"] == "A"
    assert load_cluster_config(cd, cluster="b")["v"] == "B"
