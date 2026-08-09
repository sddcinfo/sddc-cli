"""Hermetic tests for _clear_pending_helm_locks.

install-upgrade.sh's parallel-install guard (0x01601000C) is just
`helm ls --pending` non-empty. A SIGKILL'd prior run (kill-relaunch on
the in-place path) leaves dap-portal in pending-upgrade and `helm
rollback` can't fix it (immutable db-init Jobs), so install.py deletes
the aborted revision's release Secret to revert Helm to the last good
rev. No cluster: kubectl_cmd is patched.
"""

from __future__ import annotations

from unittest.mock import patch

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import _core


def _kube(jsonpaths: dict[str, str]):
    """Fake kubectl_cmd: jsonpaths maps release-name -> get-secret stdout."""
    calls = []

    def fake(args, timeout=20, kubeconfig=None):
        calls.append(args)
        if args[2] == "get" and args[3] == "secret":
            # -l owner=helm,name=<rel>
            sel = args[args.index("-l") + 1]
            rel = sel.split("name=")[1]
            return True, jsonpaths.get(rel, ""), ""
        if args[2] == "delete" and args[3] == "secret":
            return True, "", ""
        return True, "", ""

    return calls, fake


def test_deletes_only_pending_release_secret() -> None:
    js = {
        "dap-portal": ("deployed sh.helm.release.v1.dap-portal.v2\npending-upgrade sh.helm.release.v1.dap-portal.v3\n"),
        "native-edge-orchestrator": "",
    }
    calls, fake = _kube(js)
    with patch("sddc.tools.kubectl.kubectl_cmd", side_effect=fake):
        freed = _core._clear_pending_helm_locks("/tmp/kc")
    assert freed == ["dapp/sh.helm.release.v1.dap-portal.v3"]
    deletes = [c for c in calls if c[2] == "delete"]
    assert len(deletes) == 1
    assert "sh.helm.release.v1.dap-portal.v3" in deletes[0]
    # the deployed v2 secret is NOT touched
    assert not any("dap-portal.v2" in c[-1] for c in deletes)


def test_noop_when_nothing_pending() -> None:
    js = {"dap-portal": "deployed sh.helm.release.v1.dap-portal.v2\n", "native-edge-orchestrator": ""}
    calls, fake = _kube(js)
    with patch("sddc.tools.kubectl.kubectl_cmd", side_effect=fake):
        freed = _core._clear_pending_helm_locks("/tmp/kc")
    assert freed == []
    assert not any(c[2] == "delete" for c in calls)


def test_handles_pending_install_too() -> None:
    js = {
        "dap-portal": "",
        "native-edge-orchestrator": "pending-install sh.helm.release.v1.dap-orchestrator.v1\n",
    }
    calls, fake = _kube(js)
    with patch("sddc.tools.kubectl.kubectl_cmd", side_effect=fake):
        freed = _core._clear_pending_helm_locks("/tmp/kc")
    assert freed == ["dapo/sh.helm.release.v1.dap-orchestrator.v1"]
