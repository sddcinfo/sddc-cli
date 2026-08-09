"""Tests for the deep-review findings tier (`sddc repo audit review`).

Covers the identity model, the prose-free committed projection, ingest
validation (incl. the repo path boundary), finalized-vs-additive merge
semantics, derived staleness, the regression gate, the worklist ranking, and
the CLI ingest end to end on a throwaway git repo.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from click.testing import CliRunner

from sddc.commands.repo_audit import cli as audit_cli
from sddc.commands.repo_audit import store as lang_store
from sddc.commands.repo_audit.review import baseline, report, schema, store, worklist
from sddc.commands.repo_audit.review.model import ReviewFinding, ReviewRun, anchor_of


def _f(**kw) -> ReviewFinding:
    base = dict(
        path="src/x.py",
        line=10,
        category="concurrency",
        severity="high",
        finding_id="job-lock-not-released-on-timeout",
        symbol="jobrunner-run",
        confidence=9,
        excerpt="lock.acquire()",
    )
    base.update(kw)
    return ReviewFinding.from_dict(base)


def _run(findings, finalized, run_id="r1", reviewed_at="2026-06-10T00:00:00Z") -> ReviewRun:
    return ReviewRun(
        repo="demo",
        run_id=run_id,
        reviewed_at=reviewed_at,
        model="claude-fable-5",
        finalized_paths=finalized,
        metrics={"candidates": len(findings), "verified": len(findings)},
        findings=findings,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A tiny committed git repo, with both audit cache tiers in tmp."""
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path / "mono"))
    monkeypatch.setenv("SDDC_REPO_AUDIT_FULL_DIR", str(tmp_path / "full"))
    root = tmp_path / "demo"
    root.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=root,
            check=True,
            capture_output=True,
        )

    def write(rel: str, text: str):
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8")
        git("add", rel)

    git("init", "-q")
    write("src/x.py", "def run():\n    lock.acquire()\n    work()\n")
    write("src/auth.py", "def check(token):\n    return hmac_ok(token)\n")
    write("tests/test_x.py", "def test_run():\n    pass\n")
    git("commit", "-qm", "init")
    return root, write, git


# ── identity + projections ─────────────────────────────────────


def test_identity_excludes_drifting_fields() -> None:
    a = _f(line=10, severity="high", confidence=9, anchor="aaa")
    b = _f(line=99, severity="medium", confidence=8, anchor="bbb")
    assert a.identity() == b.identity()
    assert _f(finding_id="other-behavior").identity() != a.identity()
    assert _f(symbol="other-symbol").identity() != a.identity()
    assert _f(path="src/y.py").identity() != a.identity()


def test_identity_components_slugified() -> None:
    f = _f(finding_id="Job Lock! Not Released", symbol="JobRunner.run")
    assert f.identity() == "review|concurrency|job-lock-not-released|src/x.py|jobrunner-run"
    assert f.committed()["finding_id"] == "job-lock-not-released"


def test_committed_is_prose_free_and_full_carries_prose() -> None:
    f = _f(title="Lock leak", rationale="because", reason="confirmed", prior_note="tier1 said dead")
    lang_store.assert_no_prose(f.committed())  # must not raise
    full = f.full()
    assert full["title"] == "Lock leak" and full["excerpt"] == "lock.acquire()"
    with pytest.raises(ValueError):
        lang_store.assert_no_prose({"findings": [{"title": "leak"}]})
    with pytest.raises(ValueError):
        lang_store.assert_no_prose({"prior_note": "x"})


def test_anchor_normalizes_whitespace() -> None:
    assert anchor_of("a  b\n c") == anchor_of("a b c")
    assert anchor_of("") == ""


# ── ingest schema validation ───────────────────────────────────


def _payload(**kw) -> dict:
    p = {
        "repo": "demo",
        "run_id": "20260610-1",
        "reviewed_at": "2026-06-10T00:00:00Z",
        "model": "claude-fable-5",
        "finalized_paths": ["src/x.py"],
        "metrics": {"candidates": 1, "verified": 1},
        "findings": [
            {
                "path": "src/x.py",
                "line": 2,
                "category": "concurrency",
                "severity": "high",
                "finding_id": "lock-leak",
                "symbol": "run",
                "confidence": 9,
                "excerpt": "lock.acquire()",
                "title": "Lock leak",
                "rationale": "no release",
                "reason": "verified",
            }
        ],
    }
    p.update(kw)
    return p


def test_validate_run_accepts_good_payload() -> None:
    assert schema.validate_run(_payload()) == []


def test_validate_run_rejects_shape_and_enums() -> None:
    assert schema.validate_run([]) == ["payload is not a JSON object"]
    assert any("missing top-level" in e for e in schema.validate_run({}))
    bad = _payload()
    bad["findings"][0]["category"] = "vibes"
    bad["findings"][0]["confidence"] = 11
    bad["findings"][0]["excerpt"] = " "
    errs = schema.validate_run(bad)
    assert any("category" in e for e in errs)
    assert any("confidence" in e for e in errs)
    assert any("excerpt" in e for e in errs)
    nofind = _payload(findings=[{"path": "src/x.py"}])
    assert any("missing" in e for e in schema.validate_run(nofind))


@pytest.mark.parametrize(
    "path",
    ["/etc/passwd", "../escape.py", "a/../../b.py", "a\\b.py", "~/x.py", "", "."],
)
def test_validate_run_rejects_unsafe_paths(path) -> None:
    bad = _payload()
    bad["findings"][0]["path"] = path
    assert schema.validate_run(bad), f"path {path!r} must be rejected"
    bad2 = _payload(finalized_paths=[path])
    assert schema.validate_run(bad2), f"finalized path {path!r} must be rejected"


def test_validate_paths_tracked_rejects_untracked(repo) -> None:
    root, _write, _git = repo
    ok = schema.validate_paths_tracked(_payload(), root, {"src/x.py"})
    assert ok == []
    errs = schema.validate_paths_tracked(_payload(), root, {"other.py"})
    assert errs and "not a tracked file" in errs[0]


# ── merge semantics ────────────────────────────────────────────


def test_merge_finalized_path_replaces_and_resolves() -> None:
    first = _run([_f(), _f(finding_id="second-issue", line=3)], finalized=["src/x.py"])
    committed, full, stats = store.merge_run(None, first)
    assert stats["added"] == 2 and stats["total"] == 2
    # Re-dive src/x.py fully; only one finding survives: the other is resolved.
    second = _run([_f(confidence=10, line=12)], finalized=["src/x.py"], run_id="r2")
    committed2, full2, stats2 = store.merge_run(full, second)
    assert stats2["updated"] == 1 and stats2["resolved"] == 1 and stats2["total"] == 1
    assert committed2["findings"][0]["confidence"] == 10  # new record wins wholesale


def test_merge_non_finalized_path_is_additive() -> None:
    first = _run([_f()], finalized=["src/x.py"])
    _c, full, _s = store.merge_run(None, first)
    # Second run touched src/x.py (summary tier / deferred) but did NOT finalize
    # it: the prior finding must survive even though it was not re-reported.
    second = _run([_f(path="src/auth.py", finding_id="token-not-checked", symbol="check")], finalized=[], run_id="r2")
    _c2, full2, stats2 = store.merge_run(full, second)
    ids = {f["finding_id"] for f in full2["findings"]}
    assert ids == {"job-lock-not-released-on-timeout", "token-not-checked"}
    assert stats2["kept"] == 1 and stats2["resolved"] == 0


def test_merge_out_of_scope_kept_verbatim_and_runs_capped() -> None:
    first = _run([_f()], finalized=["src/x.py"])
    _c, full, _s = store.merge_run(None, first)
    doc = full
    for i in range(25):
        nxt = _run([_f(path="src/auth.py", finding_id=f"issue-{i}", symbol="check")], finalized=[], run_id=f"r{i}")
        _c, doc, _s = store.merge_run(doc, nxt)
    assert len(doc["runs"]) == store.RUNS_KEPT
    assert any(f["finding_id"] == "job-lock-not-released-on-timeout" for f in doc["findings"])


def test_merge_flags_possible_rename() -> None:
    first = _run([_f()], finalized=["src/x.py"])
    _c, full, _s = store.merge_run(None, first)
    renamed = _run([_f(finding_id="lock-never-freed-on-timeout")], finalized=["src/x.py"], run_id="r2")
    _c2, _f2, stats2 = store.merge_run(full, renamed)
    assert stats2["resolved"] == 1
    assert stats2["possible_renames"] == [renamed.findings[0].identity()]


# ── baseline ───────────────────────────────────────────────────


def test_baseline_roundtrip_and_canonical_naming(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path))
    assert baseline.baseline_path("auto-sre") == baseline.baseline_path("autosre")
    findings = [_f(), _f(finding_id="second-issue")]
    saved = baseline.save_baseline("auto-sre", findings, "t")
    assert baseline.load_baseline("autosre") == saved
    extra = _f(finding_id="third-issue")
    assert [f.finding_id for f in baseline.new_findings(findings + [extra], saved)] == ["third-issue"]


# ── derived staleness + gate ───────────────────────────────────


def test_derive_stale_from_live_tree(repo) -> None:
    root, write, git = repo
    live = _f(path="src/x.py", excerpt="lock.acquire()")
    gone_file = _f(path="src/deleted.py", finding_id="dead-ref", excerpt="x")
    stale = report.derive_stale([live, gone_file], root)
    assert live.identity() not in stale
    assert gone_file.identity() in stale
    # Rewrite the file so the evidence disappears: the finding goes stale.
    write("src/x.py", "def run():\n    with lock:\n        work()\n")
    git("commit", "-qm", "fix")
    assert live.identity() in report.derive_stale([live], root)


def test_derive_stale_without_excerpt_only_checks_file(repo) -> None:
    root, _write, _git = repo
    committed_only = _f(excerpt="")
    assert report.derive_stale([committed_only], root) == set()


def test_gate_threshold_confidence_baseline_and_stale() -> None:
    high = _f()
    low_conf = _f(finding_id="hunch", confidence=6)
    medium = _f(finding_id="meh", severity="medium")
    g = report.gate([high, low_conf, medium], set(), "high")
    assert not g.passed and [f.finding_id for f in g.blocking] == [high.committed()["finding_id"]]
    assert report.gate([high], {high.identity()}, "high").passed  # baseline
    assert report.gate([high], set(), "high", stale={high.identity()}).passed  # stale
    assert not report.gate([medium], set(), "medium").passed  # threshold


# ── worklist ───────────────────────────────────────────────────


def test_worklist_ranks_code_over_tests_and_excludes_caches(repo) -> None:
    root, write, git = repo
    write(".repo-audit/demo.jsonl", "{}\n")
    write("docs/wiki/index.md", "# wiki\n")
    git("commit", "-qm", "more")
    wl = worklist.build_worklist(root, "demo", max_modules=1)
    all_paths = [e["path"] for m in wl["deep"] + wl["summary"] for e in m["files"]]
    assert not any(p.startswith(".repo-audit/") or p.startswith("docs/wiki/") for p in all_paths)
    assert wl["deep"][0]["module"] == "src"  # code outranks tests
    wl2 = worklist.build_worklist(root, "demo", max_modules=1)
    assert wl == wl2  # deterministic


def test_worklist_criticality_weights() -> None:
    assert worklist.criticality("src/auth.py", None) > worklist.criticality("src/util.py", None)
    assert worklist.criticality("tests/test_x.py", None) == pytest.approx(0.3)
    assert worklist.criticality("data/baselines.json", None) == pytest.approx(0.5)


# ── CLI end to end ─────────────────────────────────────────────


def test_cli_review_registered() -> None:
    assert "review" in audit_cli.audit.commands
    sub = audit_cli.audit.commands["review"]
    for name in ("ingest", "report", "status", "accept-baseline", "gate", "worklist"):
        assert name in sub.commands


def test_cli_ingest_end_to_end(repo, tmp_path) -> None:
    root, _write, _git = repo
    payload_fp = tmp_path / "findings.json"
    payload_fp.write_text(json.dumps(_payload()), encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(audit_cli.audit, ["review", "ingest", str(payload_fp), str(root)])
    assert res.exit_code == 0, res.output
    committed = json.loads(store.committed_path("demo").read_text(encoding="utf-8"))
    lang_store.assert_no_prose(committed)
    assert committed["findings"][0]["finding_id"] == "lock-leak"
    assert committed["findings"][0]["anchor"] == anchor_of("lock.acquire()")
    full = json.loads(store.full_path("demo").read_text(encoding="utf-8"))
    assert full["findings"][0]["title"] == "Lock leak"
    # gate blocks the new high finding, then passes after accept-baseline
    res2 = runner.invoke(audit_cli.audit, ["review", "gate", str(root)])
    assert res2.exit_code == 1
    res3 = runner.invoke(audit_cli.audit, ["review", "accept-baseline", str(root)])
    assert res3.exit_code == 0, res3.output
    res4 = runner.invoke(audit_cli.audit, ["review", "gate", str(root)])
    assert res4.exit_code == 0, res4.output


def test_accept_baseline_include_stale_records_every_identity(repo, tmp_path) -> None:
    root, write, _git = repo
    payload_fp = tmp_path / "findings.json"
    payload_fp.write_text(json.dumps(_payload()), encoding="utf-8")
    runner = CliRunner()
    assert runner.invoke(audit_cli.audit, ["review", "ingest", str(payload_fp), str(root)]).exit_code == 0
    # Rewrite the source so the finding's evidence is gone -> it is now stale.
    write("src/x.py", "def run():\n    work()\n")
    # Default accept skips the stale finding: empty baseline.
    res_default = runner.invoke(audit_cli.audit, ["review", "accept-baseline", str(root)])
    assert res_default.exit_code == 0, res_default.output
    assert baseline.load_baseline("demo") == set()
    # --include-stale records it anyway, so the baseline is identity-complete.
    res_all = runner.invoke(audit_cli.audit, ["review", "accept-baseline", str(root), "--include-stale"])
    assert res_all.exit_code == 0, res_all.output
    accepted = baseline.load_baseline("demo")
    assert len(accepted) == 1
    assert "lock-leak" in next(iter(accepted))


def test_cli_ingest_refuses_boundary_violations(repo, tmp_path) -> None:
    root, _write, _git = repo
    bad = _payload()
    bad["findings"][0]["path"] = "../escape.py"
    payload_fp = tmp_path / "bad.json"
    payload_fp.write_text(json.dumps(bad), encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(audit_cli.audit, ["review", "ingest", str(payload_fp), str(root)])
    assert res.exit_code == 1
    assert not store.committed_path("demo").exists()
    untracked = _payload()
    untracked["findings"][0]["path"] = "src/ghost.py"
    untracked["finalized_paths"] = ["src/ghost.py"]
    payload_fp.write_text(json.dumps(untracked), encoding="utf-8")
    res2 = runner.invoke(audit_cli.audit, ["review", "ingest", str(payload_fp), str(root)])
    assert res2.exit_code == 1
    assert "not a tracked file" in res2.output
