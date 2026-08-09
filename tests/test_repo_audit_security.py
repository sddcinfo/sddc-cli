"""Tests for the local security tier (`sddc repo audit security`).

All subprocess / git interaction is mocked - these cover the parsing, the
status model, the fail-closed gate, and regression-vs-baseline logic.
"""

from __future__ import annotations

from pathlib import Path

from sddc.commands.repo_audit import cli
from sddc.commands.repo_audit.security import baseline, model, report, scanners
from sddc.commands.repo_audit.security.model import EngineResult, SecurityFinding, SecurityReport, meets

# ── severity lattice + identity ────────────────────────────────


def test_meets_lattice() -> None:
    assert meets("critical", "high")
    assert meets("high", "high")
    assert not meets("medium", "high")
    assert not meets("low", "high")
    assert meets("medium", "medium")


def test_finding_identity_excludes_line() -> None:
    a = SecurityFinding("sast", "ruff", "S608", "high", path="src/x.py", line=10)
    b = SecurityFinding("sast", "ruff", "S608", "high", path="src/x.py", line=99)
    assert a.identity() == b.identity()  # line shift must not change identity
    c = SecurityFinding("dep", "npm", "GHSA-xxx", "high", package="devalue")
    assert c.identity() == "dep|npm|devalue|GHSA-xxx"


# ── parsers ────────────────────────────────────────────────────


def test_parse_npm_normalizes_moderate() -> None:
    data = {
        "vulnerabilities": {
            "devalue": {
                "severity": "high",
                "range": "5.6.3 - 5.8.0",
                "via": [
                    {
                        "name": "devalue",
                        "url": "https://github.com/advisories/GHSA-77vg",
                        "severity": "high",
                        "title": "DoS",
                    }
                ],
            },
            "postcss": {
                "severity": "moderate",
                "range": "<8.5.10",
                "via": [
                    {
                        "name": "postcss",
                        "url": "https://github.com/advisories/GHSA-qx2v",
                        "severity": "moderate",
                        "title": "XSS",
                    }
                ],
            },
        }
    }
    out = scanners._parse_npm(data, ".")
    sev = {f.package: f.severity for f in out}
    assert sev["devalue"] == "high"
    assert sev["postcss"] == "medium"  # moderate normalized


def test_parse_pnpm() -> None:
    data = {
        "advisories": {
            "1": {"github_advisory_id": "GHSA-abc", "severity": "moderate", "module_name": "foo", "title": "t"}
        }
    }
    out = scanners._parse_pnpm(data, "journey-web")
    assert out[0].package == "foo"
    assert out[0].severity == "medium"
    assert out[0].engine == "pnpm"


# ── root discovery (git-tracked only) ──────────────────────────


def test_python_source_resolution_order(monkeypatch) -> None:
    files = ["pyproject.toml", "requirements.lock", "uv.lock"]
    monkeypatch.setattr(scanners.walk, "tracked_files", lambda root: files)
    assert scanners.python_source(Path("/x")) == ("requirements.lock", "requirements.lock")
    files.remove("requirements.lock")
    assert scanners.python_source(Path("/x")) == ("uv.lock", "uv.lock")
    monkeypatch.setattr(scanners.walk, "tracked_files", lambda root: ["pyproject.toml"])
    assert scanners.python_source(Path("/x")) == ("pyproject.toml", "pyproject.toml")
    monkeypatch.setattr(scanners.walk, "tracked_files", lambda root: ["README.md"])
    assert scanners.python_source(Path("/x")) is None


def test_js_roots_excludes_worktrees_and_nodemodules(monkeypatch) -> None:
    tracked = [
        "package-lock.json",
        "overlay/package-lock.json",
        "journey-web/pnpm-lock.yaml",
        ".claude/worktrees/x/journey-web/pnpm-lock.yaml",  # must be pruned
        "node_modules/foo/package-lock.json",  # must be pruned
    ]
    monkeypatch.setattr(scanners.walk, "tracked_files", lambda root: tracked)
    roots = scanners.js_roots(Path("/x"))
    rels = {r for _, r in roots}
    assert "." in rels and "overlay" in rels and "journey-web" in rels
    assert not any(".claude" in r or "node_modules" in r for r in rels)


# ── fail-closed gate + regression baseline ─────────────────────


def _report(*engines: EngineResult) -> SecurityReport:
    return SecurityReport(repo="r", scanned_at="t", engines=list(engines))


def test_gate_fails_closed_on_unavailable_engine() -> None:
    rep = _report(EngineResult("semgrep", "unavailable", detail="not obtainable"))
    g = report.gate(rep, baseline=set(), threshold="high")
    assert not g.passed
    assert g.control_failures and g.host_not_provisioned


def test_gate_not_applicable_does_not_fail() -> None:
    rep = _report(EngineResult("npm", "not_applicable"), EngineResult("ruff", "ran", []))
    g = report.gate(rep, baseline=set(), threshold="high")
    assert g.passed


def test_gate_blocks_new_high_but_not_baseline() -> None:
    known = SecurityFinding("dep", "npm", "GHSA-old", "high", package="ws")
    fresh = SecurityFinding("dep", "npm", "GHSA-new", "high", package="devalue")
    rep = _report(EngineResult("npm", "ran", [known, fresh]))
    base = {known.identity()}
    g = report.gate(rep, base, "high")
    assert not g.passed
    assert [f.identifier for f in g.blocking] == ["GHSA-new"]
    # accept both → passes
    g2 = report.gate(rep, {known.identity(), fresh.identity()}, "high")
    assert g2.passed


def test_gate_threshold_respected() -> None:
    med = SecurityFinding("dep", "npm", "GHSA-m", "medium", package="postcss")
    rep = _report(EngineResult("npm", "ran", [med]))
    assert report.gate(rep, set(), "high").passed  # medium < high → no block
    assert not report.gate(rep, set(), "medium").passed


# ── baseline persistence ───────────────────────────────────────


def test_baseline_roundtrip(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path))
    findings = [
        SecurityFinding("dep", "npm", "GHSA-1", "high", package="a"),
        SecurityFinding("sast", "ruff", "S608", "high", path="x.py", line=3),
    ]
    saved = baseline.save_baseline("demo", findings, "t")
    assert baseline.load_baseline("demo") == saved
    extra = SecurityFinding("dep", "npm", "GHSA-2", "high", package="b")
    fresh = baseline.new_findings(findings + [extra], saved)
    assert [f.identifier for f in fresh] == ["GHSA-2"]


def test_gate_against_persisted_baseline_blocks_only_new(monkeypatch, tmp_path) -> None:
    """Integration of the FULL release-gate wiring: a finding is planted, a
    baseline is written to a real file, then re-loaded from disk and fed to the
    gate. Prior tests cover gate logic and baseline persistence separately; this
    pins that publish's actual path (save -> disk -> load_baseline -> gate) blocks
    a NEW high and allows a baselined one. (A real-scanner e2e is intentionally
    not used: it would depend on external advisory DBs and be flaky.)"""
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path))
    known = SecurityFinding("dep", "npm", "GHSA-known", "high", package="ws")
    fresh = SecurityFinding("dep", "npm", "GHSA-fresh", "high", package="devalue")
    rep = _report(EngineResult("npm", "ran", [known, fresh]))

    # Baseline accepts ONLY the known finding; persisted to a real file.
    baseline.save_baseline("demo", [known], "t")
    blocked = report.gate(rep, baseline.load_baseline("demo"), "high")
    assert not blocked.passed
    assert [f.identifier for f in blocked.blocking] == ["GHSA-fresh"]

    # Accept both, re-persist, re-load: the gate now passes.
    baseline.save_baseline("demo", [known, fresh], "t")
    assert report.gate(rep, baseline.load_baseline("demo"), "high").passed


# ── stale baseline detection + prune ───────────────────────────


def test_derive_stale_flags_baseline_identity_no_live_finding_matches() -> None:
    live = SecurityFinding("dep", "pip-audit", "CVE-live", "high", package="torch")
    rep = _report(EngineResult("pip-audit", "ran", [live]))
    base = {live.identity(), "dep|pip-audit|urllib3|CVE-gone", "sast|ruff|S105|deleted.py"}
    stale = report.derive_stale(rep, base)
    assert stale == ["dep|pip-audit|urllib3|CVE-gone", "sast|ruff|S105|deleted.py"]


def test_derive_stale_skipped_on_control_failure() -> None:
    # An unavailable engine yields zero findings for its category; every baseline
    # identity would look falsely stale, so derive_stale must return nothing.
    rep = _report(EngineResult("semgrep", "unavailable", detail="not obtainable"))
    assert report.derive_stale(rep, {"sast|semgrep|taint|app.py"}) == []


def test_gate_surfaces_stale_without_failing() -> None:
    live = SecurityFinding("dep", "npm", "GHSA-live", "high", package="ws")
    rep = _report(EngineResult("npm", "ran", [live]))
    base = {live.identity(), "dep|npm|left-pad|GHSA-gone"}
    g = report.gate(rep, base, "high")
    assert g.passed  # a stale suppression is not a regression
    assert g.stale == ["dep|npm|left-pad|GHSA-gone"]


def test_prune_stale_drops_only_unmatched_keeps_rest(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path))
    live = SecurityFinding("dep", "npm", "GHSA-live", "high", package="ws")
    baseline.save_baseline("demo", [live, SecurityFinding("dep", "npm", "GHSA-gone", "high", package="x")], "t")
    rep = _report(EngineResult("npm", "ran", [live]))  # GHSA-gone no longer fires
    g = report.gate(rep, baseline.load_baseline("demo"), "high")
    assert len(g.stale) == 1
    kept = baseline.prune_stale("demo", set(g.stale), "t2")
    assert kept == {live.identity()}
    assert baseline.load_baseline("demo") == {live.identity()}


def test_prune_stale_never_accepts_a_new_finding(monkeypatch, tmp_path) -> None:
    # Unlike save_baseline, prune only subtracts: a NEW (non-baseline) live
    # finding must stay out of the baseline after a prune.
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path))
    known = SecurityFinding("dep", "npm", "GHSA-known", "high", package="ws")
    baseline.save_baseline("demo", [known], "t")
    fresh = SecurityFinding("dep", "npm", "GHSA-fresh", "high", package="y")
    rep = _report(EngineResult("npm", "ran", [known, fresh]))
    g = report.gate(rep, baseline.load_baseline("demo"), "high")
    assert g.stale == []  # nothing stale: known still fires
    baseline.prune_stale("demo", set(g.stale), "t2")
    assert baseline.load_baseline("demo") == {known.identity()}  # fresh NOT added


# ── F4: canonical repo-name keying ─────────────────────────────


def test_canonical_repo_name_maps_hyphenated_to_public_slug() -> None:
    from sddc.commands.repo_audit.security.naming import canonical_repo_name

    assert canonical_repo_name("auto-sre") == "autosre"
    assert canonical_repo_name("ppt-craft") == "pptcraft"
    assert canonical_repo_name("autosre") == "autosre"  # identity
    assert canonical_repo_name("meetingscribe") == "meetingscribe"


def test_baseline_resolves_same_file_for_local_and_public_name(monkeypatch, tmp_path) -> None:
    # A source-side scan ("auto-sre") and the publish gate ("autosre") must hit
    # one baseline file, or the gate sees an empty baseline.
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path))
    assert baseline.baseline_path("auto-sre") == baseline.baseline_path("autosre")
    findings = [SecurityFinding("sast", "ruff", "S608", "high", path="x.py", line=3)]
    baseline.save_baseline("auto-sre", findings, "t")  # save by local name
    assert baseline.load_baseline("autosre") == {findings[0].identity()}  # load by slug


def test_migrate_legacy_names_unions_dual_baselines(monkeypatch, tmp_path) -> None:
    import json as _json

    from sddc.commands.repo_audit.security import naming

    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path))
    cdir = Path(tmp_path) / ".repo-audit"
    cdir.mkdir(parents=True)
    # Both filename variants exist (legacy from a prior un-flagged run, plus a
    # canonical from a later --name run) with DIFFERENT accepted identities.
    (cdir / "auto-sre.security.baseline.json").write_text(
        _json.dumps({"repo": "auto-sre", "accepted_at": "2026-06-01", "identities": ["id-legacy"]})
    )
    (cdir / "autosre.security.baseline.json").write_text(
        _json.dumps({"repo": "autosre", "accepted_at": "2026-06-04", "identities": ["id-canon"]})
    )
    (cdir / "auto-sre.security.json").write_text("{}")  # stale cache
    actions = naming.migrate_legacy_names(cdir)
    merged = _json.loads((cdir / "autosre.security.baseline.json").read_text())
    assert sorted(merged["identities"]) == ["id-canon", "id-legacy"]  # union, none lost
    assert merged["accepted_at"] == "2026-06-04"  # newest metadata
    assert not (cdir / "auto-sre.security.baseline.json").exists()  # legacy gone
    assert not (cdir / "auto-sre.security.json").exists()  # stale cache dropped
    assert any("auto-sre -> autosre" in a for a in actions)


# ── F5: accept-baseline is fail-closed ─────────────────────────


def test_accept_baseline_refuses_on_engine_control_failure(monkeypatch, tmp_path) -> None:
    from click.testing import CliRunner

    from sddc.commands.repo_audit import cli as audit_cli

    # A scan where semgrep could not run - accepting it would silently shrink the
    # baseline from a partial scan, so --accept-baseline must refuse and not save.
    rep = _report(
        EngineResult("semgrep", "unavailable", detail="not obtainable"),
        EngineResult("ruff", "ran", []),
    )
    monkeypatch.setattr(audit_cli, "_resolve", lambda p, jm: (tmp_path, "demo"))
    monkeypatch.setattr(audit_cli, "_run_one_security", lambda *a, **k: rep)
    saved: list = []
    monkeypatch.setattr(audit_cli.security_mod.baseline, "save_baseline", lambda *a, **k: saved.append(a))

    result = CliRunner().invoke(audit_cli.audit, ["security", str(tmp_path), "--accept-baseline"])
    assert result.exit_code != 0
    assert "engine control failure" in result.output
    assert saved == []  # never wrote a partial baseline


# ── ruff severity mapping ──────────────────────────────────────


def test_ruff_severity_map() -> None:
    assert scanners._RUFF_SEVERITY["S608"] == "high"  # SQL injection
    assert scanners._RUFF_SEVERITY.get("S999", "medium") == "medium"  # default
    assert "S101" in scanners._RUFF_IGNORE  # assert-noise is dropped, not mapped


# ── semgrep engine (Phase 2: vendored offline rules) ───────────


def test_semgrep_rules_vendored_and_required() -> None:
    # The rule dir ships with the package and contains valid *.yaml, so the
    # engine flips from not_applicable to a required SAST control.
    assert scanners._SEMGREP_RULES.is_dir()
    assert any(scanners._SEMGREP_RULES.glob("*.yaml"))
    assert scanners.semgrep_required() is True


def test_semgrep_launcher_runs_on_host_python(monkeypatch) -> None:
    # semgrep@1.165.0 runs on the host 3.14 (verified), so resolve_tool must NOT
    # inject a forced --python - the launcher is just `uvx semgrep@<pin>`.
    monkeypatch.setattr(scanners, "_which", lambda name: f"/fake/{name}" if name == "uvx" else None)
    semgrep_cmd = scanners.resolve_tool("semgrep", "python")
    assert semgrep_cmd == ["/fake/uvx", f"semgrep@{scanners._PINS['semgrep']}"]
    assert "--python" not in semgrep_cmd
    pipaudit_cmd = scanners.resolve_tool("pip-audit", "python")
    assert "--python" not in pipaudit_cmd


def test_parse_semgrep_json(monkeypatch) -> None:
    # scan_sast_semgrep maps semgrep's ERROR/WARNING/INFO onto the shared lattice.
    import json as _json

    class _Proc:
        stdout = _json.dumps(
            {
                "results": [
                    {
                        "check_id": "rules.py-path-injection-route-param",
                        "path": "src/meeting_scribe/routes/slides.py",
                        "start": {"line": 353},
                        "extra": {"severity": "ERROR", "message": "path traversal"},
                    }
                ]
            }
        )

    monkeypatch.setattr(scanners, "resolve_tool", lambda *a, **k: ["semgrep"])
    monkeypatch.setattr(scanners, "_run", lambda *a, **k: _Proc())
    res = scanners.scan_sast_semgrep(Path("/repo"))
    assert res.status == "ran"
    assert len(res.findings) == 1
    f = res.findings[0]
    assert f.severity == "high" and f.category == "sast" and f.engine == "semgrep"


# ── CLI registration ───────────────────────────────────────────


def test_security_command_registered() -> None:
    assert "security" in cli.audit.commands


def test_engine_statuses_constant() -> None:
    assert model.ENGINE_STATUSES == {"ran", "not_applicable", "unavailable", "error"}
