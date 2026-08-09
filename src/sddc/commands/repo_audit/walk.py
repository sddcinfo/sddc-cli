"""Tracked-file enumeration + content hashing for the repo audit.

Enumerates via ``git ls-files`` so the working tree is never mutated and the
``.gitignore`` is respected. Unlike ``precommit``, this audit deliberately does
**not** exempt ``tests/`` or ``docs/`` - those are publication-facing and are
exactly where stale plan / migration / changelog language tends to hide. Only
vetted binary / generated paths are skipped.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from sddc.commands.release import _git

# Binary / generated suffixes that carry no auditable prose or code.
_SKIP_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".xz",
    ".zst",
    ".wav",
    ".mp3",
    ".pcm",
    ".ogg",
    ".flac",
    ".m4a",
    ".pptx",
    ".docx",
    ".xlsx",
    ".odp",
    ".odt",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".o",
    ".onnx",
    ".safetensors",
    ".bin",
    ".pt",
    ".pth",
    ".gguf",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".efi",
    ".lock",
    ".min.js",
    ".min.css",
}

# Generated dependency lockfiles: tracked text, but machine-written, so they are
# neither audited for language nor counted toward the oversized-file plan.
_SKIP_NAMES = {
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Cargo.lock",
    "composer.lock",
    "go.sum",
}

# Hand-authored code languages: the only files the oversized-file break-down plan
# applies to. Data/config/docs (json/yaml/toml/markdown/fixtures) are excluded,
# since a large generated baseline or fixture is not something you "break down".
CODE_LANGS = {"python", "go", "javascript", "typescript", "astro", "shell", "css", "html"}

# Generated/vendored dirs (normally untracked, but guard anyway). ``wiki-site``
# is the LLM-wiki's generated Astro Starlight scaffold (see ``repo_wiki``); it is
# committed but machine-written, so it must never count as auditable source.
_SKIP_DIR_PARTS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    "dist",
    "build",
    ".wrangler",
    ".repo-audit",
    "wiki-site",
    # Vendored third-party code stays upstream-verbatim; its prose is not ours
    # to audit (a prose --fix once rewrote em-dashes inside vendored three.js).
    "vendor",
    # Captured inputs, not authored prose. A fixture is frozen on purpose and
    # usually digest-checked, so rewriting a dash inside one changes what the
    # test measures and breaks the digest (a prose --fix once edited a captured
    # Japanese page under research-vault's oracle fixtures).
    "fixtures",
}

# Path PREFIXES to skip. Unlike ``_SKIP_DIR_PARTS`` (matched against the set of
# individual path components), these are matched with ``str.startswith`` so a
# multi-segment path like ``docs/wiki/`` is honoured - putting ``docs/wiki`` in
# ``_SKIP_DIR_PARTS`` would never match (its parts are ``docs`` and ``wiki``
# separately, and ``docs`` alone must stay auditable). ``docs/wiki/**`` holds the
# generated LLM-wiki markdown: excluding it keeps regenerated wiki pages out of
# the inventory hash (so a rebuild does not perpetually invalidate freshness) and
# out of the grounding corpus (so the wiki never ingests its own prior prose).
_SKIP_PREFIXES = ("docs/wiki/",)

_LANG_BY_SUFFIX = {
    ".py": "python",
    ".pyi": "python",
    ".go": "go",
    ".js": "javascript",
    ".mjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".jsx": "javascript",
    ".astro": "astro",
    ".sh": "shell",
    ".bash": "shell",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".json": "json",
    ".md": "markdown",
    ".txt": "text",
    ".cfg": "config",
    ".ini": "config",
    ".tpl": "template",
    ".j2": "template",
    ".html": "html",
    ".css": "css",
    ".dockerfile": "dockerfile",
}


def resolve_repo(path: Path) -> tuple[Path, str]:
    """Return ``(repo_root, repo_name)`` for ``path`` (defaults to cwd)."""
    start = (path or Path.cwd()).resolve()
    res = _git(start, "rev-parse", "--show-toplevel", check=False)
    if res.returncode != 0 or not res.stdout.strip():
        raise ValueError(f"not a git repository: {start}")
    root = Path(res.stdout.strip())
    return root, root.name


def lang_of(rel: str) -> str:
    name = Path(rel).name.lower()
    if name in ("dockerfile",) or name.endswith(".dockerfile"):
        return "dockerfile"
    return _LANG_BY_SUFFIX.get(Path(rel).suffix.lower(), "other")


def _skip(rel: str) -> bool:
    parts = set(Path(rel).parts)
    if parts & _SKIP_DIR_PARTS:
        return True
    if rel.startswith(_SKIP_PREFIXES):
        return True
    if Path(rel).name in _SKIP_NAMES:
        return True
    suf = Path(rel).suffix.lower()
    if suf in _SKIP_SUFFIXES:
        return True
    if rel.endswith((".min.js", ".min.css")):
        return True
    return False


def tracked_files(root: Path) -> list[str]:
    res = _git(root, "ls-files", check=False)
    tracked = [ln for ln in res.stdout.splitlines() if ln.strip()]
    # Drop tracked-but-gitignored paths. ``git ls-files`` lists them (.gitignore
    # only suppresses UNtracked files), but a gitignored file never ships: the
    # publish orphan rebuilds with ``git add .`` which honors .gitignore. The
    # audit + the generated wiki must reflect the published tree, never internal
    # tooling a repo keeps tracked-but-ignored (e.g. an agent-loop runtime dir).
    ig = _git(root, "ls-files", "-i", "-c", "--exclude-standard", check=False)
    ignored = {ln for ln in ig.stdout.splitlines() if ln.strip()}
    return [f for f in tracked if f not in ignored]


def auditable_files(root: Path) -> list[str]:
    """Tracked files worth auditing (binary/generated skipped, docs/tests kept)."""
    return sorted(f for f in tracked_files(root) if not _skip(f))


def sha256_of(root: Path, rel: str) -> str:
    return hashlib.sha256((root / rel).read_bytes()).hexdigest()


def read_text(root: Path, rel: str) -> str | None:
    try:
        return (root / rel).read_text(encoding="utf-8")
    except UnicodeDecodeError, OSError:
        return None


def inventory(root: Path) -> tuple[dict[str, str], str]:
    """Return ``(per_file_sha, repo_inventory_hash)`` over auditable files.

    The inventory hash is sha256 over sorted ``(relpath, file_sha256)`` - the
    same shape autoswe's freshness manifest uses. Any added/removed/modified
    tracked file changes it, which is what re-keys dependency-derived fields.
    """
    per_file: dict[str, str] = {}
    for rel in auditable_files(root):
        try:
            per_file[rel] = sha256_of(root, rel)
        except OSError:
            continue
    agg = hashlib.sha256()
    for rel in sorted(per_file):
        agg.update(rel.encode())
        agg.update(per_file[rel].encode())
    return per_file, agg.hexdigest()
