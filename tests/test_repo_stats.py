"""Tests for `sddc repo stats` and its `sddc.tools.repo_stats` engine.

Hermetic: every fixture is a throwaway git repo built under ``tmp_path`` with an
isolated git environment (no global/system config, no network, fixed identity
and commit dates). The CLI test monkeypatches ``find_repo_root`` so it can never
discover the real sddcinfo checkout.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from sddc.cli import cli
from sddc.tools import repo_stats as rs

# ── git fixture helpers ──────────────────────────────────────────────────────


def _env(
    home: Path, name: str = "Alice", email: str = "alice@example.com", date: str = "2026-01-01T00:00:00+0000"
) -> dict:
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "HOME": str(home),
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
            "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_DATE": date,
        }
    )
    return env


def _run(args: list[str], cwd: Path, env: dict) -> None:
    subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True, text=True)


def _init(path: Path, home: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], path, _env(home))


def _write(root: Path, rel: str, content: str | bytes) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        p.write_bytes(content)
    else:
        p.write_text(content)


def _commit(root: Path, home: Path, msg: str, **who) -> None:
    env = _env(home, **who)
    _run(["git", "add", "-A"], root, env)
    _run(["git", "commit", "-m", msg], root, env)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


# ── collect(): metrics, languages, symlink / binary / no-trailing-newline ────


def _build_alpha(tmp_path: Path, home: Path) -> Path:
    repo = tmp_path / "alpha"
    _init(repo, home)
    _write(repo, "main.py", "import os\nprint(os.getcwd())\n")  # 2 lines
    _write(repo, "lib/util.py", "x = 1\n")  # 1 line
    _write(repo, "tests/test_util.py", "def test_x():\n    assert True\n")  # 2 lines, test
    _write(repo, "README.md", "# Title\n\nHello\n")  # 3 lines, markdown
    _write(repo, "data.bin", b"\x00\x01\x02BINARY")  # binary (NUL)
    _write(repo, "notrail.txt", "a\nb")  # 2 lines, no trailing newline
    os.symlink("main.py", repo / "link.py")  # tracked symlink → must not be read
    _commit(repo, home, "first", name="Alice", email="alice@example.com")
    # Two extra Alice commits + one Bob commit → 3 commits, Alice is top author.
    _write(repo, "lib/util.py", "x = 100\ny = 2\n")  # rewrite line 1 + add line → 2 lines
    _commit(repo, home, "second", name="Alice", email="alice@example.com")
    _write(repo, "extra.py", "z = 3\n")  # +1 python line
    _commit(repo, home, "third", name="Bob", email="bob@example.com")
    return repo


def test_collect_metrics(tmp_path: Path, home: Path) -> None:
    repo = _build_alpha(tmp_path, home)
    r = rs.collect(rs.Target(name="alpha", path=repo), now=datetime(2026, 1, 11, tzinfo=UTC))

    assert r["commits"] == 3
    assert r["authors"] == 2
    assert "Alice" in r["top_author"]
    assert r["top_author_commits"] == 2
    assert r["first_commit"] == "2026-01-01"
    assert r["age_days"] == 10
    assert r["branch"] == "main"
    assert r["head"]  # short sha, non-empty

    # 6 regular files (main, util, test_util, README, data.bin, notrail, extra) = 7
    assert r["files"] == 7
    assert r["symlinks"] == 1  # link.py excluded from files/LOC
    assert r["binary_files"] == 1  # data.bin
    assert r["text_files"] == 6
    assert r["tests"] == 1

    langs = {ln["language"]: ln for ln in r["languages"]}
    # main.py 2 + util.py 2 + test_util.py 2 + extra.py 1 = 7 python lines across 4 files
    assert langs["Python"]["files"] == 4
    assert langs["Python"]["lines"] == 7
    assert langs["Markdown"]["lines"] == 3
    assert langs["Text"]["lines"] == 2  # notrail.txt last line counted w/o newline
    assert "data.bin" not in [ln["language"] for ln in r["languages"]]

    # code LOC = python only; total LOC = python + markdown + text
    assert r["code_lines"] == 7
    assert r["total_lines"] == 7 + 3 + 2


def test_symlink_not_followed_or_double_counted(tmp_path: Path, home: Path) -> None:
    repo = _build_alpha(tmp_path, home)
    r = rs.collect(rs.Target(name="alpha", path=repo), now=datetime(2026, 1, 11, tzinfo=UTC))
    # main.py is counted once; the link.py symlink to it is not read.
    assert r["symlinks"] == 1
    py_files = next(ln for ln in r["languages"] if ln["language"] == "Python")["files"]
    assert py_files == 4  # not 5 - link.py (→ main.py) excluded


def test_churn(tmp_path: Path, home: Path) -> None:
    repo = _build_alpha(tmp_path, home)
    r = rs.collect(rs.Target(name="alpha", path=repo), churn=True, now=datetime(2026, 1, 11, tzinfo=UTC))
    assert r["churn"]["added"] > 0
    assert r["churn"]["deleted"] >= 1  # util.py rewrite deleted a line


# ── subtree target (scoped vs unscoped git) ──────────────────────────────────


def test_subtree_scoping_and_valid_branch(tmp_path: Path, home: Path) -> None:
    root = tmp_path / "mono"
    _init(root, home)
    _write(root, "outside.py", "outside = 1\n")  # outside the subtree
    _write(root, "sddc-cli/inside.py", "a = 1\nb = 2\n")  # 2 lines
    _write(root, "sddc-cli/tests/test_in.py", "def test():\n    pass\n")  # 2 lines, test
    _commit(root, home, "init")

    t = rs.Target(name="sddc-cli", path=root, pathspec="sddc-cli", label="monorepo subtree")
    r = rs.collect(t, now=datetime(2026, 1, 2, tzinfo=UTC))

    assert r["files"] == 2  # only files under sddc-cli/, outside.py excluded
    assert r["tests"] == 1
    py = next(ln for ln in r["languages"] if ln["language"] == "Python")
    assert py["lines"] == 4  # inside.py(2) + test_in.py(2); outside.py not counted
    # regression guard: repo-global queries still work for a subtree target
    assert r["branch"] == "main"
    assert r["head"]
    assert r["tags"] == 0


# ── discovery ────────────────────────────────────────────────────────────────


def test_discover_targets(tmp_path: Path) -> None:
    (tmp_path / "repos" / "foo" / ".git").mkdir(parents=True)
    (tmp_path / "repos" / "bar").mkdir(parents=True)  # not a git repo
    (tmp_path / "sddc-cli").mkdir()
    (tmp_path / ".git").mkdir()  # monorepo root is a git repo

    targets = rs.discover_targets(tmp_path)
    names = [t.name for t in targets]
    assert names == ["foo", "sddc-cli"]  # bar skipped, sddc-cli last
    sddc = targets[-1]
    assert sddc.pathspec == "sddc-cli"
    assert sddc.kind == "subtree"


# ── resolve_targets ──────────────────────────────────────────────────────────


def _fake_targets() -> list[rs.Target]:
    return [
        rs.Target(name="dap-cli", path=Path("/x/dap-cli")),
        rs.Target(name="dap-cli-private", path=Path("/x/dap-cli-private")),
        rs.Target(name="auto-sre", path=Path("/x/auto-sre")),
    ]


def test_resolve_exact_match_wins() -> None:
    out = rs.resolve_targets(_fake_targets(), ("dap-cli",))
    assert [t.name for t in out] == ["dap-cli"]  # not also dap-cli-private


def test_resolve_dash_insensitive() -> None:
    out = rs.resolve_targets(_fake_targets(), ("autosre",))
    assert [t.name for t in out] == ["auto-sre"]


def test_resolve_ambiguous_raises() -> None:
    with pytest.raises(rs.RepoStatsError, match="ambiguous"):
        rs.resolve_targets(_fake_targets(), ("dap",))


def test_resolve_unknown_raises() -> None:
    with pytest.raises(rs.RepoStatsError, match="no repo matches"):
        rs.resolve_targets(_fake_targets(), ("nope",))


def test_resolve_empty_returns_all() -> None:
    targets = _fake_targets()
    assert rs.resolve_targets(targets, ()) == targets


# ── per-repo error isolation ─────────────────────────────────────────────────


def test_build_report_skips_bad_repo(tmp_path: Path, home: Path) -> None:
    good = _build_alpha(tmp_path, home)
    bad = tmp_path / "empty"
    _init(bad, home)  # no commits → rev-list HEAD fails

    targets = [rs.Target(name="alpha", path=good), rs.Target(name="empty", path=bad)]
    report = rs.build_report(targets, now=datetime(2026, 1, 11, tzinfo=UTC))

    by_name = {r["name"]: r for r in report.repos}
    assert by_name["empty"].get("skipped") is True
    assert "error" in by_name["empty"]
    assert by_name["alpha"]["commits"] == 3

    totals = report.totals()
    assert totals["repos"] == 1  # only the good one
    assert totals["skipped"] == 1


def test_build_report_strict_raises(tmp_path: Path, home: Path) -> None:
    bad = tmp_path / "empty"
    _init(bad, home)
    with pytest.raises(rs.RepoStatsError):
        rs.build_report([rs.Target(name="empty", path=bad)], strict=True)


# ── CLI (json) - never touches the real sddcinfo checkout ─────────────────────


def test_cli_json(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "mono"
    _init(root, home)
    _write(root, "sddc-cli/inside.py", "a = 1\n")
    _commit(root, home, "root init")
    # a standalone repo under repos/
    alpha = root / "repos" / "alpha"
    _init(alpha, home)
    _write(alpha, "main.py", "print('hi')\n")
    _commit(alpha, home, "alpha init")

    monkeypatch.setattr("sddc.commands.repo_stats.find_repo_root", lambda: root)

    result = CliRunner().invoke(cli, ["--json", "repo", "stats"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    names = {r["name"] for r in payload["repos"]}
    assert {"alpha", "sddc-cli"} <= names
    assert payload["totals"]["repos"] >= 2


def test_cli_unknown_repo_errors(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "mono"
    _init(root, home)
    _write(root, "sddc-cli/x.py", "a = 1\n")
    _commit(root, home, "init")
    monkeypatch.setattr("sddc.commands.repo_stats.find_repo_root", lambda: root)

    result = CliRunner().invoke(cli, ["repo", "stats", "does-not-exist"])
    assert result.exit_code != 0
    assert "no repo matches" in result.output
