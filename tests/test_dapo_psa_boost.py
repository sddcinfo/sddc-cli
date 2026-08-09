"""Hermetic tests for the PSA re-assert watcher.

install.py labels dapp/dapo privileged before install-upgrade.sh, but
the dap-portal Helm chart manages the Namespace object so `helm
upgrade --install` re-applies it and strips the label → PSA reverts to
baseline → DAP's NET_ADMIN/NET_RAW pods + IAM webhook FailedCreate. A
one-time pre-label can't survive that; this watcher re-applies it.
"""

from __future__ import annotations

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import _psa_boost_snippet


def test_reasserts_privileged_on_both_namespaces() -> None:
    s = _psa_boost_snippet()
    assert "for ns in dapp dapo" in s
    assert "kubectl label ns $ns pod-security.kubernetes.io/enforce=privileged" in s
    assert "pod-security.kubernetes.io/warn=privileged" in s
    assert "pod-security.kubernetes.io/audit=privileged" in s
    assert "--overwrite" in s


def test_idempotent_only_relabels_when_not_privileged() -> None:
    s = _psa_boost_snippet()
    assert "pod-security\\.kubernetes\\.io/enforce" in s  # reads the live label
    assert '[ "$cur" != "privileged" ]' in s


def test_wall_clock_bounded_not_fixed_iteration() -> None:
    s = _psa_boost_snippet()
    assert "seq 1 " not in s
    assert "end=$(( $(date +%s) + 14400 ))" in s
    assert "while [ $(date +%s) -lt $end ]" in s


def test_background_flag() -> None:
    assert _psa_boost_snippet(background=True).rstrip().endswith("&")
    assert not _psa_boost_snippet(background=False).rstrip().endswith("&")


def test_namespaces_param_propagates() -> None:
    s = _psa_boost_snippet(namespaces=("nsa", "nsb"), interval=7)
    assert "for ns in nsa nsb" in s
    assert "sleep 7" in s
