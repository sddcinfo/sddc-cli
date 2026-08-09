"""Regression tests for the auto-sre → autosre slug migration.

Locks in that every GitHub-slug reference uses the canonical `autosre` name so a
fresh bootstrap clones a repo that exists, and that the release sandbox gate still
fires on the renamed prod target.
"""

from __future__ import annotations

from sddc.commands import gb10, gb10_git
from sddc.commands.release_two_repo._helpers import _PROD_TARGETS


def test_bootstrap_repos_use_autosre_slug():
    repos = dict(gb10.REPOS)  # {github_repo: local_dir}
    # public GitHub repo is the hyphen-free autosre
    assert "autosre" in repos
    assert "auto-sre" not in repos
    # local dev dir stays the accepted `auto-sre` alias
    assert repos["autosre"] == "auto-sre"


def test_prod_target_allowlist_has_autosre_not_hyphen():
    assert "sddcinfo/autosre" in _PROD_TARGETS
    assert "sddcinfo/auto-sre" not in _PROD_TARGETS


def test_prod_targets_cover_every_public_cutover_slug():
    # The sandbox-rehearsal gate only fires for slugs in this set; a wrong or
    # missing slug means a prod repo gets wiped without a rehearsal. All seven
    # public cutover repos must be present, hyphen-free, with no `meeting-scribe`.
    for slug in (
        "sddcinfo/meetingscribe",
        "sddcinfo/autosre",
        "sddcinfo/autoswe",
        "sddcinfo/dapcli",
        "sddcinfo/pptcraft",
        "sddcinfo/provisioning",
        "sddcinfo/website",
    ):
        assert slug in _PROD_TARGETS, slug
    assert "sddcinfo/meeting-scribe" not in _PROD_TARGETS
    assert "sddcinfo/ppt-craft" not in _PROD_TARGETS


def test_public_repo_url_map_is_hyphen_free():
    assert gb10_git.PUBLIC_REPO_URLS["autosre"] == "https://github.com/sddcinfo/autosre.git"
    assert "auto-sre" not in gb10_git.PUBLIC_REPO_URLS
