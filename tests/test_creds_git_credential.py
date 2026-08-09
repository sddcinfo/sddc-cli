"""Hermetic tests for the `sddc creds git-credential` protocol shim.

No network, no age store: get_credential is patched. These pin the
git-credential-helper protocol contract (only `get` on github.com with
a token produces output; everything else is a silent no-op so git
falls through to a normal auth error).
"""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.creds import git_credential


def _run(operation: str, stdin: str, token: str | None = "ghp_faketoken123"):
    with patch("sddc.commands.creds.get_credential", return_value=token):
        return CliRunner().invoke(git_credential, [operation], input=stdin)


def test_get_github_emits_username_and_token() -> None:
    res = _run("get", "protocol=https\nhost=github.com\n\n")
    assert res.exit_code == 0
    assert "username=sddcinfo" in res.output
    assert "password=ghp_faketoken123" in res.output
    assert "host=github.com" in res.output


def test_get_gist_host_also_served() -> None:
    res = _run("get", "protocol=https\nhost=gist.github.com\n\n")
    assert "password=ghp_faketoken123" in res.output


def test_get_non_github_host_is_silent() -> None:
    res = _run("get", "protocol=https\nhost=gitlab.com\n\n")
    assert res.exit_code == 0
    assert "password=" not in res.output


def test_get_non_https_is_silent() -> None:
    res = _run("get", "protocol=ssh\nhost=github.com\n\n")
    assert "password=" not in res.output


def test_get_without_token_is_silent() -> None:
    res = _run("get", "protocol=https\nhost=github.com\n\n", token=None)
    assert res.exit_code == 0
    assert "password=" not in res.output


def test_store_and_erase_are_noops() -> None:
    for op in ("store", "erase"):
        res = _run(op, "protocol=https\nhost=github.com\npassword=x\n\n")
        assert res.exit_code == 0
        assert res.output.strip() == ""
