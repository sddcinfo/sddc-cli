"""Tests for the repo-audit waiver allowlist (.repo-audit-allowlist.yaml)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from sddc.commands.repo_audit import allowlist as al
from sddc.commands.repo_audit import scan, store


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _write(root: Path, body: str) -> None:
    (root / al.ALLOWLIST_FILENAME).write_text(body)


def test_absent_allowlist_is_empty(tmp_path: Path) -> None:
    a = al.load_allowlist(tmp_path)
    assert not a
    assert a.waiver_for("software-version.old-python-requires", "plugins/esxi/setup.py") is None


def test_exact_rule_and_path_match(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "allow:\n"
        "  - rule: software-version.old-python-requires\n"
        "    path: plugins/esxi/setup.py\n"
        "    reason: Cloudify needs 3.11.\n",
    )
    a = al.load_allowlist(tmp_path)
    assert a
    hit = a.waiver_for("software-version.old-python-requires", "plugins/esxi/setup.py")
    assert hit is not None and hit.reason == "Cloudify needs 3.11."
    # Wrong rule or wrong path → no waiver.
    assert a.waiver_for("software-version.old-python-image", "plugins/esxi/setup.py") is None
    assert a.waiver_for("software-version.old-python-requires", "plugins/other/setup.py") is None


def test_rule_glob_matches_all_old_python(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "allow:\n  - rule: software-version.old-python-*\n    path: tests/fixtures/legacy.py\n    reason: fixture.\n",
    )
    a = al.load_allowlist(tmp_path)
    for rule in ("requires", "classifier", "image"):
        assert a.waiver_for(f"software-version.old-python-{rule}", "tests/fixtures/legacy.py") is not None
    # The glob is scoped to old-python; an unrelated rule is not waived.
    assert a.waiver_for("debug-artifact.marker", "tests/fixtures/legacy.py") is None


def test_path_glob(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "allow:\n"
        "  - rule: software-version.old-python-requires\n"
        "    path: plugins/*/setup.py\n"
        "    reason: any plugin.\n",
    )
    a = al.load_allowlist(tmp_path)
    assert a.waiver_for("software-version.old-python-requires", "plugins/esxi/setup.py") is not None
    assert a.waiver_for("software-version.old-python-requires", "plugins/powerscale/setup.py") is not None
    # A nested path beyond one segment is not matched by a single `*`.
    assert a.waiver_for("software-version.old-python-requires", "plugins/a/b/setup.py") is None


def test_malformed_file_is_empty(tmp_path: Path) -> None:
    _write(tmp_path, "allow: [this is: not, valid yaml")
    assert not al.load_allowlist(tmp_path)


def test_entries_missing_required_keys_skipped(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "allow:\n"
        "  - rule: software-version.old-python-requires\n"  # no path
        "    reason: incomplete.\n"
        "  - path: only/path.py\n"  # no rule
        "    reason: incomplete.\n",
    )
    assert not al.load_allowlist(tmp_path)


def test_scan_repo_waives_allowlisted_finding(tmp_path: Path, monkeypatch) -> None:
    """End-to-end: scan_repo drops a finding covered by the committed allowlist."""
    # Backend down, the same way the wiki tests pin it. This test is about the
    # allowlist, and `ai=False` alone does not keep the LLM lane out: build_policy
    # asks backend_available() for the model id whatever the caller wanted, which
    # reaches for the oMLX CA in the state repo and dials the backend. Off the
    # operator's box that is an error, on it a live network call, and neither has
    # anything to do with waiving a finding.
    monkeypatch.setattr("sddc.commands.repo_audit.llm.backend_available", lambda: False)
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path / "mono"))
    monkeypatch.setenv("SDDC_REPO_AUDIT_FULL_DIR", str(tmp_path / "full"))
    root = tmp_path / "demo"
    (root / "plugins" / "esxi").mkdir(parents=True)
    (root / "plugins" / "esxi" / "setup.py").write_text(
        'from setuptools import setup\n\nsetup(name="x", python_requires=">=3.11,<3.12")\n'
    )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "x")

    # No allowlist yet → the software-version (old-python) finding is present.
    # (Assert by `kind`, which is stable; the store round-trips rule_id with the
    # dot slugged to a hyphen, while the in-memory filter matches the dotted id.)
    summary0 = scan.scan_repo(root, "noallow", ai=False)
    rec = store.load("noallow")["plugins/esxi/setup.py"]
    assert any(f.kind == "software-version" for f in rec.findings)
    assert summary0["waived"] == 0

    # Add the allowlist waiving exactly that (rule, path) → finding is dropped.
    _write(
        root,
        "allow:\n"
        "  - rule: software-version.old-python-requires\n"
        "    path: plugins/esxi/setup.py\n"
        "    reason: Cloudify SDK requires 3.11.\n",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "allow")
    summary = scan.scan_repo(root, "withallow", ai=False)
    rec2 = store.load("withallow")["plugins/esxi/setup.py"]
    assert not any(f.kind == "software-version" for f in rec2.findings)
    assert summary["waived"] >= 1
