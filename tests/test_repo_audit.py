"""Tests for the `sddc repo audit` file-metadata audit.

The expensive tiers (Qwen, codex) are mocked. The security-critical invariants
get dedicated asserts: the committed cache must never carry prose, codex must
receive a sanitized payload, freshness must invalidate on policy/inventory
changes, and a structurally-reachable file must never be delete-eligible.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from sddc.commands.repo_audit import (
    ceiling,
    codex,
    depgraph,
    llm,
    redact,
    report,
    rules,
    scan,
    store,
)
from sddc.commands.repo_audit.store import (
    CodexVerdict,
    FileRecord,
    Finding,
    Recommendation,
)


# ── fixtures ───────────────────────────────────────────────────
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


# ── store: committed tier is prose-free ────────────────────────
def test_committed_record_has_no_prose():
    rec = FileRecord(
        path="a.py",
        sha256="s",
        size=1,
        lang="python",
        scanned_at="t",
        recommendation=Recommendation(
            "delete", 0.9, "obsolete-one-off", rationale="this used to be the migration shim"
        ),
        codex_verdict=CodexVerdict(agree=True, reason_code="confirmed", reason="raw private text"),
        findings=[Finding("plan-content", 3, "plan-content.phase", "regex", "warn", text="see .claude/plans/foo")],
    )
    committed = rec.committed()
    store.assert_no_prose(committed)  # must not raise
    blob = json.dumps(committed)
    assert "migration shim" not in blob
    assert "raw private text" not in blob
    assert ".claude/plans/foo" not in blob
    # but the full tier keeps the prose for local viewing
    assert "migration shim" in json.dumps(rec.full())


def test_assert_no_prose_rejects_injected_text():
    with pytest.raises(ValueError):
        store.assert_no_prose({"findings": [{"text": "leak"}]})


def test_save_load_roundtrip_and_committed_file_prose_free(repo):
    root, _write = repo
    rec = FileRecord(
        path="x.py",
        sha256="abc",
        size=2,
        lang="python",
        scanned_at="t",
        classification="one-off",
        recommendation=Recommendation("delete", 0.8, "one-off", rationale="secret rationale"),
    )
    store.save("demo", [rec])
    on_disk = store.committed_path("demo").read_text()
    assert "secret rationale" not in on_disk
    assert "secret rationale" in store.full_path("demo").read_text()
    loaded = store.load("demo")
    assert loaded["x.py"].recommendation.rationale == "secret rationale"


# ── freshness keying ───────────────────────────────────────────
def test_language_fresh_requires_policy_match():
    pol = {"rules_hash": "r", "prompt_hash": "p", "rubric_hash": "u", "model_id": "m"}
    rec = FileRecord(path="a", sha256="s", size=0, lang="py", scanned_at="t", policy=pol, ai_state="ok")
    assert rec.language_fresh("s", pol)
    assert not rec.language_fresh("different-sha", pol)
    assert not rec.language_fresh("s", {**pol, "model_id": "m2"})  # policy bump
    rec.ai_state = "pending"
    assert not rec.language_fresh("s", pol)


def test_deps_fresh_tracks_inventory():
    rec = FileRecord(path="a", sha256="s", size=0, lang="py", scanned_at="t", policy={"repo_inventory_hash": "inv1"})
    assert rec.deps_fresh("inv1")
    assert not rec.deps_fresh("inv2")


# ── regex rules ────────────────────────────────────────────────
def test_rules_catch_language_and_filenames():
    text = "\n".join(
        [
            "# formerly used the old loader",
            "We switched to the new path",
            "See .claude/plans/foo-bar-baz for context",
            "regular code line",
        ]
    )
    kinds = {h["kind"] for h in rules.scan_text(text)}
    assert "migration-commentary" in kinds
    assert "past-tense" in kinds
    assert "plan-content" in kinds
    assert rules.scan_filename("scripts/migrate_users.py")
    assert rules.scan_filename("reports/2026-05-01-run.md")
    assert not rules.scan_filename("scripts/server.py")


def test_rules_hash_stable():
    assert rules.rules_hash() == rules.rules_hash()


def test_rules_phase_precision():
    # generic public roadmap/workflow headings must NOT fire
    assert not rules.scan_text("Phase 1: Provisioning")
    assert not rules.scan_text("<h3>Phase 2: Hardware Assembly</h3>")
    # internal rollout sub-phases SHOULD fire
    assert any(h["kind"] == "plan-content" for h in rules.scan_text("see Phase 6.B for NVFP4"))
    assert any(h["kind"] == "plan-content" for h in rules.scan_text("Phase 3-2 rework"))
    assert any(h["kind"] == "plan-content" for h in rules.scan_text("per the plan we deferred it"))


def test_rules_migration_precision():
    # ordinary mid-line English must NOT fire
    assert not rules.scan_text("Read a previously-persisted plan. Returns None if absent.")
    # comment opening with past-state narrative SHOULD fire
    assert any(
        h["kind"] == "migration-commentary" for h in rules.scan_text("// Previously verification only ran with a token")
    )
    # strong migration verbs SHOULD fire
    assert any(h["kind"] == "migration-commentary" for h in rules.scan_text("this was migrated from the old loader"))


def test_rules_we_did_anchored():
    assert not rules.scan_text("# Body is a real PPTX zip with the slide we added.")
    assert any(h["kind"] == "past-tense" for h in rules.scan_text("We switched to the new backend"))


def test_rules_professional_dimensions():
    # em-dash: any em-dash flagged
    assert any(h["kind"] == "em-dash" for h in rules.scan_text("the result — a clean repo"))
    # ai-speak: stock phrase + hype + opener + emoji
    assert any(h["kind"] == "ai-speak" for h in rules.scan_text("we delve into the seamless integration"))
    assert any(h["kind"] == "ai-speak" for h in rules.scan_text("a blazing-fast, revolutionary tool"))
    assert any(h["kind"] == "ai-speak" for h in rules.scan_text("# Here's how the loader works"))
    assert any(h["kind"] == "ai-speak" for h in rules.scan_text("ship it 🚀"))
    # transitional connective at line start
    assert any(h["kind"] == "transitional" for h in rules.scan_text("Furthermore, the cache is warm"))
    # ordinary prose must stay clean
    assert not rules.scan_text("The loader reads the config and returns a client.")


def test_rules_narration_comments():
    def fire(s):
        return any(h["rule_id"] == "noise-comment.narration" for h in rules.scan_text(s))

    # positive: full-line comments that narrate the next statement
    assert fire("    # Build the plaintext content")
    assert fire("        # Check if the process is still alive")
    assert fire("    # Create the profile")
    assert fire("// Check if process is still alive")
    assert fire("    // Fetch the remote manifest")
    assert fire("    # Try enabling and starting the systemd service")
    assert fire("    # Set proper permissions on the key file")
    # negative: substantive why-comments that happen to start with a verb
    assert not fire("    # Check ownership BEFORE mutating: TOCTOU window here")
    assert not fire("    # Build lazily because the import costs 2s")
    assert not fire("    # Run only on Linux; macOS lacks the sysfs mount")
    assert not fire("    # Retry: the BMC drops the first request after cold boot")
    assert not fire("    # Ensure the credential + TLS exist even on a first cold start")
    assert not fire("    // Mark disclosures as touched so the auto-open heuristic stops")
    assert not fire("    # Generate join token on leader (don't wait for the operation)")
    # negative: a line inside a wrapped comment block is explanation, not
    # narration - deleting just the matched first line would orphan the rest
    wrapped = "    # Copy talosconfig and inject CP endpoints, then\n    # rewrite the node list\nx = 1\n"
    assert not any(h["kind"] == "noise-comment" for h in rules.scan_text(wrapped))
    # negative: shapes that are not narration comments at all
    assert not fire("# Build the plaintext content")  # column-0 '#' = Markdown heading shape
    assert not fire("value = compute()  # Build the cache key")  # inline trailing comment
    assert not fire("    # Set of kinds that mean revise-this-file")  # noun use of a verb word
    assert not fire("    # ---- helpers ----")  # section banners are navigational, kept
    # too long to be narration (explanatory comments run long)
    assert not fire("    # Copy cached image to working image, keeping sparse extents intact for later boots")
    # ordinary prose must stay clean
    assert not rules.scan_text("Build artifacts are written to dist/ and uploaded.")


def test_rules_standards_house_conventions():
    assert any(h["kind"] == "standards" for h in rules.scan_text("git clone git@github.com:org/repo.git"))
    assert any(h["kind"] == "standards" for h in rules.scan_text("run docker compose up -d"))
    assert any(h["kind"] == "standards" for h in rules.scan_text("docker run --rm vllm"))
    assert any(h["kind"] == "standards" for h in rules.scan_text("pull the model with ollama pull qwen"))
    # the approved path must NOT fire
    assert not rules.scan_text("deploy with sddc k3s deploy")


def test_ai_classify_captures_failure_reasons():
    from sddc.commands.repo_audit import scan

    items = [("a.py", "aa"), ("b.py", "bb")]

    def boom(body, **kw):
        raise TimeoutError("slow")

    out, fails = scan._ai_classify(items, boom, "HDR")
    assert out == {}
    assert fails == {"a.py": "TimeoutError", "b.py": "TimeoutError"}

    _out, fails = scan._ai_classify(items, lambda b, **k: "", "HDR")
    assert all(v == "empty-response" for v in fails.values())

    _out, fails = scan._ai_classify(items, lambda b, **k: "not json at all", "HDR")
    assert all(v == "unparseable" for v in fails.values())

    def ok(body, **kw):
        files = [ln[len("### FILE: ") :] for ln in body.splitlines() if ln.startswith("### FILE: ")]
        return json.dumps([{"file_path": f, "classification": "keep", "recommended_action": "keep"} for f in files])

    out, fails = scan._ai_classify(items, ok, "HDR")
    assert set(out) == {"a.py", "b.py"}
    assert fails == {}


def test_ai_classify_accepts_bare_object_for_single_file():
    # A single-file batch makes the model drop the array wrapper and return a
    # bare {object}; the parser must accept it (this was the persistent
    # "unparseable" cohort for large, batch-alone files).
    from sddc.commands.repo_audit import scan

    items = [("big.py", "x" * 50)]

    def bare_object(body, **kw):
        return '{\n  "file_path": "big.py",\n  "class": "keep",\n  "reason": "core-logic"\n}'

    out, fails = scan._ai_classify(items, bare_object, "HDR")
    assert fails == {}
    assert out["big.py"]["class"] == "keep"
    assert scan._parse_array(bare_object("")) == [{"file_path": "big.py", "class": "keep", "reason": "core-logic"}]


def test_make_batches_caps_file_count():
    from sddc.commands.repo_audit import scan

    items = [(f"f{i}.py", "x") for i in range(20)]  # tiny: byte cap won't trigger
    batches = scan._make_batches(items)
    assert batches and all(len(b) <= scan._BATCH_MAX_FILES for b in batches)
    assert sum(len(b) for b in batches) == 20


def test_ai_classify_records_dropped():
    from sddc.commands.repo_audit import scan

    items = [("a.py", "aa"), ("b.py", "bb")]

    def drops_b(body, **kw):  # returns a valid array that omits b.py
        return json.dumps([{"file_path": "a.py", "classification": "keep", "recommended_action": "keep"}])

    out, fails = scan._ai_classify(items, drops_b, "HDR")
    assert "a.py" in out
    assert fails.get("b.py") == "dropped"


def test_rules_suppression():
    # blanket suppressions (no error code) must fire
    assert any(h["kind"] == "suppression" for h in rules.scan_text("x = frob()  # noqa"))
    assert any(h["kind"] == "suppression" for h in rules.scan_text("import cloudify  # type: ignore"))
    assert any(h["kind"] == "suppression" for h in rules.scan_text("/* eslint-disable */"))
    assert any(h["kind"] == "suppression" for h in rules.scan_text("// @ts-nocheck"))
    assert any(h["kind"] == "suppression" for h in rules.scan_text("subprocess.run(cmd)  # nosec"))
    assert any(h["kind"] == "suppression" for h in rules.scan_text("def _legacy():  # pragma: no cover"))
    # targeted suppressions WITH an error code are legitimate and must NOT fire
    assert not any(h["kind"] == "suppression" for h in rules.scan_text("x = frob()  # noqa: E501"))
    assert not any(h["kind"] == "suppression" for h in rules.scan_text("y = z  # type: ignore[arg-type]"))
    assert not any(h["kind"] == "suppression" for h in rules.scan_text("// eslint-disable-next-line no-console"))


def test_rules_software_version():
    # superseded versions of our stack must fire
    assert any(h["kind"] == "software-version" for h in rules.scan_text('requires-python = ">=3.10"'))
    assert any(h["kind"] == "software-version" for h in rules.scan_text("Programming Language :: Python :: 3.12"))
    assert any(h["kind"] == "software-version" for h in rules.scan_text("FROM python:3.11-slim"))
    assert any(h["kind"] == "software-version" for h in rules.scan_text("model: Qwen/Qwen2.5-32B"))
    assert any(h["kind"] == "software-version" for h in rules.scan_text("served Qwen3.5 last quarter"))
    # the current baseline must NOT fire
    assert not rules.scan_text('requires-python = ">=3.14"')
    assert not rules.scan_text("model: Qwen/Qwen3.6-35B-A3B-FP8")


def test_rules_debug_artifacts():
    assert any(h["kind"] == "debug-artifact" for h in rules.scan_text("# TODO: wire this up"))
    assert any(h["kind"] == "debug-artifact" for h in rules.scan_text("    console.log(state)"))
    assert any(h["kind"] == "debug-artifact" for h in rules.scan_text("    breakpoint()"))


def test_oversized_file_flagged(repo, monkeypatch):
    root, write = repo
    write("big.py", "\n".join(f"x{i} = {i}" for i in range(1200)) + "\n")
    write("small.py", "x = 1\n")
    _commit(root)
    monkeypatch.setattr(llm, "backend_available", lambda: False)
    scan.scan_repo(root, "demo", ai=False)
    recs = store.load("demo")
    big_kinds = {f.kind for f in recs["big.py"].findings}
    assert "oversized-file" in big_kinds
    assert all(f.kind != "oversized-file" for f in recs["small.py"].findings)
    over = report.oversized(list(recs.values()))
    assert over and over[0][0] == "big.py" and over[0][1] > store.MAX_FILE_LINES


def test_oversized_excludes_generated_and_data(repo, monkeypatch):
    root, write = repo
    big = "\n".join(f"x{i}" for i in range(1200)) + "\n"
    write("package-lock.json", big)  # generated lockfile -> skipped entirely
    write("data.json", big)  # data, not code -> not oversized
    write("big.py", big)  # hand-authored code -> oversized
    _commit(root)
    monkeypatch.setattr(llm, "backend_available", lambda: False)
    scan.scan_repo(root, "demo", ai=False)
    recs = store.load("demo")
    assert "package-lock.json" not in recs  # skipped by walk
    assert all(f.kind != "oversized-file" for f in recs.get("data.json", store.FileRecord("", "", 0, "", "")).findings)
    assert any(f.kind == "oversized-file" for f in recs["big.py"].findings)


def test_ceiling_offenders_flags_only_oversized_code(repo):
    """The enforcement gate's offender list: only hand-authored code over the
    ceiling, worst-first, with generated/data files excluded (no AI, no cache)."""
    root, write = repo
    big = "\n".join(f"x{i} = {i}" for i in range(1200)) + "\n"
    write("big.py", big)  # code over the ceiling -> flagged
    write("small.py", "x = 1\n")  # code under the ceiling -> clean
    write("package-lock.json", big)  # generated lockfile -> skipped by walk
    write("data.json", big)  # data, not code -> not a ceiling target
    _commit(root)
    over = ceiling.offenders(root)
    assert over == [("big.py", 1200)]


def test_ceiling_offenders_empty_when_under_limit(repo):
    """A repo with no oversized code yields an empty list (the gate passes)."""
    root, write = repo
    write("a.py", "y = 2\n")
    write("b.sh", "#!/bin/sh\necho hi\n")
    _commit(root)
    assert ceiling.offenders(root) == []


def _load_vendored_checker(tmp_path):
    """Load the standalone ceiling template that `vendor-ceiling` emits."""
    import importlib.util

    src = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "sddc"
        / "commands"
        / "repo_audit"
        / "templates"
        / "check_file_ceiling.py.tmpl"
    )
    dst = tmp_path / "vendored_checker.py"
    dst.write_text(src.read_text())
    spec = importlib.util.spec_from_file_location("vendored_checker", dst)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_vendored_checker_has_parity_with_ceiling(repo, tmp_path):
    """The standalone vendored checker must flag exactly what `ceiling` does
    (same classification + same line count) across code/data/generated langs."""
    root, write = repo
    big = "\n".join(f"x{i} = {i}" for i in range(1200)) + "\n"
    write("big.py", big)  # python code over -> flagged
    write("page.html", "\n".join(f"<div>{i}</div>" for i in range(1100)) + "\n")  # html over -> flagged
    write("small.py", "x = 1\n")  # under -> clean
    write("package-lock.json", big)  # generated lockfile -> skipped
    write("data.json", big)  # data, not code -> not a target
    _commit(root)
    mod = _load_vendored_checker(tmp_path)
    assert mod.offenders(root) == ceiling.offenders(root)
    assert mod.offenders(root) == [("big.py", 1200), ("page.html", 1100)]  # worst-first
    assert mod.main([str(root)]) == 1  # exits non-zero when offenders exist


def test_vendor_ceiling_writes_gate_files(repo):
    """`sddc repo audit vendor-ceiling` drops the checker + pytest into a repo."""
    from click.testing import CliRunner

    from sddc.commands.repo_audit.cli import audit

    root, write = repo
    write("a.py", "x = 1\n")
    _commit(root)
    result = CliRunner().invoke(audit, ["vendor-ceiling", str(root)])
    assert result.exit_code == 0, result.output
    checker = root / "tools" / "check_file_ceiling.py"
    test = root / "tests" / "test_file_ceiling.py"
    assert checker.exists() and test.exists()
    assert "MAX_FILE_LINES = 1000" in checker.read_text()


def test_doc_consistency_pass(repo, monkeypatch):
    root, write = repo
    write("pyproject.toml", '[project]\nname = "demo"\nversion = "1.2.3"\nscripts = {demo = "demo:main"}\n')
    write("README.md", "# Demo\nRun `demo serve` to start. Version 9.9.9.\n")
    _commit(root)

    captured = {}

    def fake_chat(prompt, **kw):
        captured["prompt"] = prompt
        return json.dumps([{"file": "README.md", "line": 2, "issue": "README says 9.9.9 but version is 1.2.3"}])

    monkeypatch.setattr(llm, "backend_available", lambda: True)
    monkeypatch.setattr(llm, "model_id", lambda: "test-model")
    monkeypatch.setattr(llm, "chat", fake_chat)
    scan.scan_repo(root, "demo", ai=True)
    # project facts (version 1.2.3, script name) were given to the model as ground truth
    assert "1.2.3" in captured["prompt"] and "demo" in captured["prompt"]
    recs = store.load("demo")
    assert any(f.kind == "doc-accuracy" for f in recs["README.md"].findings)


def test_is_detection_file():
    assert rules.is_detection_file("tests/test_repo_hygiene.py")
    assert rules.is_detection_file("src/sddc/commands/repo_audit/rules.py")
    assert rules.is_detection_file("src/redact.py")
    assert not rules.is_detection_file("src/server.py")


# ── dependency graph delete-safety ─────────────────────────────
def test_depgraph_detects_inbound_import(repo):
    root, write = repo
    write("pkg/__init__.py", "")
    write("pkg/helper.py", "def f():\n    return 1\n")
    write("pkg/main.py", "from pkg.helper import f\n")
    _commit(root)
    g = depgraph.RepoGraph(root)
    assert any(s.startswith("imported-by") for s in g.signals("pkg/helper.py"))
    assert depgraph.has_entrypoint(g.signals("pkg/helper.py"))


def test_depgraph_detects_docs_link(repo):
    root, write = repo
    write("scripts/tool.py", "print(1)\n")
    write("README.md", "Run scripts/tool.py to do the thing.\n")
    _commit(root)
    g = depgraph.RepoGraph(root)
    assert "docs-link" in g.signals("scripts/tool.py")


def test_depgraph_detects_subprocess_string_reference(repo):
    """A script invoked only by string/path literal (not import) is reachable.

    Guards the product-pane.py / synthesize-journey.sh class: import-based
    reachability is blind to ``exec python3 'deploy/product-pane.py'`` and
    ``bash synthesize-journey.sh``, which would wrongly delete-flag live code.
    """
    root, write = repo
    write("deploy/product-pane.py", "print('pane')\n")
    write("scripts/synthesize-journey.sh", "#!/bin/sh\necho hi\n")
    # neither is imported — both are referenced only as string literals
    write(
        "loop.py",
        'PANE = "deploy" + "/" + "product-pane.py"\nCMD = "bash synthesize-journey.sh --rebuild"\n',
    )
    _commit(root)
    g = depgraph.RepoGraph(root)
    assert "source-ref" in g.signals("deploy/product-pane.py")
    assert "source-ref" in g.signals("scripts/synthesize-journey.sh")
    assert depgraph.has_entrypoint(g.signals("deploy/product-pane.py"))
    # a genuinely-unreferenced file stays signal-free (still delete-eligible)
    write("orphan_oneoff.py", "print('dead')\n")
    _commit(root)
    g2 = depgraph.RepoGraph(root)
    assert "source-ref" not in g2.signals("orphan_oneoff.py")


# ── redaction / outbound policy ────────────────────────────────
def test_normalize_line_replaces_specifics():
    out = redact.normalize_line("see .claude/plans/x on 2026-05-01 at /home/bob/notes")
    assert "<PLAN_PATH>" in out and "<DATE>" in out and "<HOME>" in out
    assert "2026-05-01" not in out


def test_has_block_secret_detects_token():
    assert redact.has_block_secret("ghp_" + "A" * 40)
    assert not redact.has_block_secret("a perfectly ordinary sentence")


def test_redact_citation_line_scrubs_operator_identity_preserving_indent():
    # A cited detection-rule line that quotes the very hostname it guards.
    line = "    regex: '\\b(promaxgb10|gb10-deadbeef)\\b'  # operator host"
    out = redact.redact_citation_line(line)
    assert "promaxgb10" not in out
    assert "gb10-deadbeef" not in out
    assert "<HOST>" in out
    assert out.startswith("    "), "indentation must be preserved (not stripped)"
    # home paths + emails too
    out2 = redact.redact_citation_line("path /home/bob/x mail bob@example.com")
    assert "<HOME>" in out2 and "<EMAIL>" in out2


def test_clean_payload_normalizes_and_blocks_secret():
    rec = FileRecord(
        path="a.md",
        sha256="s",
        size=1,
        lang="markdown",
        scanned_at="t",
        recommendation=Recommendation("clean", 0.7, "lang"),
        findings=[
            Finding(
                "plan-content", 1, "plan-content.claude-path", "regex", "warn", text="see .claude/plans/foo-bar-baz"
            )
        ],
    )
    payload = redact.build_clean_payload(rec)
    assert payload["findings"][0]["rendered"] == "see <PLAN_PATH>"
    secret_rec = FileRecord(
        path="a.md",
        sha256="s",
        size=1,
        lang="markdown",
        scanned_at="t",
        recommendation=Recommendation("clean", 0.7, "lang"),
        findings=[Finding("migration-commentary", 1, "x", "regex", "warn", text="token ghp_" + "B" * 40)],
    )
    with pytest.raises(redact.RedactionError):
        redact.build_clean_payload(secret_rec)


# ── scan orchestration ─────────────────────────────────────────
def test_scan_regex_only_when_backend_down(repo, monkeypatch):
    root, write = repo
    write("scripts/migrate_old.py", "# formerly the migration step\nprint(1)\n")
    write("keep.py", "print('ok')\n")
    _commit(root)
    monkeypatch.setattr(llm, "backend_available", lambda: False)
    summary = scan.scan_repo(root, "demo", ai=True)
    assert summary["backend_up"] is False
    assert summary["ai_pending"] >= 1
    recs = store.load("demo")
    # regex still flagged the filename + migration comment
    assert recs["scripts/migrate_old.py"].findings
    # committed file carries no prose
    assert "formerly" not in store.committed_path("demo").read_text()


def test_scan_ai_marks_delete_but_reachable_keeps(repo, monkeypatch):
    root, write = repo
    write("pkg/__init__.py", "")
    write("pkg/dead.py", "def g():\n    return 2\n")
    write("pkg/live.py", "def h():\n    return 3\n")
    write("pkg/user.py", "from pkg.live import h\n")
    _commit(root)

    def fake_chat(prompt, **kw):
        return json.dumps(
            [
                {
                    "file_path": "pkg/dead.py",
                    "classification": "dead",
                    "obsolete": True,
                    "findings": [],
                    "recommended_action": "delete",
                    "confidence": 0.95,
                    "reason_code": "unused",
                    "rationale": "nothing imports it",
                },
                {
                    "file_path": "pkg/live.py",
                    "classification": "dead",
                    "obsolete": True,
                    "findings": [],
                    "recommended_action": "delete",
                    "confidence": 0.95,
                    "reason_code": "unused",
                    "rationale": "looks unused",
                },
                {
                    "file_path": "pkg/user.py",
                    "classification": "keep",
                    "obsolete": False,
                    "findings": [],
                    "recommended_action": "keep",
                    "confidence": 0.9,
                    "reason_code": "",
                    "rationale": "",
                },
                {
                    "file_path": "pkg/__init__.py",
                    "classification": "keep",
                    "obsolete": False,
                    "findings": [],
                    "recommended_action": "keep",
                    "confidence": 0.9,
                    "reason_code": "",
                    "rationale": "",
                },
            ]
        )

    monkeypatch.setattr(llm, "backend_available", lambda: True)
    monkeypatch.setattr(llm, "model_id", lambda: "test-model")
    monkeypatch.setattr(llm, "chat", fake_chat)
    scan.scan_repo(root, "demo", ai=True)
    recs = store.load("demo")
    # dead.py is unreachable → delete; live.py is imported → downgraded to keep
    assert recs["pkg/dead.py"].recommendation.action == "delete"
    assert recs["pkg/live.py"].recommendation.action == "keep"
    assert "imported-by:1" in "".join(recs["pkg/live.py"].entrypoint_signals)


def test_scan_cache_reuse_skips_unchanged(repo, monkeypatch):
    root, write = repo
    write("a.py", "print(1)\n")
    _commit(root)
    calls = {"n": 0}

    def fake_chat(prompt, **kw):
        calls["n"] += 1
        return json.dumps(
            [
                {
                    "file_path": "a.py",
                    "classification": "keep",
                    "obsolete": False,
                    "language_findings": [],
                    "recommended_action": "keep",
                    "confidence": 0.9,
                    "reason_code": "",
                    "rationale": "",
                }
            ]
        )

    monkeypatch.setattr(llm, "backend_available", lambda: True)
    monkeypatch.setattr(llm, "model_id", lambda: "test-model")
    monkeypatch.setattr(llm, "chat", fake_chat)
    scan.scan_repo(root, "demo", ai=True)
    first = calls["n"]
    scan.scan_repo(root, "demo", ai=True)  # unchanged → should reuse, no new AI call
    assert calls["n"] == first


# ── codex payload safety ───────────────────────────────────────
def test_preflight_flags_tracked_audit_cache():
    from sddc.commands.repo_preflight import _tracked_audit_cache

    files = ["src/app.py", ".repo-audit/demo.jsonl", ".repo-audit/demo.sweep.json", "README.md"]
    flagged = _tracked_audit_cache(files)
    assert flagged == [".repo-audit/demo.jsonl", ".repo-audit/demo.sweep.json"]
    assert _tracked_audit_cache(["src/app.py", "README.md"]) == []


def test_validate_record_sends_no_raw_text(monkeypatch):
    captured = {}

    def fake_run(prompt, model=None):
        captured["prompt"] = prompt
        return json.dumps({"agree": True, "reason_code": "ok", "reason": "fine"})

    monkeypatch.setattr(codex, "_run_codex", fake_run)
    rec = FileRecord(
        path="a.md",
        sha256="s",
        size=1,
        lang="markdown",
        scanned_at="t",
        recommendation=Recommendation("clean", 0.8, "lang"),
        findings=[
            Finding(
                "plan-content", 1, "plan-content.claude-path", "regex", "warn", text="see .claude/plans/foo-bar-baz"
            )
        ],
    )
    verdict = codex.validate_record(rec)
    assert verdict.agree is True
    assert ".claude/plans/foo-bar-baz" not in captured["prompt"]
    assert "<PLAN_PATH>" in captured["prompt"]


# Backend resolution, credential binding, TLS and redirect handling all live in
# tests/test_repo_audit_llm.py.


# --- prose-hygiene gate: dashes / decorative-emoji / AI-speak ----------------


def _prose_tmpl() -> Path:
    from sddc.commands.repo_audit import cli as _cli

    return _cli._TEMPLATES / "check_prose_hygiene.py.tmpl"


def test_prose_gate_flags_dashes_aispeak_decorative_emoji_not_functional(repo):
    """The gate flags dashes, AI-speak, and emoji in comments/docs -- but NOT
    functional emoji in UI markup (which would break the product if stripped)."""
    root, write = repo
    write("notes.md", "Phase one — done. \U0001f680 Dive into the docs.\n")  # dash + emoji + ai-speak
    write("ui.astro", '<button aria-label="menu">☰</button>\n')  # functional UI emoji -> allowed
    write("code.py", "x = 1  # leverage the cache – fast path\n")  # dash + ai-speak in comment
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    proc = subprocess.run([sys.executable, str(_prose_tmpl()), str(root)], capture_output=True, text=True, check=False)
    assert proc.returncode == 1
    out = proc.stdout + proc.stderr
    assert "notes.md" in out and "code.py" in out
    assert "ui.astro" not in out  # functional UI emoji must not be flagged


def test_prose_gate_fix_repairs_dashes_keeps_functional_emoji(repo):
    root, write = repo
    write("notes.md", "a — b and \U0001f680 here\n")  # dash + decorative emoji
    write("ui.astro", "<span>☰ menu</span>\n")  # functional emoji stays
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    proc = subprocess.run(
        [sys.executable, str(_prose_tmpl()), "--fix", str(root)], capture_output=True, text=True, check=False
    )
    notes = (root / "notes.md").read_text()
    assert "—" not in notes and "\U0001f680" not in notes and "a - b" in notes
    assert "☰" in (root / "ui.astro").read_text()  # functional emoji preserved


def test_prose_gate_allow_marker_skips_file(repo):
    root, write = repo
    write("detector.py", "# prose-hygiene: allow\nDASH = '—'\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    proc = subprocess.run([sys.executable, str(_prose_tmpl()), str(root)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0


def test_prose_gate_fix_keeps_spacing_on_lines_without_emoji(repo):
    """--fix must not collapse intentional spacing (markdown table padding) on
    lines where no emoji was removed; the collapse exists only to close the gap
    an emoji removal leaves behind."""
    root, write = repo
    padded = "| name  | value   |\n|-------|---------|\n| a — b |   42    |\n"
    write("table.md", padded)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    subprocess.run(
        [sys.executable, str(_prose_tmpl()), "--fix", str(root)], capture_output=True, text=True, check=False
    )
    fixed = (root / "table.md").read_text()
    assert "| a - b |   42    |" in fixed  # dash repaired, padding intact
    assert "| name  | value   |" in fixed  # untouched line keeps its spacing


def test_vendored_ceiling_fails_closed_on_git_error(tmp_path):
    """A gate that cannot enumerate tracked files must exit nonzero, not pass."""
    mod = _load_vendored_checker(tmp_path)
    notarepo = tmp_path / "notarepo"
    notarepo.mkdir()
    with pytest.raises(SystemExit) as exc:
        mod.offenders(notarepo)
    assert exc.value.code == 1


def test_prose_gate_fails_closed_on_git_error(tmp_path):
    """The prose gate must exit nonzero when git ls-files fails, like the
    ceiling gate: an unenumerable tree is never a pass."""
    notarepo = tmp_path / "notarepo"
    notarepo.mkdir()
    proc = subprocess.run(
        [sys.executable, str(_prose_tmpl()), str(notarepo)], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 1
    assert "ls-files failed" in (proc.stdout + proc.stderr)


# --- LLM-cliche detectors (adapted from Simon Willison's llm-cliche-highlighter) -


def test_rules_llm_cliches():
    """Corpus adapted from the upstream pattern tests. Item-count checks are
    dropped (we emit findings, not counts); every 2-item no-chain row is a
    negative under our 3-or-more tuning (2-item chains occur in real prose)."""
    cases = [
        ("ai-speak.no-chain", "No sign-ups, no downloads, no hassle \u2014 just paste and go.", True),
        ("ai-speak.no-chain", "The plan has no hidden fees and no long-term contracts.", False),
        ("ai-speak.no-chain", "No fluff, no filler, no jargon, no corporate buzzwords.", True),
        ("ai-speak.no-chain", "There is no catch here, honestly.", False),
        ("ai-speak.no-chain", "It ships with no bells and whistles, no fluff.", False),
        ("ai-speak.no-chain", "No, no, I insist.", False),
        ("ai-speak.no-chain", "no no no", False),
        ("ai-speak.no-chain", "with no list patterns at all, so nothing lights up.", False),
        ("ai-speak.no-chain", "NO FEES, NO CONTRACTS, NO SURPRISES", True),
        ("ai-speak.no-chain", "no fluff; no filler", False),
        ("ai-speak.no-chain", "no time, no money, no way to say no thanks", True),
        ("ai-speak.no-chain", "no-code, no-fuss setup", False),
        ("ai-speak.no-chain", "I know nothing, notice nothing.", False),
        ("ai-speak.no-chain", "No fluff, no filler.\nNo ads here.", False),
        ("ai-speak.whole-point", "That's the whole point.", True),
        ("ai-speak.whole-point", "This is the whole game, really.", True),
        ("ai-speak.whole-point", "That was the whole pitch.", True),
        ("ai-speak.whole-point", "The whole team showed up.", False),
        ("ai-speak.did-not-chain", "Did not flinch, did not blink, did not apologize.", True),
        ("ai-speak.did-not-chain", "He didn't call and didn't write.", True),
        ("ai-speak.did-not-chain", "She did not go.", False),
        ("ai-speak.did-not-chain", "Did not know why, did not care.", True),
        ("ai-speak.dont-verb-it", "Don't call it a comeback. Call it a return.", True),
        ("ai-speak.dont-verb-it", "Do not think of it as a burden. Think of it as fuel.", True),
        ("ai-speak.dont-verb-it", "Don't fear it. Name it.", False),
        ("ai-speak.dont-verb-it", 'Don\u2019t call it "luck." Call it preparation.', True),
        ("ai-speak.dont-verb-it", "Don't just read it \u2014 read it aloud.", True),
        ("ai-speak.dont-verb-it", "Don't overthink it.", False),
        ("ai-speak.sit-with", "Sit with that for a moment.", True),
        ("ai-speak.sit-with", "Just sit with it.", True),
        ("ai-speak.sit-with", "She was sitting with the discomfort.", True),
        ("ai-speak.sit-with", "Come sit with us at lunch.", False),
        ("ai-speak.already-know", "You already know the answer.", True),
        ("ai-speak.already-know", "Deep down, you already know.", True),
        ("ai-speak.already-know", "If you already know Python, skip ahead.", False),
        ("ai-speak.already-know", "You already know what to do.", True),
        ("ai-speak.already-know", "Part of you already knows it.", True),
        ("ai-speak.is-the-entire", "Consistency is the entire game.", True),
        ("ai-speak.is-the-entire", "That's the entire business model.", True),
        ("ai-speak.is-the-entire", "He toured the entire factory.", False),
        ("ai-speak.the-entire-is", "The entire point is that nobody reads.", True),
        ("ai-speak.the-entire-is", "The entire business model is built on churn.", True),
        ("ai-speak.the-entire-is", "The entire point of the exercise is repetition.", True),
        ("ai-speak.the-entire-is", "He ate the entire pizza.", False),
        ("ai-speak.the-entire-is", "The entire team was exhausted.", True),
        ("ai-speak.the-entire-is", "The entire history of the modern industrial world economy is complex.", False),
        ("ai-speak.is-real", "The improvement is real, and it's not subtle.", True),
        ("ai-speak.is-real", "This is the real work, and it never ends.", True),
        ("ai-speak.is-real", "The demand is real and growing.", True),
        ("ai-speak.is-real", "He is a real estate agent and it shows.", False),
        ("ai-speak.is-real", "Is it real? And does it matter?", False),
        ("ai-speak.is-real", "The painting is real, but stolen.", False),
        ("ai-speak.punchline", "The punchline is that nobody laughed.", True),
        ("ai-speak.punchline", "The punchline: nothing changed.", True),
        ("ai-speak.punchline", "And the punchline? You knew.", True),
        ("ai-speak.punchline", "He forgot the punchline entirely.", False),
        ("ai-speak.worth-naming", "That loss is real and it's worth naming.", True),
        ("ai-speak.worth-naming", "It\u2019s worth naming that this hurts.", True),
        ("ai-speak.worth-naming", "The grief here is worth naming.", True),
        ("ai-speak.worth-naming", "That anger feels worth naming out loud.", True),
        ("ai-speak.worth-naming", "Worth naming: nobody asked for this.", True),
        ("ai-speak.worth-naming", "It's not worth naming names here.", False),
        ("ai-speak.worth-naming", "They spent the meeting naming the new mascot.", False),
        ("ai-speak.worth-naming", "The naming convention is worth documenting.", False),
    ]
    for rule_id, text, expected in cases:
        hit = any(h["rule_id"] == rule_id for h in rules.scan_text(text))
        assert hit is expected, (rule_id, text, expected)


def test_prose_gate_llm_cliches(repo, tmp_path):
    """A gate-tier cliche fails the vendored gate (labelled ai-speak); an
    audit-tier-only line must not gate (that tier is central-only)."""
    root, write = repo
    write("gate.md", "No fluff, no filler, no jargon.\nThat's the whole point.\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    proc = subprocess.run([sys.executable, str(_prose_tmpl()), str(root)], capture_output=True, text=True, check=False)
    assert proc.returncode == 1
    assert "ai-speak" in (proc.stdout + proc.stderr)

    audit = tmp_path / "auditonly"
    audit.mkdir()
    _git(audit, "init", "-q")
    (audit / "note.md").write_text("Consistency is the entire game.\n")
    _git(audit, "add", "-A")
    _git(audit, "commit", "-qm", "x")
    proc2 = subprocess.run(
        [sys.executable, str(_prose_tmpl()), str(audit)], capture_output=True, text=True, check=False
    )
    assert proc2.returncode == 0


def test_cliche_block_parity():
    """The vendored template's GATE block is byte-identical to the central
    manifest's gate tier; the audit tier stays central-only."""
    from sddc.commands.repo_audit import cli as _cli

    tmpl_text = (_cli._TEMPLATES / "check_prose_hygiene.py.tmpl").read_text()
    lines = tmpl_text.splitlines()
    start = next(i for i, ln in enumerate(lines) if "# -- llm-cliche block start" in ln)
    end = next(i for i, ln in enumerate(lines) if "# -- llm-cliche block end --" in ln)
    ns: dict = {"re": re}
    # Running the block is the assertion: it proves the vendored template's own
    # regexes compile to the same set as the manifest, which reading the text
    # cannot show. The source is a marker-delimited slice of a file tracked in
    # this repo, not input.
    exec("\n".join(lines[start + 1 : end]), ns)  # noqa: S102 - repo-owned template text, this is the parity check

    tmpl_set = {(p.pattern, p.flags) for p in ns["_CLICHE_RES"]}
    gate = [e for e in rules._LLM_CLICHE_RULES if e[3] == "gate"]
    audit = [e for e in rules._LLM_CLICHE_RULES if e[3] == "audit"]
    manifest_set = {
        (re.compile(pat, flags).pattern, re.compile(pat, flags).flags) for _id, pat, flags, _tier, _desc in gate
    }
    assert tmpl_set == manifest_set
    assert len(gate) == 8
    assert len(audit) == 3
    assert len(ns["_CLICHE_RES"]) == 8

    ids = [r.id for r in rules._CONTENT_RULES]
    for entry in rules._LLM_CLICHE_RULES:
        assert ids.count(entry[0]) == 1

    after_block = tmpl_text[tmpl_text.index("# -- llm-cliche block end --") :]
    assert "_AISPEAK_RES += _CLICHE_RES" in after_block


def test_rules_narration_why_markers_exempt_rationale():
    """Rationale comments with so-it / regardless / yet markers must not fire
    (shapes found during the org-wide sweep); bare narration still does."""
    keeps = [
        "    # Generate options regardless of whether user exists (anti-enumeration)",
        "    # Store challenge with pending email/name (no admin_users row yet)",
        "    # Create session ID upfront so it can be included in the atomic batch",
        "    # Make sudo passwordless for this user (bootstrap convenience)",
        "    # Split placement - each node runs its env_group's tunnel",
        "    # Validate untrusted inputs at the boundary.",
    ]
    for line in keeps:
        assert not [h for h in rules.scan_text(line) if h["kind"] == "noise-comment"], line
    fired = rules.scan_text("    # Build the payload")
    assert any(h["kind"] == "noise-comment" for h in fired)
