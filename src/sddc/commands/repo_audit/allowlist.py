"""Per-repo audit waiver allowlist (``.repo-audit-allowlist.yaml``).

The regular text-rule audit (:mod:`rules`) has no built-in waiver path, yet a few
matches are legitimate and unavoidable: external SDK pins (e.g. Cloudify plugins
that must stay on Python 3.11), the audit's own rule definitions (which literally
contain the patterns they match), and deliberate test fixtures. This module loads
a committed allowlist so those findings are excluded from the gate count while
staying documented - every entry carries a ``reason``.

File format (``.repo-audit-allowlist.yaml`` at the repo root)::

    allow:
      - rule: software-version.old-python-requires   # full id, or a glob (software-version.old-python-*)
        path: plugins/esxi/setup.py                  # glob, relative to repo root
        reason: "Cloudify SDK requires Python 3.11."

Matching: ``rule`` is matched against the finding's full namespaced ``rule_id``
with :func:`fnmatch.fnmatchcase` (so an exact id matches exactly, and ``*`` globs);
``path`` is matched the same way against the finding's repo-relative path (POSIX
separators). Both must match for a finding to be waived.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

ALLOWLIST_FILENAME = ".repo-audit-allowlist.yaml"


@dataclass(frozen=True)
class WaiverEntry:
    rule: str
    path: str
    reason: str


class Allowlist:
    """An ordered set of waiver entries loaded from one repo's allowlist file."""

    def __init__(self, entries: list[WaiverEntry]) -> None:
        self.entries = entries

    def __bool__(self) -> bool:
        return bool(self.entries)

    def waiver_for(self, rule_id: str, path: str) -> WaiverEntry | None:
        """Return the first waiver matching ``(rule_id, path)``, else ``None``.

        ``rule`` is matched against the finding's full namespaced id with
        :func:`fnmatch.fnmatchcase` (exact id, or a ``*`` glob). ``path`` is an
        ANCHORED, segment-aware glob via :meth:`PurePosixPath.full_match`: ``*``
        matches a single path segment (does NOT cross ``/``) and ``**`` matches
        any number of segments - so a waiver can't accidentally over-match a
        deeper directory.
        """
        p = PurePosixPath(str(path).replace("\\", "/"))
        for e in self.entries:
            if fnmatch.fnmatchcase(rule_id, e.rule) and p.full_match(e.path):
                return e
        return None


def load_allowlist(root: Path) -> Allowlist:
    """Load ``<root>/.repo-audit-allowlist.yaml``; empty Allowlist if absent or malformed."""
    f = Path(root) / ALLOWLIST_FILENAME
    if not f.exists():
        return Allowlist([])
    try:
        data = yaml.safe_load(f.read_text()) or {}
    except OSError, yaml.YAMLError:
        return Allowlist([])
    raw = data.get("allow") if isinstance(data, dict) else None
    entries: list[WaiverEntry] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        rule = str(item.get("rule", "")).strip()
        path = str(item.get("path", "")).strip()
        reason = str(item.get("reason", "")).strip()
        if rule and path:
            entries.append(WaiverEntry(rule=rule, path=path, reason=reason))
    return Allowlist(entries)
