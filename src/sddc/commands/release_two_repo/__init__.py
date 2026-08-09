"""Two-repo release workflow package.

The implementation is split across :mod:`._helpers` (pure +
orchestration helpers) and :mod:`._commands` (Click entrypoints) to
keep every file under the repo's hard 1000-line limit. This package
module is the single re-export + monkeypatch surface: the test-suite
patches seam callables here (e.g. ``r2r._gh``, ``r2r._git``,
``r2r._snapshot_public``) and the submodules resolve those seams
through this module at call time (see :func:`._helpers._seam`), so
behaviour is identical to the original single-file module.
"""

from __future__ import annotations

from ._commands import (
    branch_align,
    finalize,
    init_private,
    publish_all,
    snapshot_public,
    status,
    wipe_and_publish,
)
from ._helpers import (
    _DEFAULT_LABELS,
    _PROD_TARGETS,
    GhResult,
    _atomic_push_branch_and_tag,
    _build_orphan_release,
    _clone_to_worktree,
    _create_or_update_release,
    _ensure_source_clean,
    _env_passthrough,
    _gh,
    _gh_api_json,
    _gh_json,
    _git,
    _health_probe,
    _non_replayable_offenders,
    _parse_owner_repo,
    _poll_until_absent,
    _publish_to,
    _recreate_public,
    _remote_url,
    _resolve_source_ref,
    _restore_replayable_config,
    _run_precommit_scan,
    _seam,
    _snapshot_public,
    _verify_push_auth,
)

__all__ = [
    # Click commands (registered onto the `release` group in cli.py)
    "branch_align",
    "finalize",
    "init_private",
    "publish_all",
    "snapshot_public",
    "status",
    "wipe_and_publish",
    # Constants / dataclass
    "GhResult",
    "_PROD_TARGETS",
    "_DEFAULT_LABELS",
    # Seams re-exported from sddc.commands.release (patch surface)
    "_build_orphan_release",
    "_clone_to_worktree",
    "_ensure_source_clean",
    "_git",
    "_resolve_source_ref",
    "_run_precommit_scan",
    # Helper / seam callables
    "_atomic_push_branch_and_tag",
    "_create_or_update_release",
    "_env_passthrough",
    "_gh",
    "_gh_api_json",
    "_gh_json",
    "_health_probe",
    "_non_replayable_offenders",
    "_parse_owner_repo",
    "_poll_until_absent",
    "_publish_to",
    "_recreate_public",
    "_remote_url",
    "_restore_replayable_config",
    "_seam",
    "_snapshot_public",
    "_verify_push_auth",
]
