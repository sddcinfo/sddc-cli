"""Persistence for the security report (mirrors the language tier's split cache).

Committed ``.repo-audit/<repo>.security.json`` carries enumerated finding fields
only (no advisory ``summary``); the gitignored
``~/.sddc/repo-audit/<repo>.security.full.json`` adds the summary for local
rendering. ``--no-persist`` (release-clone scans) skips writing entirely.
"""

from __future__ import annotations

import json

from .. import store as lang_store
from .model import SecurityReport
from .naming import canonical_repo_name


def committed_path(repo: str):
    return lang_store.committed_dir() / f"{canonical_repo_name(repo)}.security.json"


def full_path(repo: str):
    return lang_store.full_cache_dir() / f"{canonical_repo_name(repo)}.security.full.json"


def save(report: SecurityReport) -> None:
    committed = report.committed()
    lang_store.assert_no_prose(committed)
    lang_store.committed_dir().mkdir(parents=True, exist_ok=True)
    lang_store.full_cache_dir().mkdir(parents=True, exist_ok=True)
    committed_path(report.repo).write_text(json.dumps(committed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    full_path(report.repo).write_text(json.dumps(report.full(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load(repo: str) -> dict | None:
    fp = full_path(repo)
    if not fp.exists():
        fp = committed_path(repo)
    if not fp.exists():
        return None
    return json.loads(fp.read_text(encoding="utf-8"))
