"""Per-cluster tooling-config isolation.

Safety-critical: generating a parallel cluster's Talos configs must
NEVER resolve to the live (default) cluster's talosconfig / secrets /
kubeconfig paths. None (the default cluster) must keep the exact legacy
single-cluster paths so the live cluster's tooling is untouched.
"""

from __future__ import annotations

from pathlib import Path

from sddc.tools.talosctl import (
    BUILD_DIR,
    SECRETS_FILE,
    cluster_build_dir,
    cluster_kubeconfig,
    cluster_secrets_file,
)


def test_default_cluster_uses_legacy_paths() -> None:
    assert cluster_build_dir(None) == BUILD_DIR
    assert cluster_secrets_file(None) == SECRETS_FILE
    assert cluster_kubeconfig(None) == Path.home() / ".kube" / "config"


def test_named_cluster_is_fully_isolated() -> None:
    b = cluster_build_dir("dap-staging")
    s = cluster_secrets_file("dap-staging")
    k = cluster_kubeconfig("dap-staging")

    assert b == BUILD_DIR / "dap-staging"
    assert s == BUILD_DIR.parent / "dap-staging-talos-secrets.yaml"
    assert k == Path.home() / ".kube" / "dap-staging.kubeconfig"

    # The crucial invariant: no overlap with the live cluster's paths.
    assert b != BUILD_DIR
    assert s != SECRETS_FILE
    assert k != cluster_kubeconfig(None)


def test_distinct_clusters_never_collide() -> None:
    for attr in (cluster_build_dir, cluster_secrets_file, cluster_kubeconfig):
        assert attr("dap-staging") != attr("other-cluster")
