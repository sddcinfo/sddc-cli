"""Wiki build step of the r2r publish path (split from ``_helpers``).

Kept in its own module so ``_helpers`` stays under the 1000-line ceiling;
``_helpers`` re-imports :func:`_build_wiki`, preserving the seam surface
(tests patch ``_helpers._build_wiki`` / the package attribute as before).
"""

from __future__ import annotations

from pathlib import Path

import click

# Per-repo GitHub Pages base-path overrides (default is /<name>). meetingscribe's
# editorial pages are folded INTO the wiki (wiki-merge.toml), so the wiki is the
# site root and needs no /wiki override.
_WIKI_BASE_OVERRIDES: dict[str, str] = {}


def _build_wiki(clone_dir: Path, canonical_name: str) -> None:
    """Generate the LLM wiki into the cleaned clone, fail-closed.

    Runs immediately BEFORE the orphan commit so the generated ``docs/wiki/`` +
    ``wiki-site/`` + Pages workflow are captured in the published tree AND scanned
    by the precommit/preflight/security gates that follow. Ensures the tier1/tier2
    audit scans are fresh first (re-scans when the Qwen backend is up, refuses when
    it is down and anything is stale), and refuses to proceed if any page fails
    validation (unverifiable citation or a block secret). Imported lazily so the
    publish path has no hard import-time dependency on the wiki engine."""
    from sddc.commands.repo_wiki.build import WikiError, build_for_publish

    base = _WIKI_BASE_OVERRIDES.get(canonical_name)
    try:
        build_for_publish(clone_dir, canonical_name, base_override=base)
    except WikiError as e:
        raise click.ClickException(f"wiki build blocked publish: {e}") from e
