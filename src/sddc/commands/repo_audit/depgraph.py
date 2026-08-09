"""Structural reachability signals for delete-safety.

A file may look "dead" or "one-off" in isolation while still being load-bearing:
imported elsewhere, registered as a CLI command, named in a packaging/build
manifest, referenced by CI / release glue, or linked from docs. A ``delete``
recommendation is only ever eligible when the file is BOTH classified-dead AND
structurally unreachable - this module supplies the reachability half.

The graph is deliberately *conservative*: when in doubt it emits a signal. An
extra signal only downgrades a delete to manual review (safe); a missed signal
would risk a false delete (unsafe).
"""

from __future__ import annotations

import re
from pathlib import Path

from . import walk

# Files that constitute each reference surface.
_MANIFEST_NAMES = {"pyproject.toml", "setup.cfg", "setup.py", "package.json", "Cargo.toml"}
_CI_DIR_PARTS = {".github", ".githooks"}
_CI_NAME_HINTS = ("makefile", "ci_local", "ci.yml", "ci.yaml", "run_checks")


class RepoGraph:
    """Pre-reads tracked text once, then answers reachability per file."""

    def __init__(self, root: Path):
        self.root = root
        self._texts: dict[str, str] = {}
        self._py_import_lines: list[tuple[str, str]] = []  # (rel, line)
        self._cli_text: dict[str, str] = {}
        self._manifest_text: dict[str, str] = {}
        self._ci_text: dict[str, str] = {}
        self._md_text: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        for rel in walk.auditable_files(self.root):
            text = walk.read_text(self.root, rel)
            if text is None:
                continue
            self._texts[rel] = text
            name = Path(rel).name.lower()
            parts = set(Path(rel).parts)
            if rel.endswith(".py"):
                for ln in text.splitlines():
                    s = ln.strip()
                    if s.startswith(("import ", "from ")):
                        self._py_import_lines.append((rel, s))
                if name == "cli.py":
                    self._cli_text[rel] = text
            if name in {m.lower() for m in _MANIFEST_NAMES}:
                self._manifest_text[rel] = text
            if (parts & _CI_DIR_PARTS) or any(h in name for h in _CI_NAME_HINTS):
                self._ci_text[rel] = text
            if rel.endswith(".md"):
                self._md_text[rel] = text

    @staticmethod
    def _module_tokens(rel: str) -> tuple[str, list[str]]:
        """Return ``(stem, dotted_suffixes)`` an import of this file could use."""
        p = Path(rel)
        stem = p.stem
        # dotted suffix forms, e.g. commands.repo_audit.scan / repo_audit.scan
        dotted = []
        parts = list(p.with_suffix("").parts)
        for i in range(len(parts)):
            dotted.append(".".join(parts[i:]))
        return stem, dotted

    def signals(self, rel: str) -> list[str]:
        sig: set[str] = set()
        stem, dotted = self._module_tokens(rel)
        is_init = Path(rel).name == "__init__.py"
        pkg_token = Path(rel).parent.name if is_init else stem

        # inbound python imports
        if rel.endswith(".py"):
            importers: set[str] = set()
            stem_re = re.compile(rf"\b{re.escape(pkg_token)}\b")
            for src_rel, line in self._py_import_lines:
                if src_rel == rel:
                    continue
                if any(d and d in line for d in dotted) or stem_re.search(line):
                    importers.add(src_rel)
            if importers:
                sig.add(f"imported-by:{len(importers)}")
            # CLI registration
            for cli_rel, text in self._cli_text.items():
                if cli_rel == rel:
                    continue
                if stem_re.search(text) or any(d and d in text for d in dotted):
                    sig.add("cli-registered")
                    break

        # packaging / build manifests
        for text in self._manifest_text.values():
            if rel in text or stem in text:
                sig.add("manifest-ref")
                break

        # CI / release / hook glue
        for ci_rel, text in self._ci_text.items():
            if ci_rel == rel:
                continue
            if rel in text or Path(rel).name in text:
                sig.add("ci-ref")
                break

        # docs links
        for md_rel, text in self._md_text.items():
            if md_rel == rel:
                continue
            if rel in text or Path(rel).name in text:
                sig.add("docs-link")
                break

        # source-level string/path references: subprocess `exec python3 'x.py'`,
        # `bash scripts/x.sh`, `Path(...) / "x.py"`, os.system, etc. Import-based
        # reachability is blind to these, so a live script invoked only by string
        # can look unreachable and get delete-flagged. Deletion is destructive, so
        # bias toward KEEP: if this file's basename appears as a standalone token
        # anywhere else in the tree, treat it as reachable. (Import refs are
        # already covered above; this catches the non-import string refs.)
        name = Path(rel).name
        name_re = re.compile(rf"(?<![\w.\-]){re.escape(name)}(?![\w])")
        for src_rel, text in self._texts.items():
            if src_rel == rel:
                continue
            if name_re.search(text):
                sig.add("source-ref")
                break

        return sorted(sig)


def has_entrypoint(signals: list[str]) -> bool:
    """True if ANY reachability signal is present (delete-disqualifying)."""
    return bool(signals)
