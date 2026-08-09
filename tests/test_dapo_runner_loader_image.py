"""Hermetic tests for _runner_has_loader_image (checkpoint-resume gate).

install.py preserves install-upgrade.sh's checkpoint (fast resume past
the ~1-2h loader/portal phases) only when the runner's docker still has
the EO loader image; otherwise it wipes it for a clean run. Pin that
decision. No runner: _runner_exec is patched.
"""

from __future__ import annotations

from unittest.mock import patch

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import _core


def test_present_means_resume_safe() -> None:
    with patch.object(_core, "_runner_exec", return_value=(True, "present\n", "")):
        assert _core._runner_has_loader_image() is True


def test_absent_means_fresh_run() -> None:
    with patch.object(_core, "_runner_exec", return_value=(True, "absent\n", "")):
        assert _core._runner_has_loader_image() is False


def test_exec_failure_is_treated_as_absent() -> None:
    # Can't confirm the image → safest is a fresh run (don't wrongly
    # resume past a loader whose image may be gone).
    with patch.object(_core, "_runner_exec", return_value=(False, "", "exec failed")):
        assert _core._runner_has_loader_image() is False
