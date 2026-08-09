"""Tests for credential management: get_credential fallback chain."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from sddc.creds import CredsError, find_repo_root, get_credential


class TestGetCredential:
    """Test get_credential() priority: env var > age store > None."""

    def test_env_var_takes_priority(self):
        """Environment variable should win over age store."""
        with patch.dict(os.environ, {"TEST_KEY": "from_env"}):
            result = get_credential("TEST_KEY")
        assert result == "from_env"

    def test_returns_none_when_missing(self):
        """Should return None when key is not in env or age store."""
        with patch.dict(os.environ, {}, clear=False):
            # Ensure key is not in env
            os.environ.pop("NONEXISTENT_KEY_12345", None)
            with patch("sddc.creds.decrypt_credentials", return_value={}):
                result = get_credential("NONEXISTENT_KEY_12345")
        assert result is None

    def test_falls_back_to_age_store(self, monkeypatch):
        """Should read from age store when env var is absent."""
        monkeypatch.delenv("AGE_TEST_KEY", raising=False)
        # Pin the state repo so get_credential resolves a root without needing
        # an ambient .age-recipients (decrypt itself is mocked).
        monkeypatch.setenv("SDDC_STATE_DIR", "/tmp")
        with patch("sddc.creds.decrypt_credentials", return_value={"AGE_TEST_KEY": "from_age"}):
            result = get_credential("AGE_TEST_KEY")
        assert result == "from_age"

    def test_explicit_repo_root_bypasses_discovery(self):
        """Explicit repo_root should be used directly."""
        os.environ.pop("EXPLICIT_KEY", None)
        fake_root = Path("/fake/repo")
        with patch("sddc.creds.decrypt_credentials", return_value={"EXPLICIT_KEY": "val"}) as mock_decrypt:
            result = get_credential("EXPLICIT_KEY", repo_root=fake_root)
        mock_decrypt.assert_called_once_with(fake_root)
        assert result == "val"

    def test_returns_none_on_decrypt_failure(self):
        """Should return None (not crash) when decryption fails."""
        os.environ.pop("FAIL_KEY", None)
        with patch("sddc.creds.decrypt_credentials", side_effect=CredsError("no key")):
            result = get_credential("FAIL_KEY")
        assert result is None


class TestFindRepoRoot:
    """Test find_repo_root() discovery."""

    def test_finds_repo_from_module_path(self, tmp_path, monkeypatch):
        """Walk-up should find the state repo root by .age-recipients
        (hermetic - does not depend on an ambient monorepo checkout)."""
        monkeypatch.delenv("SDDC_STATE_DIR", raising=False)
        (tmp_path / ".age-recipients").write_text("age1example\n")
        sub = tmp_path / "a" / "b" / "c"
        sub.mkdir(parents=True)
        assert find_repo_root(start=sub) == tmp_path

    def test_raises_when_not_found(self, monkeypatch):
        """Should raise CredsError when .age-recipients is not found."""
        # SDDC_STATE_DIR is set by .envrc on a dev checkout; clear it so the
        # walk-up genuinely finds nothing and raises.
        monkeypatch.delenv("SDDC_STATE_DIR", raising=False)
        with pytest.raises(CredsError):
            find_repo_root(start=Path("/tmp"))
