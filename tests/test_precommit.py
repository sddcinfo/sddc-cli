"""Tests for the sddc precommit safety scanner.

Every rule that fires in production MUST have an asserting test here
so a future rule tweak cannot silently stop blocking the thing it was
meant to catch. Tests work on synthetic content, not fixtures.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sddc.commands.precommit import (
    Hit,
    _is_suppressed,
    _rules,
    _scan_file,
    _should_skip_path,
)


def _run_scanner(tmp_path: Path, *pairs: tuple[str, str]) -> list[Hit]:
    """Write each (filename, content) pair under tmp_path and scan it."""
    rules = _rules()
    out: list[Hit] = []
    for name, content in pairs:
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        out.extend(_scan_file(p, rules))
    return out


class TestCredentialRules:
    # Every synthetic fixture in this class is engineered to TRIP the
    # scanner. The "secrets" are deterministic placeholders - not real
    # tokens - so the # sddc-precommit: ignore markers below are how
    # we tell the scanner's own hygiene scan "this is a test fixture,
    # not a real leak".

    def test_github_pat(self, tmp_path):
        hits = _run_scanner(
            tmp_path,
            (
                "a.py",
                'token = "ghp_" + "A" * 36  # real key\nother = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"\n',
            ),  # sddc-precommit: ignore
        )
        assert any(h.rule.id == "credentials.github-pat" for h in hits)

    def test_openai_key(self, tmp_path):
        hits = _run_scanner(
            tmp_path,
            ("cfg.py", 'OPENAI_KEY = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef"'),  # sddc-precommit: ignore
        )
        assert any(h.rule.id == "credentials.openai-key" for h in hits)

    def test_anthropic_key(self, tmp_path):
        hits = _run_scanner(
            tmp_path,
            ("cfg.py", 'ANTHROPIC_KEY = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ"'),  # sddc-precommit: ignore
        )
        # Should match the anthropic rule (prefix sk-ant- is more specific).
        assert any(h.rule.id == "credentials.anthropic-key" for h in hits)

    def test_aws_access_key(self, tmp_path):
        hits = _run_scanner(tmp_path, ("a.env", "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE"))  # sddc-precommit: ignore
        assert any(h.rule.id == "credentials.aws-access-key" for h in hits)

    def test_private_key_block(self, tmp_path):
        hits = _run_scanner(tmp_path, ("k.pem", "-----BEGIN RSA PRIVATE KEY-----\nfoo\n"))  # sddc-precommit: ignore
        assert any(h.rule.id == "credentials.private-key-block" for h in hits)

    def test_generic_password_assignment_fires(self, tmp_path):
        hits = _run_scanner(
            tmp_path,
            ("a.py", 'password = "hunter2!"'),  # sddc-precommit: ignore
        )
        assert any(h.rule.id == "credentials.generic-password-assignment" for h in hits)

    def test_generic_password_field_reference_does_not_fire(self, tmp_path):
        # Validating an API field named "admin_password" shouldn't trip.
        hits = _run_scanner(
            tmp_path,
            (
                "server.py",
                'if k not in ("wifi_mode", "admin_ssid", "admin_password"):\n'
                '    raise ValidationError("admin_password must be printable ASCII")\n',
            ),
        )
        assert not any(h.rule.id == "credentials.generic-password-assignment" for h in hits)

    def test_credential_rules_exempt_under_tests_and_docs(self, tmp_path):
        """tests/ and docs/ hold synthetic vectors and illustrative
        examples by convention (a redactor's own test corpus is made of
        fake secrets; docs show AWS's AKIAIOSFODNN7EXAMPLE). The typed
        content rules must not block there - gitleaks/trufflehog still
        cover real secrets repo-wide."""
        line = "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE"  # sddc-precommit: ignore
        for synthetic_path in (
            "tests/observability/test_redactor.py",
            "docs/CLI-REFERENCE.md",
        ):
            hits = _run_scanner(tmp_path, (synthetic_path, line))
            assert not any(h.rule.id.startswith("credentials.") for h in hits), (
                f"credential content rule must be exempt under {synthetic_path}"
            )
        # The same content in a non-test/doc path still blocks.
        out = _run_scanner(tmp_path, ("src/leaked.py", line))
        assert any(h.rule.id == "credentials.aws-access-key" for h in out), (
            "credential content outside tests/docs must still block"
        )


class TestMeetingContentRules:
    def test_embedded_journal_entry(self, tmp_path):
        hits = _run_scanner(
            tmp_path,
            (
                "leaked.py",
                '{"segment_id": "12345678-1234-abcd-1234-000000000000", "text": "hello"}',  # sddc-precommit: ignore
            ),
        )
        assert any(h.rule.id == "meeting.embedded-journal" for h in hits)

    def test_embedded_journal_exempt_under_fixtures_dir(self, tmp_path):
        """meeting.embedded-journal is documented as catching journal
        data in a *non-fixture* file. A path under tests/fixtures/
        (synthetic committed test data) must NOT block - this is what
        lets meeting-scribe, which commits journal fixtures, be
        published through the release flow."""
        journal_line = '{"segment_id": "12345678-1234-abcd-1234-000000000000", "text": "hi"}'  # sddc-precommit: ignore
        in_fixture = _run_scanner(
            tmp_path,
            ("tests/fixtures/journals/bilingual.jsonl", journal_line),
        )
        assert not any(h.rule.id == "meeting.embedded-journal" for h in in_fixture), (
            "fixture-path journal must be exempt"
        )

        # Same content in a NON-fixture path still blocks (real threat).
        out_of_fixture = _run_scanner(tmp_path, ("src/leaked.py", journal_line))
        assert any(h.rule.id == "meeting.embedded-journal" for h in out_of_fixture), (
            "journal data outside fixtures/ must still block"
        )

    def test_recording_pcm_exempt_under_fixtures_dir(self, tmp_path):
        line = 'pcm = open("recording.pcm").read()'  # sddc-precommit: ignore
        in_fixture = _run_scanner(tmp_path, ("tests/fixtures/bench/harness.py", line))
        assert not any(h.rule.id == "meeting.recording-pcm" for h in in_fixture)
        out_of_fixture = _run_scanner(tmp_path, ("scripts/bench.py", line))
        assert any(h.rule.id == "meeting.recording-pcm" for h in out_of_fixture)

    def test_meeting_path_warns_not_blocks(self, tmp_path):
        hits = _run_scanner(
            tmp_path,
            (
                "bench.py",
                "# ref: meetings/12345678-1234-abcd-1234-567890abcdef/audio",  # sddc-precommit: ignore
            ),
        )
        matching = [h for h in hits if h.rule.id == "meeting.polished-json-path"]
        assert matching, "should surface meeting UUID path as a warning"
        assert all(h.rule.severity == "warn" for h in matching)


class TestIdentityRules:
    def test_lan_ip_warns(self, tmp_path):
        hits = _run_scanner(
            tmp_path,
            ("svc.py", 'HOST = "192.168.8.153"'),
        )
        matches = [h for h in hits if h.rule.id == "identity.lan-ip-192-168-8"]
        assert matches
        assert matches[0].rule.severity == "warn"


class TestSuppression:
    def test_same_line_ignore_comment(self, tmp_path):
        from sddc.commands.precommit import _is_suppressed

        assert _is_suppressed('password="x"  # sddc-precommit: ignore')
        assert not _is_suppressed('password="x"  # TODO')


class TestPathSkipping:
    @pytest.mark.parametrize(
        "rel",
        [
            "audio/recording.pcm",
            "media/slide.png",
            "model.safetensors",
            "note.pdf",
            ".venv/lib/x.py",
            "__pycache__/mod.pyc",
            "node_modules/pkg/index.js",
        ],
    )
    def test_binary_and_vendored_skipped(self, rel):
        p = Path("/tmp") / rel
        assert _should_skip_path(p)

    def test_python_source_not_skipped(self):
        assert not _should_skip_path(Path("/tmp/src/foo.py"))


class TestSuppressionEndToEnd:
    def test_suppressed_password_line_not_reported(self, tmp_path):
        """A line with the ignore tag must be filtered out in the CLI
        output loop - not by the scanner itself (so the tag's existence
        is visible to audits)."""
        content = 'password = "hunter2!"  # sddc-precommit: ignore\n'
        hits = _run_scanner(tmp_path, ("a.py", content))
        # Scanner still reports the raw hit…
        assert hits
        # …but the _is_suppressed guard hides it downstream.
        assert all(_is_suppressed(h.snippet) for h in hits)


class TestCLIEntrypoint:
    """Smoke test: running ``python -m sddc precommit`` on a clean tree
    returns exit 0 and an 'OK' message. Regression guards the CLI wiring
    so a future rename of ``cli.add_command(precommit)`` will break
    loudly."""

    def test_clean_tree_exits_zero(self, tmp_path):
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        # A real repo always has a .gitignore; the invariant check
        # (added after the cafa11c leak) enforces that. Supply one
        # so this test exercises the happy path, not the invariant.
        (tmp_path / ".gitignore").write_text("__pycache__/\n")
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", ".gitignore"],
            cwd=tmp_path,
            check=True,
        )
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init"],
            cwd=tmp_path,
            check=True,
        )
        result = subprocess.run(
            ["sddc", "precommit"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "no sensitive data found" in result.stdout or "no files to scan" in result.stdout


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_gitignore(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("secrets/\n*.pcm\ncerts/\n")
    (tmp_path / "README.md").write_text("# test\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


class TestRepoInvariantsMissingGitignore:
    """If the repo has no .gitignore, scans refuse. This is the exact
    cafa11c failure mode - committing without a .gitignore sweeps
    everything into the index."""

    def test_missing_gitignore_blocks_exit(self, tmp_path):
        _git(tmp_path, "init", "-q")
        (tmp_path / "a.py").write_text("print('ok')\n")
        _git(tmp_path, "add", ".")
        result = subprocess.run(
            ["sddc", "precommit"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1
        assert ".gitignore is missing" in result.stdout


class TestRepoInvariantsStagedDeletion:
    def test_staged_gitignore_deletion_blocks(self, tmp_path):
        repo = _init_repo_with_gitignore(tmp_path)
        # Stage the deletion of .gitignore
        _git(repo, "rm", "-q", ".gitignore")
        result = subprocess.run(
            ["sddc", "precommit"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        # Depending on whether .gitignore is also missing from disk,
        # either "missing" OR "staged for deletion" fires. Both are
        # block-level and the exit code must be 1.
        assert result.returncode == 1
        assert ".gitignore is staged for deletion" in result.stdout or ".gitignore is missing" in result.stdout


class TestRepoInvariantsIgnoredStaged:
    """Staging a file that the repo's own .gitignore matches means
    someone force-added with ``git add -f`` (or the gitignore is
    broken). Either way it must block."""

    def test_staging_ignored_file_blocks(self, tmp_path):
        repo = _init_repo_with_gitignore(tmp_path)
        (repo / "secrets").mkdir()
        (repo / "secrets" / "token.txt").write_text("deadbeef\n")
        # Force-add despite the gitignore rule, simulating the
        # cafa11c sequence.
        _git(repo, "add", "-f", "secrets/token.txt")
        result = subprocess.run(
            ["sddc", "precommit"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        assert "match this repo's .gitignore rules" in result.stdout
        assert "secrets/token.txt" in result.stdout

    def test_publish_private_prefix_is_exempt(self, tmp_path):
        """A reviewed publish exclusion (tracked-but-ignored tree named in
        .publish-private) commits normally; everything else still blocks."""
        repo = _init_repo_with_gitignore(tmp_path)
        (repo / ".gitignore").write_text("secrets/\n/internal/\n")
        (repo / ".publish-private").write_text(
            "# reviewed publish exclusions\ninternal/\n"
        )
        _git(repo, "add", ".gitignore", ".publish-private")
        (repo / "internal").mkdir()
        (repo / "internal" / "tool.py").write_text("VALUE = 1\n")
        (repo / "secrets").mkdir()
        (repo / "secrets" / "token.txt").write_text("deadbeef\n")
        _git(repo, "add", "-f", "internal/tool.py")
        exempt = subprocess.run(
            ["sddc", "precommit"], cwd=repo, capture_output=True, text=True
        )
        assert exempt.returncode == 0, exempt.stdout + exempt.stderr
        _git(repo, "add", "-f", "secrets/token.txt")
        blocked = subprocess.run(
            ["sddc", "precommit"], cwd=repo, capture_output=True, text=True
        )
        assert blocked.returncode == 1, blocked.stdout + blocked.stderr
        assert "secrets/token.txt" in blocked.stdout
        assert "internal/tool.py" not in blocked.stdout

    def test_cafa11c_regression(self, tmp_path):
        """Reproduces the 2026-04-20 cafa11c sequence: remove
        .gitignore, then ``git add .`` everything. Scanner must block."""
        repo = _init_repo_with_gitignore(tmp_path)
        (repo / "certs").mkdir()
        (repo / "certs" / "key.pem").write_text(
            "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n"
        )  # sddc-precommit: ignore
        (repo / "recording.pcm").write_bytes(b"\x00" * 1024)
        # Reproduce the failure: remove .gitignore from index, add .
        _git(repo, "rm", "-q", ".gitignore")
        (repo / ".gitignore").unlink(missing_ok=True)
        _git(repo, "add", ".")
        result = subprocess.run(
            ["sddc", "precommit"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, (
            f"cafa11c-style commit must be blocked but scanner exited {result.returncode}\nstdout:\n{result.stdout}"
        )
        assert ".gitignore is missing" in result.stdout
