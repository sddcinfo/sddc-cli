"""Tests for the `sddc repo audit` apply tier (gated cleanup) and codex routing.

Split from ``test_repo_audit.py`` to keep that module under the 1000-line
ceiling. Covers eligibility, codex validate-and-sweep routing, the
comment-line-only clean edit, the ``--only-kind`` blast-radius filter, the
worktree verification contract, and the dry-run/execute/gate-fail paths.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sddc.commands.repo_audit import (
    apply as apply_mod,
)
from sddc.commands.repo_audit import (
    codex,
    store,
)
from sddc.commands.repo_audit.store import (
    CodexVerdict,
    FileRecord,
    Finding,
    Recommendation,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A tiny committed git repo, with the audit cache redirected into tmp."""
    root = tmp_path / "demo"
    root.mkdir()
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path / "mono"))
    monkeypatch.setenv("SDDC_REPO_AUDIT_FULL_DIR", str(tmp_path / "full"))

    def write(rel: str, content: str) -> None:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    _git(root, "init", "-q")
    return root, write


def _commit(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "x")


def _rec(path, action="delete", agree=True, conf=0.9, signals=None):
    return FileRecord(
        path=path,
        sha256="s",
        size=1,
        lang="python",
        scanned_at="t",
        classification="dead",
        entrypoint_signals=signals or [],
        recommendation=Recommendation(action, conf, "x"),
        codex_verdict=CodexVerdict(agree=agree),
    )


def test_apply_eligibility_rules():
    sweep = {"false_delete": ["b.py"]}
    assert apply_mod.eligible(_rec("a.py"), sweep, "delete")[0]
    assert not apply_mod.eligible(_rec("b.py"), sweep, "delete")[0]  # false_delete
    assert not apply_mod.eligible(_rec("a.py", agree=False), sweep, "delete")[0]
    assert not apply_mod.eligible(_rec("a.py", agree=None), sweep, "delete")[0]
    assert not apply_mod.eligible(_rec("a.py", conf=0.3), sweep, "delete")[0]
    assert not apply_mod.eligible(_rec("a.py", signals=["imported-by:2"]), sweep, "delete")[0]


def test_validate_and_sweep_routes_targets_and_runs_concurrent(monkeypatch):
    import threading
    import time

    records = [
        _rec("a.py", action="delete"),
        _rec("b.py", action="clean"),
        _rec("c.py", action="delete"),
        _rec("keep.py", action="keep"),
    ]
    # Track peak concurrency to prove the calls fan out rather than serialize.
    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def fake_validate(rec, *, allow_raw=False):
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        time.sleep(0.05)
        with lock:
            active["now"] -= 1
        return CodexVerdict(agree=True, reason_code=f"judged:{rec.path}")

    monkeypatch.setattr(codex, "validate_record", fake_validate)
    monkeypatch.setattr(codex, "repo_sweep", lambda recs: {"false_delete": [], "missed": [], "reason": "ok"})

    n, sweep = codex.validate_and_sweep(records, {"delete", "clean"})

    assert n == 3  # keep.py is not a target
    assert sweep["reason"] == "ok"
    # Only the three in-target records got a fresh verdict; keep.py is untouched.
    assert records[0].codex_verdict.reason_code == "judged:a.py"
    assert records[1].codex_verdict.reason_code == "judged:b.py"
    assert records[2].codex_verdict.reason_code == "judged:c.py"
    # Concurrency: at least two judgements overlapped (serial would peak at 1).
    assert active["peak"] >= 2


def test_validate_and_sweep_deletes_only_skips_clean(monkeypatch):
    records = [_rec("a.py", action="delete"), _rec("b.py", action="clean")]
    judged = []
    monkeypatch.setattr(
        codex,
        "validate_record",
        lambda rec, *, allow_raw=False: judged.append(rec.path) or CodexVerdict(agree=True),
    )
    monkeypatch.setattr(codex, "repo_sweep", lambda recs: {})
    n, _ = codex.validate_and_sweep(records, {"delete"})
    assert n == 1
    assert judged == ["a.py"]  # clean record skipped under deletes-only


def test_clean_text_only_removes_comment_lines():
    text = "# formerly the loader\ncode = 1  # formerly inline\nplain\n"
    new, removed, skipped = apply_mod._clean_text(text, {1, 2})
    assert removed == [1]  # full-line comment removed
    assert skipped == [2]  # code line kept for manual review
    assert "# formerly the loader" not in new
    assert "code = 1" in new


def test_clean_text_removes_narration_comment_lines():
    text = "    # Build the request body\n    body = make()\n"
    new, removed, skipped = apply_mod._clean_text(text, {1})
    assert removed == [1]
    assert skipped == []
    assert "# Build the request body" not in new
    assert "body = make()" in new


def test_candidate_changes_only_kind_scopes_the_clean():
    rec = _rec("a.py", action="clean")
    rec.findings = [
        Finding(kind="noise-comment", line=1, rule_id="noise-comment.narration", source="regex", severity="warn"),
        Finding(kind="em-dash", line=2, rule_id="em-dash.present", source="regex", severity="warn"),
    ]
    scoped = list(apply_mod._candidate_changes([rec], {}, "clean", "noise-comment"))
    assert scoped == [(rec, ("clean", {1}))]  # the em-dash line is NOT in the blast radius
    unscoped = list(apply_mod._candidate_changes([rec], {}, "clean"))
    assert unscoped == [(rec, ("clean", {1, 2}))]


def test_verify_contract_run_checks_uses_stage_flag(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "run_checks.py").write_text("", encoding="utf-8")
    cmds = dict(apply_mod._verify_contract("x", tmp_path))
    # run_checks.py takes --stage {commit,ci}; a positional "ci" exits 2 and
    # the worktree gate would read that as a verification failure.
    assert cmds["run_checks"][1:] == ["scripts/run_checks.py", "--stage", "ci"]


def test_link_build_env_links_venv_and_node_modules(tmp_path):
    root = tmp_path / "src"
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").write_text("#!/bin/sh\n")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "overlay" / "node_modules").mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()

    links = apply_mod._link_build_env(root, wt)

    # All three env dirs are linked into the worktree and resolve to the source.
    assert (wt / ".venv" / "bin" / "python").exists()
    assert (wt / "node_modules" / "pkg").is_dir()
    assert (wt / "overlay" / "node_modules").exists()
    assert {p.name for p in links} == {".venv", "node_modules"}

    # Teardown unlinks the symlinks without following them into the source tree.
    for link in links:
        link.unlink(missing_ok=True)
    assert (root / ".venv" / "bin" / "python").exists()  # source intact
    assert (root / "node_modules" / "pkg").is_dir()


def test_link_build_env_noop_when_absent(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    assert apply_mod._link_build_env(root, wt) == []  # nothing to link


def test_toolchain_env_injects_source_repo_path(tmp_path, monkeypatch):
    """The /tmp worktree escapes the source repo's mise config walk-up, so
    inherited tools (the monorepo's node pin) vanish from PATH there. The env
    probe must capture PATH as the SOURCE repo resolves it; mise absent or a
    failed probe degrades to None (inherit)."""
    root = tmp_path / "src"
    root.mkdir()

    monkeypatch.setattr(apply_mod.shutil, "which", lambda name: "/usr/bin/mise")
    monkeypatch.setattr(
        apply_mod.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 0, stdout="/tools/node/bin:/usr/bin\n", stderr=""),
    )
    env = apply_mod._toolchain_env(root)
    assert env is not None and env["PATH"] == "/tools/node/bin:/usr/bin"

    # probe failure -> inherit
    monkeypatch.setattr(
        apply_mod.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom"),
    )
    assert apply_mod._toolchain_env(root) is None

    # no mise -> inherit
    monkeypatch.setattr(apply_mod.shutil, "which", lambda name: None)
    assert apply_mod._toolchain_env(root) is None


def test_trust_toolchain_trusts_worktree_mise_config(tmp_path, monkeypatch):
    """mise refuses ALL tool resolution under an untrusted tmp worktree (node/npm
    vanish from PATH), so the verify gate failed environmentally before it could
    exercise the staged change. The trust step must run against the worktree's
    mise config; no mise or no config = clean no-op."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "mise.toml").write_text("[tools]\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(apply_mod.shutil, "which", lambda name: "/usr/bin/mise")
    monkeypatch.setattr(
        apply_mod.subprocess,
        "run",
        lambda argv, **k: calls.append(argv) or subprocess.CompletedProcess(argv, 0),
    )
    apply_mod._trust_toolchain(wt)
    assert calls == [["mise", "trust", str(wt / "mise.toml")]]

    # no config -> no-op
    calls.clear()
    empty = tmp_path / "empty"
    empty.mkdir()
    apply_mod._trust_toolchain(empty)
    assert calls == []

    # no mise on PATH -> no-op
    monkeypatch.setattr(apply_mod.shutil, "which", lambda name: None)
    apply_mod._trust_toolchain(wt)
    assert calls == []


def test_apply_dry_run_does_not_mutate(repo, monkeypatch):
    root, write = repo
    write("dead.py", "x = 1\n")
    _commit(root)
    store.save("demo", [_rec("dead.py")])
    monkeypatch.setattr(apply_mod, "_run_worktree_verify", lambda *a, **k: [{"check": "precommit", "status": "pass"}])
    res = apply_mod.apply_repo(root, "demo", kind="delete", execute=False)
    assert res["applied"] is False
    assert (root / "dead.py").exists()  # untouched on dry-run
    assert res["planned"][0]["path"] == "dead.py"


def test_apply_execute_deletes_after_gate(repo, monkeypatch):
    root, write = repo
    write("dead.py", "x = 1\n")
    _commit(root)
    store.save("demo", [_rec("dead.py")])
    monkeypatch.setattr(apply_mod, "_run_worktree_verify", lambda *a, **k: [{"check": "precommit", "status": "pass"}])
    res = apply_mod.apply_repo(root, "demo", kind="delete", execute=True)
    assert res["applied"] is True
    assert not (root / "dead.py").exists()


def test_apply_blocks_when_gate_fails(repo, monkeypatch):
    root, write = repo
    write("dead.py", "x = 1\n")
    _commit(root)
    store.save("demo", [_rec("dead.py")])
    monkeypatch.setattr(
        apply_mod, "_run_worktree_verify", lambda *a, **k: [{"check": "precommit", "status": "fail", "code": 1}]
    )
    res = apply_mod.apply_repo(root, "demo", kind="delete", execute=True)
    assert res["applied"] is False
    assert (root / "dead.py").exists()
