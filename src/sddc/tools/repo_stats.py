"""Repository "nerd stats" - purely-local git + line-count analytics.

Drives ``sddc repo stats``. Everything is computed from the working tree and
``git`` metadata; nothing is uploaded. No external tools (cloc/tokei/scc) are
required - line counts are computed in-process by extension, so the only
dependency is ``git`` itself.

Two kinds of target are supported:

* a **standalone** repo (``repos/meeting-scribe`` etc.) - git runs with
  ``-C <path>`` and no pathspec.
* a **subtree** of this monorepo (``sddc-cli/`` inside sddcinfo) - git runs at
  the monorepo root but every command is scoped with ``-- <pathspec>`` and line
  counts only walk files under that prefix.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

# ── Language mapping (extension → display language) ──────────────────────────
# Lower-cased, leading dot stripped. Anything unmapped is bucketed as "other".
LANG_BY_EXT: dict[str, str] = {
    "py": "Python",
    "pyi": "Python",
    "ipynb": "Jupyter",
    "js": "JavaScript",
    "mjs": "JavaScript",
    "cjs": "JavaScript",
    "jsx": "JavaScript",
    "ts": "TypeScript",
    "tsx": "TypeScript",
    "go": "Go",
    "rs": "Rust",
    "c": "C",
    "h": "C/C++ header",
    "hpp": "C/C++ header",
    "cc": "C++",
    "cpp": "C++",
    "cxx": "C++",
    "java": "Java",
    "rb": "Ruby",
    "php": "PHP",
    "cs": "C#",
    "swift": "Swift",
    "kt": "Kotlin",
    "scala": "Scala",
    "lua": "Lua",
    "sh": "Shell",
    "bash": "Shell",
    "zsh": "Shell",
    "fish": "Shell",
    "ps1": "PowerShell",
    "sql": "SQL",
    "html": "HTML",
    "htm": "HTML",
    "css": "CSS",
    "scss": "CSS",
    "sass": "CSS",
    "less": "CSS",
    "vue": "Vue",
    "svelte": "Svelte",
    "yaml": "YAML",
    "yml": "YAML",
    "json": "JSON",
    "json5": "JSON",
    "toml": "TOML",
    "ini": "INI",
    "cfg": "INI",
    "conf": "Config",
    "xml": "XML",
    "proto": "Protobuf",
    "md": "Markdown",
    "markdown": "Markdown",
    "rst": "reStructuredText",
    "txt": "Text",
    "tf": "Terraform",
    "tfvars": "Terraform",
    "dockerfile": "Dockerfile",
    "make": "Makefile",
    "mk": "Makefile",
    "j2": "Jinja",
    "jinja": "Jinja",
    "jinja2": "Jinja",
}

# Languages we count as "code" for the code-LOC subtotal (everything else is
# config/docs/data and only contributes to the total).
CODE_LANGS: frozenset[str] = frozenset(
    {
        "Python",
        "JavaScript",
        "TypeScript",
        "Go",
        "Rust",
        "C",
        "C/C++ header",
        "C++",
        "Java",
        "Ruby",
        "PHP",
        "C#",
        "Swift",
        "Kotlin",
        "Scala",
        "Lua",
        "Shell",
        "PowerShell",
        "SQL",
        "Vue",
        "Svelte",
    }
)


class RepoStatsError(RuntimeError):
    """Raised when git is missing or a target cannot be inspected."""


@dataclass
class Target:
    """A repository (or monorepo subtree) to gather stats for."""

    name: str
    path: Path  # directory git runs in (the git work-tree root)
    pathspec: str | None = None  # subtree prefix, or None for the whole repo
    label: str = ""  # optional extra note shown to humans

    @property
    def kind(self) -> str:
        return "subtree" if self.pathspec else "repo"


# ── git plumbing ─────────────────────────────────────────────────────────────


def _git(target: Target, args: list[str], *, scoped: bool = True) -> str:
    """Run git for *target* and return stdout (stripped).

    When ``scoped`` and the target has a pathspec, ``-- <pathspec>`` is
    appended so log/rev-list/shortlog only see that subtree.
    """
    cmd = ["git", "-C", str(target.path), *args]
    if scoped and target.pathspec:
        cmd += ["--", target.pathspec]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError as e:  # git not installed
        raise RepoStatsError("git executable not found on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise RepoStatsError(f"git timed out: {' '.join(args)}") from e
    if result.returncode != 0:
        raise RepoStatsError(f"git {' '.join(args)} failed in {target.path}: {result.stderr.strip()}")
    return result.stdout.strip()


def is_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


# ── discovery ────────────────────────────────────────────────────────────────


def discover_targets(repo_root: Path) -> list[Target]:
    """Discover stat targets under *repo_root*.

    Returns every standalone git repo directly under ``repos/`` plus the
    ``sddc-cli/`` subtree of the monorepo itself. Sorted by name, with the
    sddc-cli subtree last so the monorepo's own CLI reads as a footnote.
    """
    targets: list[Target] = []
    repos_dir = repo_root / "repos"
    if repos_dir.is_dir():
        for child in sorted(repos_dir.iterdir()):
            if child.is_dir() and is_git_repo(child):
                targets.append(Target(name=child.name, path=child))

    sddc_cli = repo_root / "sddc-cli"
    if sddc_cli.is_dir() and is_git_repo(repo_root):
        targets.append(Target(name="sddc-cli", path=repo_root, pathspec="sddc-cli", label="monorepo subtree"))

    return targets


def _norm(name: str) -> str:
    return name.lower().replace("-", "").replace("_", "")


def resolve_targets(targets: list[Target], queries: tuple[str, ...]) -> list[Target]:
    """Resolve each query to exactly one target. Empty queries → all targets.

    Matching is dash/underscore/case-insensitive. For each query an **exact**
    normalized name match wins outright; otherwise a substring match is accepted
    only when it is unique. Zero matches or an ambiguous substring (e.g.
    ``dapcli`` would otherwise also catch ``dapcli-private``) raises so the
    user never silently gets the wrong repo. Order/de-dup follows first mention.
    """
    if not queries:
        return targets
    resolved: list[Target] = []
    seen: set[int] = set()
    for q in queries:
        nq = _norm(q)
        matches = [t for t in targets if _norm(t.name) == nq]
        if not matches:
            matches = [t for t in targets if nq in _norm(t.name)]
        if not matches:
            raise RepoStatsError(f"no repo matches {q!r}")
        if len(matches) > 1:
            names = ", ".join(sorted(t.name for t in matches))
            raise RepoStatsError(f"{q!r} is ambiguous - matches: {names}")
        t = matches[0]
        if id(t) not in seen:
            seen.add(id(t))
            resolved.append(t)
    return resolved


# ── line counting ────────────────────────────────────────────────────────────


def _ext_of(path: str) -> str:
    base = path.rsplit("/", 1)[-1]
    low = base.lower()
    if low == "dockerfile" or low.startswith("dockerfile."):
        return "dockerfile"
    if low == "makefile":
        return "make"
    if "." not in base:
        return ""
    return base.rsplit(".", 1)[-1].lower()


def _count_lines(abs_path: Path) -> int | None:
    """Return newline count for a text file, or None if binary/unreadable.

    A file is treated as binary if a NUL byte appears in the first 8 KiB. The
    final line is counted even when it lacks a trailing newline.
    """
    try:
        data = abs_path.read_bytes()
    except OSError:
        return None
    if not data:
        return 0
    if b"\x00" in data[:8192]:
        return None
    lines = data.count(b"\n")
    if not data.endswith(b"\n"):
        lines += 1
    return lines


@dataclass
class TrackedEntry:
    """One ``git ls-files -s`` entry: index mode + repo-relative path."""

    mode: str
    path: str

    @property
    def is_regular(self) -> bool:
        return self.mode in ("100644", "100755")

    @property
    def is_symlink(self) -> bool:
        return self.mode == "120000"

    @property
    def is_gitlink(self) -> bool:  # submodule pointer
        return self.mode == "160000"


def list_tracked(target: Target) -> list[TrackedEntry]:
    """Tracked entries for *target* via ``git ls-files -s -z`` (mode + path).

    Using ``-s`` (staged) gives the index mode, which is how we tell regular
    files from symlinks (``120000``) and submodule gitlinks (``160000``) without
    ever touching the working tree.
    """
    ls_args = ["ls-files", "-s", "-z"]
    if target.pathspec:
        ls_args += ["--", target.pathspec]
    raw = _git(target, ls_args, scoped=False)
    entries: list[TrackedEntry] = []
    for record in raw.split("\0"):
        if not record:
            continue
        meta, _, path = record.partition("\t")  # "<mode> <sha> <stage>\t<path>"
        if not path:
            continue
        mode = meta.split(" ", 1)[0]
        entries.append(TrackedEntry(mode=mode, path=path))
    return entries


def _is_test_path(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    parts = path.split("/")
    return (
        (base.startswith("test_") and base.endswith(".py"))
        or base.endswith("_test.py")
        or base.endswith((".test.ts", ".test.js", ".spec.ts", ".spec.js"))
        or ("tests" in parts and base.endswith((".py", ".ts", ".js")))
    )


def analyze_files(target: Target) -> dict:
    """Classify tracked files and count lines, in a single pass.

    Symlinks and submodule gitlinks are never read. ``files`` is the true count
    of tracked regular blobs (binary assets included), of which ``text_files``
    were countable and ``binary_files`` were skipped as binary/unreadable.
    """
    by_lang: dict[str, dict[str, int]] = {}
    files = text_files = binary_files = symlinks = tests = 0

    for entry in list_tracked(target):
        if entry.is_gitlink:
            continue
        if entry.is_symlink:
            symlinks += 1
            continue
        # regular file
        files += 1
        if _is_test_path(entry.path):
            tests += 1
        abs_path = target.path / entry.path
        # Defense in depth: even if the index mode says regular, refuse to follow
        # a working-tree symlink (could escape the repo / double-count).
        if abs_path.is_symlink():
            binary_files += 1
            continue
        n = _count_lines(abs_path)
        if n is None:
            binary_files += 1
            continue
        text_files += 1
        lang = LANG_BY_EXT.get(_ext_of(entry.path), "other")
        bucket = by_lang.setdefault(lang, {"files": 0, "lines": 0})
        bucket["files"] += 1
        bucket["lines"] += n

    return {
        "by_lang": by_lang,
        "files": files,
        "text_files": text_files,
        "binary_files": binary_files,
        "symlinks": symlinks,
        "tests": tests,
    }


# ── git metadata ─────────────────────────────────────────────────────────────


def _int(s: str) -> int:
    return int(s) if s.strip().isdigit() else 0


def _churn(target: Target) -> dict[str, int]:
    """Sum added/deleted lines across all commits (walks full history)."""
    out = _git(target, ["log", "--numstat", "--format=", "--no-renames"])
    added = deleted = 0
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) >= 2:
            added += _int(cols[0])  # "-" (binary) → 0 via _int
            deleted += _int(cols[1])
    return {"added": added, "deleted": deleted}


def collect(target: Target, *, churn: bool = False, now: datetime | None = None) -> dict:
    """Gather the full stat bundle for one target."""
    now = now or datetime.now(UTC)

    commits = _int(_git(target, ["rev-list", "--count", "HEAD"]))

    # shortlog wants the revision range before the pathspec separator.
    shortlog_args = ["shortlog", "-sne", "HEAD"]
    shortlog = _git(target, shortlog_args)
    authors: list[tuple[int, str]] = []
    for line in shortlog.splitlines():
        line = line.strip()
        if not line:
            continue
        count_str, _, who = line.partition("\t")
        authors.append((_int(count_str), who.strip()))
    authors.sort(reverse=True)

    dates = _git(target, ["log", "--format=%ct", "HEAD"]).splitlines()
    first_ts = _int(dates[-1]) if dates else 0
    last_ts = _int(dates[0]) if dates else 0
    first = datetime.fromtimestamp(first_ts, tz=UTC) if first_ts else None
    last = datetime.fromtimestamp(last_ts, tz=UTC) if last_ts else None
    age_days = (now - first).days if first else 0

    def _since(days: int) -> int:
        out = _git(target, ["rev-list", "--count", f"--since={days}.days.ago", "HEAD"])
        return _int(out)

    fa = analyze_files(target)
    by_lang = fa["by_lang"]
    total_lines = sum(b["lines"] for b in by_lang.values())
    code_lines = sum(b["lines"] for lang, b in by_lang.items() if lang in CODE_LANGS)

    branch = _git(target, ["rev-parse", "--abbrev-ref", "HEAD"], scoped=False)
    head = _git(target, ["rev-parse", "--short", "HEAD"], scoped=False)
    if target.pathspec:
        tags = 0  # tags are repo-global; meaningless for a subtree
    else:
        tags = len([t for t in _git(target, ["tag"], scoped=False).splitlines() if t.strip()])

    result = {
        "name": target.name,
        "kind": target.kind,
        "label": target.label,
        "path": str(target.path) + (f"/{target.pathspec}" if target.pathspec else ""),
        "commits": commits,
        "authors": len(authors),
        "top_author": authors[0][1] if authors else None,
        "top_author_commits": authors[0][0] if authors else 0,
        "first_commit": first.date().isoformat() if first else None,
        "last_commit": last.date().isoformat() if last else None,
        "age_days": age_days,
        "commits_7d": _since(7),
        "commits_30d": _since(30),
        "files": fa["files"],
        "text_files": fa["text_files"],
        "binary_files": fa["binary_files"],
        "symlinks": fa["symlinks"],
        "total_lines": total_lines,
        "code_lines": code_lines,
        "tests": fa["tests"],
        "tags": tags,
        "branch": branch,
        "head": head,
        "languages": _languages_sorted(by_lang),
    }
    if churn:
        result["churn"] = _churn(target)
    return result


def _languages_sorted(by_lang: dict[str, dict[str, int]]) -> list[dict]:
    rows = [{"language": lang, "files": b["files"], "lines": b["lines"]} for lang, b in by_lang.items()]
    rows.sort(key=lambda r: (-r["lines"], r["language"]))
    return rows


# ── aggregation ──────────────────────────────────────────────────────────────


@dataclass
class Report:
    repos: list[dict] = field(default_factory=list)

    def ok_repos(self) -> list[dict]:
        return [r for r in self.repos if not r.get("skipped")]

    def totals(self) -> dict:
        ok = self.ok_repos()
        keys = ["commits", "files", "text_files", "total_lines", "code_lines", "tests", "tags"]
        out: dict = {k: sum(r.get(k, 0) for r in ok) for k in keys}
        out["repos"] = len(ok)
        out["skipped"] = len(self.repos) - len(ok)
        if any("churn" in r for r in ok):
            out["churn"] = {
                "added": sum(r.get("churn", {}).get("added", 0) for r in ok),
                "deleted": sum(r.get("churn", {}).get("deleted", 0) for r in ok),
            }
        return out


def build_report(
    targets: list[Target], *, churn: bool = False, strict: bool = False, now: datetime | None = None
) -> Report:
    """Collect stats for each target.

    Resilient by default: a target that can't be inspected (bad HEAD, broken
    worktree, permissions) yields a ``{"name", "error", "skipped": True}`` entry
    and the sweep continues. ``strict`` re-raises the first failure instead.
    """
    repos: list[dict] = []
    for t in targets:
        try:
            repos.append(collect(t, churn=churn, now=now))
        except RepoStatsError as e:
            if strict:
                raise
            repos.append({"name": t.name, "kind": t.kind, "error": str(e), "skipped": True})
    return Report(repos=repos)


# ── formatting helpers ───────────────────────────────────────────────────────


def fmt_int(n: int) -> str:
    return f"{n:,}"


def fmt_lines(n: int) -> str:
    """Compact line counts: 1234 → '1.2k', 1500000 → '1.5M'."""
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}k"
    return f"{n / 1_000_000:.2f}M"


def fmt_age(days: int) -> str:
    if days <= 0:
        return "today"
    if days < 30:
        return f"{days}d"
    if days < 365:
        return f"{days // 30}mo"
    years = days / 365
    return f"{years:.1f}y"
