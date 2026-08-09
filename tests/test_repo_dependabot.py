"""Unit tests for ``sddc repo dependabot``.

Covers the pure drift rules + generator logic (canned payloads, no network),
the accepted-alert reconcile, merge classification + conflict deferral, and the
publish-flow alert-state restore. Every ``gh`` call is monkeypatched.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from sddc.commands.repo_dependabot import _core, _rules

# ── manifest detection ───────────────────────────────────────────────────────


def test_detect_manifests_dirs_and_node_modules_excluded():
    paths = [
        "package.json",
        "frontend/package.json",
        "node_modules/left-pad/package.json",
        "sub/node_modules/x/package.json",
        "go.mod",
        "services/api/go.mod",
        "pyproject.toml",
        "requirements-dev.txt",
        ".github/workflows/ci.yml",
    ]
    m = _rules.detect_manifests(paths)
    assert m["npm_dirs"] == ["/", "/frontend"]
    assert m["gomod_dirs"] == ["/", "/services/api"]
    assert m["has_pyproject"] is True
    assert m["has_requirements"] is True
    assert m["has_workflows"] is True
    assert m["has_any"] is True


def test_detect_manifests_empty():
    m = _rules.detect_manifests(["README.md", "src/main.rs"])
    assert m["has_any"] is False
    assert m["npm_dirs"] == [] and m["gomod_dirs"] == []


# ── config parsing (yaml + line-scan fallback) ───────────────────────────────

_DEV_CONFIG = """
version: 2
updates:
  - package-ecosystem: "npm"
    directory: "/"
    schedule:
      interval: "weekly"
    target-branch: "dev"
"""

_MAIN_CONFIG = """
version: 2
updates:
  - package-ecosystem: "npm"
    directory: "/"
    target-branch: "main"
"""

_NO_TARGET_CONFIG = """
version: 2
updates:
  - package-ecosystem: "npm"
    directory: "/"
"""


def test_parse_config_reads_target_branch():
    entries = _rules.parse_config(_DEV_CONFIG)
    assert entries == [{"ecosystem": "npm", "directory": "/", "target_branch": "dev"}]


def test_parse_config_missing_target_is_none():
    entries = _rules.parse_config(_NO_TARGET_CONFIG)
    assert entries[0]["target_branch"] is None


def test_line_scan_fallback_matches_yaml():
    assert _rules._line_scan_config(_MAIN_CONFIG) == [{"ecosystem": "npm", "directory": "/", "target_branch": "main"}]


# ── drift-rule evaluation ────────────────────────────────────────────────────

_NOW = datetime(2026, 7, 4, tzinfo=UTC)


def _status(**overrides) -> dict:
    base = {
        "repo": "meetingscribe-private",
        "owner": "sddcinfo",
        "visibility": "private",
        "is_private": True,
        "archived": False,
        "default_branch": "main",
        "has_dev": True,
        "audited_branch": "dev",
        "config": None,
        "manifests": _rules.detect_manifests([]),
        "open_prs": [],
        "alerts": [],
        "vuln_alerts_enabled": True,
    }
    base.update(overrides)
    return base


def _kinds(findings: list[dict]) -> set[str]:
    return {f["kind"] for f in findings}


def test_missing_config_when_private_dev_with_npm_and_no_config():
    st = _status(manifests=_rules.detect_manifests(["package.json"]), config=None)
    findings = _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
    hit = [f for f in findings if f["kind"] == _rules.KIND_MISSING_CONFIG]
    assert hit and hit[0]["gate"] is True


def test_missing_config_fires_for_gomod_only():
    st = _status(manifests=_rules.detect_manifests(["go.mod"]), config=None)
    assert _rules.KIND_MISSING_CONFIG in _kinds(
        _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
    )


def test_no_missing_config_for_public_mirror():
    st = _status(
        is_private=False, visibility="public", has_dev=False, manifests=_rules.detect_manifests(["package.json"])
    )
    assert _rules.KIND_MISSING_CONFIG not in _kinds(
        _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
    )


def test_wrong_target_on_main_and_on_missing_target():
    for cfg in (_MAIN_CONFIG, _NO_TARGET_CONFIG):
        st = _status(config=_rules.parse_config(cfg))
        hit = [
            f
            for f in _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
            if f["kind"] == _rules.KIND_WRONG_TARGET
        ]
        assert hit and hit[0]["gate"] is True


def test_dev_target_has_no_wrong_target():
    st = _status(config=_rules.parse_config(_DEV_CONFIG))
    assert _rules.KIND_WRONG_TARGET not in _kinds(
        _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
    )


def test_mirror_config_is_informational():
    st = _status(is_private=False, visibility="public", has_dev=False, config=_rules.parse_config(_DEV_CONFIG))
    hit = [
        f
        for f in _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
        if f["kind"] == _rules.KIND_MIRROR_CONFIG
    ]
    assert hit and hit[0]["gate"] is False


def _github_io_status(**overrides) -> dict:
    """sddcinfo.github.io shape: PUBLIC but developed directly (real dev branch)."""
    return _status(
        repo="sddcinfo.github.io",
        is_private=False,
        visibility="public",
        has_dev=True,
        manifests=_rules.detect_manifests(["package.json"]),
        **overrides,
    )


def test_missing_config_fires_for_dev_bearing_public_repo():
    findings = _rules.evaluate_findings(
        _github_io_status(config=None), max_pr_age_days=7, accepted_ghsas=set(), now=_NOW
    )
    hit = [f for f in findings if f["kind"] == _rules.KIND_MISSING_CONFIG]
    assert hit and hit[0]["gate"] is True


def test_configured_dev_bearing_public_repo_is_clean():
    st = _github_io_status(config=_rules.parse_config(_DEV_CONFIG))
    kinds = _kinds(_rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW))
    assert _rules.KIND_MIRROR_CONFIG not in kinds  # correct, not informational noise
    assert _rules.KIND_MISSING_CONFIG not in kinds
    assert _rules.KIND_WRONG_TARGET not in kinds


def test_pr_open_gates_only_when_older_than_max_age():
    old = {"number": 1, "title": "Bump x from 1 to 2", "baseRefName": "dev", "createdAt": "2026-06-01T00:00:00Z"}
    fresh = {"number": 2, "title": "Bump y from 1 to 2", "baseRefName": "dev", "createdAt": "2026-07-03T00:00:00Z"}
    st = _status(open_prs=[old, fresh])
    findings = _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
    prs = {f["detail"].split()[0]: f for f in findings if f["kind"] == _rules.KIND_PR_OPEN}
    assert prs["#1"]["gate"] is True
    assert prs["#2"]["gate"] is False


def test_alert_open_vs_accepted():
    alerts = [
        {"number": 1, "severity": "high", "package": "torch", "path": "pyproject.toml", "ghsa_id": "GHSA-accept"},
        {"number": 2, "severity": "critical", "package": "esbuild", "path": "package.json", "ghsa_id": "GHSA-open"},
    ]
    st = _status(alerts=alerts)
    findings = _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas={"GHSA-accept"}, now=_NOW)
    accepted = [f for f in findings if f["kind"] == _rules.KIND_ALERT_ACCEPTED]
    opened = [f for f in findings if f["kind"] == _rules.KIND_ALERT_OPEN]
    assert accepted and accepted[0]["gate"] is False and "GHSA-accept" in accepted[0]["detail"]
    assert opened and opened[0]["gate"] is True and "GHSA-open" in opened[0]["detail"]


def test_alerts_disabled_gates_when_manifests_present():
    st = _status(manifests=_rules.detect_manifests(["package.json"]), alerts=None, vuln_alerts_enabled=False)
    hit = [
        f
        for f in _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
        if f["kind"] == _rules.KIND_ALERTS_DISABLED
    ]
    assert hit and hit[0]["gate"] is True


def test_alerts_disabled_applies_to_public_mirror():
    st = _status(
        is_private=False,
        visibility="public",
        has_dev=False,
        manifests=_rules.detect_manifests(["package.json"]),
        vuln_alerts_enabled=False,
    )
    assert _rules.KIND_ALERTS_DISABLED in _kinds(
        _rules.evaluate_findings(st, max_pr_age_days=7, accepted_ghsas=set(), now=_NOW)
    )


# ── dependabot.yml generation ────────────────────────────────────────────────


def test_render_yaml_deterministic_and_grouped():
    a = _rules.render_dependabot_yaml(["/frontend", "/"], ["/"], True)
    b = _rules.render_dependabot_yaml(["/", "/frontend"], ["/"], True)
    assert a == b  # directory order does not matter (sorted internally)
    # 4 entries: 2 npm dirs + 1 gomod + 1 github-actions, each targeting dev + grouped.
    assert a.count('target-branch: "dev"') == 4
    assert 'package-ecosystem: "npm"' in a
    assert 'package-ecosystem: "gomod"' in a
    assert 'package-ecosystem: "github-actions"' in a
    assert 'interval: "monthly"' in a
    assert a.count('- "*"') == 4  # one group pattern per entry


def test_render_yaml_no_actions_entry_without_workflows():
    out = _rules.render_dependabot_yaml(["/"], [], False)
    assert "github-actions" not in out
    assert out.count("package-ecosystem") == 1


def test_render_yaml_is_idempotent_string():
    assert _rules.render_dependabot_yaml(["/"], [], False) == _rules.render_dependabot_yaml(["/"], [], False)


# ── merge classification ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "title,level",
    [
        ("Bump lodash from 4.17.20 to 4.17.21", "patch"),
        ("Bump lodash from 4.17.0 to 4.18.0", "minor"),
        ("Bump lodash from 4.0.0 to 5.0.0", "major"),
        ("chore(deps): bump actions/checkout from 3 to 4", "major"),
        ("Bump the all group across 1 directory with 3 updates", "major"),
        ("nonsense title", "major"),
        ("Bump pkg from v1.2.3 to v1.2.9", "patch"),
    ],
)
def test_classify_bump(title, level):
    assert _rules.classify_bump(title) == level


def test_parse_title_bump_distinguishes_grouped_from_major():
    assert _rules.parse_title_bump("Bump lodash from 4.0.0 to 5.0.0") == "major"
    assert _rules.parse_title_bump("Bump lodash from 4.17.20 to 4.17.21") == "patch"
    assert _rules.parse_title_bump("Bump the all group in /wiki-site with 3 updates") is None
    assert _rules.parse_title_bump("nonsense title") is None


def test_classify_grouped_body_max_severity():
    body = (
        "Bumps the all group in /wiki-site with 3 updates.\n\n"
        "Updates `astro` from 7.0.1 to 7.0.4\n"
        "Updates `tailwindcss` from 4.1.0 to 4.2.3\n"
        "Updates `left-pad` from 1.0.0 to 1.0.2\n"
    )
    assert _rules.classify_grouped_body(body) == "minor"
    assert _rules.classify_grouped_body(body + "Updates `vite` from 8.0.0 to 9.0.0\n") == "major"
    assert _rules.classify_grouped_body("Updates `a` from 1.0.0 to 1.0.1\n") == "patch"


def test_classify_grouped_body_no_parsable_lines_is_major():
    assert _rules.classify_grouped_body("") == "major"
    assert _rules.classify_grouped_body("release notes with no update lines") == "major"
    assert _rules.classify_grouped_body("Updates `weird` from abc to def") == "major"


# ── merge orchestration ──────────────────────────────────────────────────────


def _prs(*rows):
    return list(rows)


def test_run_merge_dry_run_orders_oldest_first_and_holds_majors(monkeypatch):
    prs = _prs(
        {"number": 3, "title": "Bump a from 1.0.0 to 2.0.0", "baseRefName": "dev", "createdAt": "2026-07-01T00:00:00Z"},
        {"number": 1, "title": "Bump b from 1.0.0 to 1.0.1", "baseRefName": "dev", "createdAt": "2026-06-01T00:00:00Z"},
        {"number": 2, "title": "Bump c from 1.0.0 to 1.1.0", "baseRefName": "dev", "createdAt": "2026-06-15T00:00:00Z"},
    )
    monkeypatch.setattr(_core, "_open_prs", lambda o, s: prs)
    monkeypatch.setattr(_core, "_has_dev_branch", lambda o, s: True)
    results = _core.run_merge("sddcinfo", ["repo"], majors=False, dry_run=True, wait=0)
    order = [r["number"] for r in results]
    assert order == [1, 2, 3]  # oldest first
    assert results[0]["action"] == "would-merge"
    assert results[-1]["action"] == "skipped-major"


def test_run_merge_merges_mergeable_and_defers_conflict(monkeypatch):
    prs = _prs(
        {"number": 1, "title": "Bump b from 1.0.0 to 1.0.1", "baseRefName": "dev", "createdAt": "2026-06-01T00:00:00Z"},
        {"number": 2, "title": "Bump c from 1.0.0 to 1.0.2", "baseRefName": "dev", "createdAt": "2026-06-02T00:00:00Z"},
    )
    monkeypatch.setattr(_core, "_open_prs", lambda o, s: prs)
    monkeypatch.setattr(_core, "_has_dev_branch", lambda o, s: True)
    monkeypatch.setattr(_core, "_pr_view", lambda o, s, n: {"mergeable": "MERGEABLE" if n == 1 else "CONFLICTING"})
    merged: list[int] = []
    comments: list[int] = []
    monkeypatch.setattr(_core, "_merge_pr", lambda o, s, n: merged.append(n) or _core.GhResult(0, "", ""))
    monkeypatch.setattr(_core, "_comment_pr", lambda o, s, n, body: comments.append(n) or _core.GhResult(0, "", ""))

    results = _core.run_merge("sddcinfo", ["repo"], majors=False, dry_run=False, wait=0, sleep=lambda _s: None)
    by_num = {r["number"]: r for r in results}
    assert by_num[1]["action"] == "merged" and merged == [1]
    assert by_num[2]["action"] == "deferred" and comments == [2]


def test_run_merge_defers_when_mergeable_unknown_after_wait(monkeypatch):
    prs = _prs(
        {"number": 1, "title": "Bump b from 1.0.0 to 1.0.1", "baseRefName": "dev", "createdAt": "2026-06-01T00:00:00Z"}
    )
    monkeypatch.setattr(_core, "_open_prs", lambda o, s: prs)
    monkeypatch.setattr(_core, "_has_dev_branch", lambda o, s: True)
    monkeypatch.setattr(_core, "_pr_view", lambda o, s, n: {"mergeable": "UNKNOWN"})
    results = _core.run_merge("sddcinfo", ["repo"], majors=False, dry_run=False, wait=0, sleep=lambda _s: None)
    assert results[0]["action"] == "deferred"


def test_run_merge_classifies_grouped_pr_from_body(monkeypatch):
    """A grouped title reads major to title classification; the body's per-package
    lines must reclassify it, and the body is fetched ONLY for the grouped PR."""
    prs = _prs(
        {
            "number": 1,
            "title": "Bump the all group in /wiki-site with 3 updates",
            "baseRefName": "dev",
            "createdAt": "2026-06-01T00:00:00Z",
        },
        {"number": 2, "title": "Bump b from 1.0.0 to 1.0.1", "baseRefName": "dev", "createdAt": "2026-06-02T00:00:00Z"},
    )
    body_fetches: list[int] = []

    def fake_body(o, s, n):
        body_fetches.append(n)
        return "Updates `astro` from 7.0.1 to 7.0.4\nUpdates `vite` from 8.0.0 to 8.1.0\n"

    monkeypatch.setattr(_core, "_open_prs", lambda o, s: prs)
    monkeypatch.setattr(_core, "_has_dev_branch", lambda o, s: True)
    monkeypatch.setattr(_core, "_pr_body", fake_body)
    results = _core.run_merge("sddcinfo", ["repo"], majors=False, dry_run=True, wait=0)
    by_num = {r["number"]: r for r in results}
    assert by_num[1]["level"] == "minor" and by_num[1]["action"] == "would-merge"
    assert by_num[2]["level"] == "patch"
    assert body_fetches == [1], "body must be fetched only for the grouped-title PR"


def test_run_merge_grouped_body_without_parsable_lines_stays_major(monkeypatch):
    prs = _prs(
        {
            "number": 1,
            "title": "Bump the all group in /wiki-site with 3 updates",
            "baseRefName": "dev",
            "createdAt": "2026-06-01T00:00:00Z",
        }
    )
    monkeypatch.setattr(_core, "_open_prs", lambda o, s: prs)
    monkeypatch.setattr(_core, "_has_dev_branch", lambda o, s: True)
    monkeypatch.setattr(_core, "_pr_body", lambda o, s, n: "no update lines here")
    results = _core.run_merge("sddcinfo", ["repo"], majors=False, dry_run=True, wait=0)
    assert results[0]["level"] == "major" and results[0]["action"] == "skipped-major"


def test_run_merge_never_merges_non_dev_base_on_dev_bearing_repo(monkeypatch):
    """GitHub hardwires security-update PRs to the default branch; on a repo with
    a dev branch such a PR must be skipped-base, never merged (even with --majors),
    because main is a dead release alias rewritten from dev."""
    prs = _prs(
        {"number": 1, "title": "Bump b from 1.0.0 to 1.0.1", "baseRefName": "main", "createdAt": "2026-06-01T00:00:00Z"}
    )
    monkeypatch.setattr(_core, "_open_prs", lambda o, s: prs)
    monkeypatch.setattr(_core, "_has_dev_branch", lambda o, s: True)
    merged: list[int] = []
    monkeypatch.setattr(_core, "_merge_pr", lambda o, s, n: merged.append(n) or _core.GhResult(0, "", ""))
    monkeypatch.setattr(_core, "_pr_view", lambda o, s, n: {"mergeable": "MERGEABLE"})

    results = _core.run_merge("sddcinfo", ["repo"], majors=True, dry_run=False, wait=0, sleep=lambda _s: None)
    assert results[0]["action"] == "skipped-base"
    assert "dev" in results[0]["reason"] and "release alias" in results[0]["reason"]
    assert merged == []


def test_run_merge_default_branch_base_ok_without_dev(monkeypatch):
    """A repo without a dev branch (munted-man) keeps merging PRs based on its
    default branch; the base guard only applies to dev-bearing repos."""
    prs = _prs(
        {"number": 1, "title": "Bump b from 1.0.0 to 1.0.1", "baseRefName": "main", "createdAt": "2026-06-01T00:00:00Z"}
    )
    monkeypatch.setattr(_core, "_open_prs", lambda o, s: prs)
    monkeypatch.setattr(_core, "_has_dev_branch", lambda o, s: False)
    monkeypatch.setattr(_core, "_pr_view", lambda o, s, n: {"mergeable": "MERGEABLE"})
    merged: list[int] = []
    monkeypatch.setattr(_core, "_merge_pr", lambda o, s, n: merged.append(n) or _core.GhResult(0, "", ""))

    results = _core.run_merge("sddcinfo", ["repo"], majors=False, dry_run=False, wait=0, sleep=lambda _s: None)
    assert results[0]["action"] == "merged" and merged == [1]


# ── accepted-alert reconcile ─────────────────────────────────────────────────


def _alert_gh(alerts):
    calls: list[tuple] = []

    def gh(*args, check=False):
        calls.append(args)
        if "dependabot/alerts" in "".join(str(a) for a in args) and "PATCH" not in args:
            return _core.GhResult(0, json.dumps(alerts), "")
        return _core.GhResult(0, "", "")

    return gh, calls


def _baseline(*ghsas):
    return _core.AcceptedBaseline(key="proj", ghsas=frozenset(ghsas), accepted_at="2026-01-01T00:00:00Z")


def test_reconcile_dismisses_only_accepted(monkeypatch):
    alerts = [
        {
            "number": 1,
            "security_advisory": {"severity": "high", "ghsa_id": "GHSA-accept"},
            "dependency": {"package": {"name": "torch"}, "manifest_path": "pyproject.toml"},
        },
        {
            "number": 2,
            "security_advisory": {"severity": "low", "ghsa_id": "GHSA-other"},
            "dependency": {"package": {"name": "x"}, "manifest_path": "package.json"},
        },
    ]
    gh, calls = _alert_gh(alerts)
    planned = _core.reconcile_accepted_alerts("sddcinfo", "repo", _baseline("GHSA-accept"), apply=True, gh=gh)
    assert [p["number"] for p in planned] == [1]
    patches = [c for c in calls if "PATCH" in c]
    assert len(patches) == 1 and "dependabot/alerts/1" in " ".join(patches[0])
    assert any("state=dismissed" in a for a in patches[0])
    assert any("dismissed_reason=tolerable_risk" in a for a in patches[0])


def test_reconcile_dry_run_issues_no_patch(monkeypatch):
    alerts = [
        {
            "number": 1,
            "security_advisory": {"severity": "high", "ghsa_id": "GHSA-accept"},
            "dependency": {"package": {"name": "torch"}, "manifest_path": "pyproject.toml"},
        }
    ]
    gh, calls = _alert_gh(alerts)
    planned = _core.reconcile_accepted_alerts("sddcinfo", "repo", _baseline("GHSA-accept"), apply=False, gh=gh)
    assert [p["number"] for p in planned] == [1]
    assert not any("PATCH" in c for c in calls)


def test_reconcile_noop_without_baseline_ghsas():
    gh, calls = _alert_gh([])
    assert _core.reconcile_accepted_alerts("o", "r", _baseline(), apply=True, gh=gh) == []
    assert calls == []  # no gh call at all when nothing is accepted


# ── baseline loading ─────────────────────────────────────────────────────────


def test_load_accepted_baseline_extracts_dep_ghsas(tmp_path):
    (tmp_path / "proj.security.baseline.json").write_text(
        json.dumps(
            {
                "accepted_at": "2026-07-02T05:15:12Z",
                "identities": [
                    "dep|pip-audit|torch|GHSA-rrmf-rvhw-rf47",
                    "dep|npm|esbuild|GHSA-g7r4-m6w7-qqqr",
                    "sast|ruff|S108|tests/conftest.py",
                ],
            }
        )
    )
    b = _core.load_accepted_baseline(tmp_path, "proj-private")
    assert b.key == "proj"
    assert b.ghsas == frozenset({"GHSA-rrmf-rvhw-rf47", "GHSA-g7r4-m6w7-qqqr"})
    assert b.accepted_at == "2026-07-02T05:15:12Z"


def test_load_accepted_baseline_missing_file(tmp_path):
    b = _core.load_accepted_baseline(tmp_path, "nope")
    assert b.ghsas == frozenset() and b.accepted_at == ""


def test_baseline_key_strips_private():
    assert _core.baseline_key("meetingscribe-private") == "meetingscribe"
    assert _core.baseline_key("meetingscribe") == "meetingscribe"


# ── collection: alerts None-vs-empty + dev fallback ──────────────────────────


def test_collect_repo_status_dev_and_manifests(monkeypatch):
    def gh(*args, check=False):
        blob = " ".join(str(a) for a in args)
        if "git/trees/dev" in blob:
            return _core.GhResult(
                0,
                json.dumps(
                    {
                        "tree": [
                            {"path": "package.json", "type": "blob"},
                            {"path": ".github/workflows/ci.yml", "type": "blob"},
                        ]
                    }
                ),
                "",
            )
        if "contents/.github/dependabot.yml" in blob:
            return _core.GhResult(1, "", "404")
        if "dependabot/alerts" in blob:
            return _core.GhResult(0, "[]", "")
        if "vulnerability-alerts" in blob:
            return _core.GhResult(0, "", "")  # 204 -> on
        if args[:2] == ("pr", "list"):
            return _core.GhResult(0, "[]", "")
        return _core.GhResult(0, "", "")

    monkeypatch.setattr(_core, "_gh", gh)
    st = _core.collect_repo_status("sddcinfo", {"name": "meetingscribe-private", "visibility": "private"})
    assert st["has_dev"] is True and st["audited_branch"] == "dev"
    assert st["manifests"]["npm_dirs"] == ["/"] and st["manifests"]["has_workflows"] is True
    assert st["config"] is None
    assert st["alerts"] == [] and st["vuln_alerts_enabled"] is True


def test_collect_repo_status_no_dev_falls_back_and_alerts_disabled(monkeypatch):
    def gh(*args, check=False):
        blob = " ".join(str(a) for a in args)
        if "git/trees/dev" in blob:
            return _core.GhResult(1, "", "404")  # no dev branch
        if "git/trees/main" in blob:
            return _core.GhResult(0, json.dumps({"tree": [{"path": "package.json", "type": "blob"}]}), "")
        if "contents/.github/dependabot.yml" in blob:
            return _core.GhResult(1, "", "404")
        if "dependabot/alerts" in blob:
            return _core.GhResult(1, "", "403")  # feature disabled
        if "vulnerability-alerts" in blob:
            return _core.GhResult(1, "", "404")  # off
        if args[:2] == ("pr", "list"):
            return _core.GhResult(0, "[]", "")
        return _core.GhResult(0, "", "")

    monkeypatch.setattr(_core, "_gh", gh)
    st = _core.collect_repo_status("sddcinfo", {"name": "meetingscribe", "visibility": "public"})
    assert st["has_dev"] is False and st["audited_branch"] == "main"
    assert st["alerts"] is None  # disabled distinct from empty
    assert st["vuln_alerts_enabled"] is False


# ── publish-flow restore ─────────────────────────────────────────────────────


def test_restore_public_alert_state_puts_and_reconciles(monkeypatch, tmp_path):
    calls: list[tuple] = []

    def gh(*args, check=False):
        calls.append(args)
        return _core.GhResult(0, "", "")

    seen = {}

    def fake_reconcile(owner, name, baseline, *, apply, gh):
        seen["called"] = (owner, name, apply)
        return [{"number": 7, "package": "torch", "ghsa": "GHSA-x"}]

    monkeypatch.setattr("sddc.creds.state_root", lambda *a, **k: tmp_path)
    monkeypatch.setattr(_core, "reconcile_accepted_alerts", fake_reconcile)

    _core.restore_public_alert_state("sddcinfo", "meetingscribe", gh)

    puts = [c for c in calls if "PUT" in c and any("vulnerability-alerts" in str(a) for a in c)]
    assert puts, "must PUT vulnerability-alerts on the recreated repo"
    assert seen["called"] == ("sddcinfo", "meetingscribe", True)


def test_restore_public_alert_state_never_raises_on_failure(monkeypatch, tmp_path):
    def gh(*args, check=False):
        return _core.GhResult(1, "", "boom")  # every call fails

    def boom(*a, **k):
        raise RuntimeError("state repo unavailable")

    monkeypatch.setattr("sddc.creds.state_root", boom)
    # A settings pass must never propagate an exception into the publish flow.
    _core.restore_public_alert_state("sddcinfo", "meetingscribe", gh)


# ── ensure: config generation guards ─────────────────────────────────────────


def _ensure_st(**overrides) -> dict:
    base = {"repo": "munted-man-private", "is_private": True, "has_dev": True}
    base.update(overrides)
    return base


def test_ensure_config_skips_repo_without_dev_branch(monkeypatch, tmp_path, capsys):
    """A main-only repo (munted-man) must never get a config that targets a
    nonexistent dev branch; alerts are its whole posture."""
    from sddc.commands.repo_dependabot import cli as dcli

    clone = tmp_path / "clone"
    clone.mkdir()
    monkeypatch.setattr(_core, "tracked_files", lambda c: ["package.json"])

    st = _ensure_st(has_dev=False)
    dcli._ensure_config("sddcinfo", "munted-man-private", st, {"munted-man-private": clone}, apply=True)

    assert "alerts-only posture" in capsys.readouterr().out
    assert not (clone / ".github" / "dependabot.yml").exists()


def test_ensure_config_generates_for_dev_bearing_public_repo(monkeypatch, tmp_path, capsys):
    """sddcinfo.github.io shape: public with a real dev branch and a root
    package.json is developed directly, so ensure generates like a private repo."""
    from sddc.commands.repo_dependabot import cli as dcli

    clone = tmp_path / "clone"
    clone.mkdir()
    monkeypatch.setattr(_core, "tracked_files", lambda c: ["package.json"])

    st = _ensure_st(repo="sddcinfo.github.io", is_private=False, has_dev=True)
    dcli._ensure_config("sddcinfo", "sddcinfo.github.io", st, {"sddcinfo.github.io": clone}, apply=True)

    target = clone / ".github" / "dependabot.yml"
    assert target.is_file()
    text = target.read_text()
    assert 'target-branch: "dev"' in text and 'package-ecosystem: "npm"' in text


def test_ensure_config_skip_message_without_clone(monkeypatch, capsys):
    from sddc.commands.repo_dependabot import cli as dcli

    dcli._ensure_config("sddcinfo", "autosre-private", _ensure_st(repo="autosre-private"), {}, apply=True)
    assert "no local clone" in capsys.readouterr().out


def test_ensure_config_idempotent_rerun_reports_ok(monkeypatch, tmp_path, capsys):
    from sddc.commands.repo_dependabot import cli as dcli

    clone = tmp_path / "clone"
    clone.mkdir()
    monkeypatch.setattr(_core, "tracked_files", lambda c: ["package.json"])
    st = _ensure_st()

    dcli._ensure_config("sddcinfo", "munted-man-private", st, {"munted-man-private": clone}, apply=True)
    first = (clone / ".github" / "dependabot.yml").read_text()
    capsys.readouterr()

    dcli._ensure_config("sddcinfo", "munted-man-private", st, {"munted-man-private": clone}, apply=True)
    assert "ok (already matches)" in capsys.readouterr().out
    assert (clone / ".github" / "dependabot.yml").read_text() == first
