"""Filesystem resolvers for the wiki deploy (appliance vs dev layouts).

The combined fleet wiki + its k3s serving must find the source repos and a
writable serve directory under both layouts: the GB10 appliance
(``/data/repos`` + ``/data/repo-wiki``) and a dev checkout
(``~/sddcinfo/repos`` + the state monorepo). Mirrors the resolver preference in
``k3s/_repos.py`` so a venv-only ``sddc`` on the appliance still resolves.
"""

from __future__ import annotations

import os
from pathlib import Path


def repos_base() -> Path:
    """Directory holding the source repo checkouts.

    The GB10 is both the dev box and the serve box, so active commits land in the
    state monorepo's working clones, NOT the appliance ``/data/repos`` (those are
    the provisioned public clones). Prefer the dev tree, fall back to the
    appliance layout for a venv-only ``sddc``.

    Priority: ``SDDC_WIKI_REPOS`` override -> state monorepo ``repos/`` (resolved
    via ``SDDC_STATE_DIR``) -> ``~/sddcinfo/repos`` -> appliance ``/data/repos``
    (``MEETING_SCRIBE_REPO_ROOT``)."""
    override = os.environ.get("SDDC_WIKI_REPOS")
    if override:
        return Path(override).expanduser()
    try:
        from sddc.creds import state_root

        cand = state_root() / "repos"
        if cand.is_dir():
            return cand
    except Exception:
        pass
    appliance = Path(os.environ.get("MEETING_SCRIBE_REPO_ROOT", "/data/repos")).expanduser()
    for cand in (Path.home() / "sddcinfo" / "repos", appliance):
        if cand.is_dir():
            return cand
    return appliance


def serve_dir() -> Path:
    """The hostPath nginx serves (parent of ``site-<sha>`` + the ``current`` link).

    ``/data/repo-wiki`` on the appliance; override with ``SDDC_WIKI_SERVE_DIR``
    on a dev box where ``/data`` is not writable."""
    return Path(os.environ.get("SDDC_WIKI_SERVE_DIR", "/data/repo-wiki")).expanduser()


def combined_build_root() -> Path:
    """Workdir where the combined Astro project is assembled before it is built.

    Kept beside the serve dir so the whole deploy state lives under one root."""
    return serve_dir() / "build"
