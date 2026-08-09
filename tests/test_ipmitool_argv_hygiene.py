"""Hermetic tests for sddc.tools.ipmitool argv/env hygiene.

The BMC password must NEVER appear on the ipmitool command line, since
``/proc/<pid>/cmdline`` is world-readable on Linux. It must travel via
the ``IPMI_PASSWORD`` env var with the ``-E`` flag instead - the
process environ is owner-only readable.
"""

from __future__ import annotations

from sddc.tools.ipmitool import (
    _base_args,
    _env_with_password,
    run_raw,
    sol_activate_exec,
    sol_deactivate,
)


def test_base_args_never_contains_the_password():
    """Smoke test the core invariant: no -P flag, no password value."""
    args = _base_args("10.10.1.11", "admin")
    assert "-P" not in args, "-P leaks password into /proc/<pid>/cmdline"
    assert "-E" in args, "must use -E so ipmitool reads IPMI_PASSWORD from env"
    # No argv element should contain a substring that looks like a
    # password (this would catch a refactor that re-introduces a
    # password-bearing element).
    for a in args:
        assert "secret" not in a.lower()
        assert "password" not in a.lower()


def test_env_with_password_sets_ipmi_password_only():
    env = _env_with_password("FAKE-PW")
    assert env["IPMI_PASSWORD"] == "FAKE-PW"


def test_run_raw_calls_subprocess_with_env_password_not_argv(monkeypatch):
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["env"] = kw.get("env")

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        return R()

    monkeypatch.setattr("sddc.tools.ipmitool.subprocess.run", fake_run)
    run_raw("10.10.1.11", "admin", "TEST_FAKE_PW_123", "chassis status")

    # Password must NOT be anywhere on argv.
    assert "TEST_FAKE_PW_123" not in captured["cmd"], f"password leaked into argv: {captured['cmd']}"
    assert "-P" not in captured["cmd"]
    # Password MUST be in env via IPMI_PASSWORD.
    assert captured["env"]["IPMI_PASSWORD"] == "TEST_FAKE_PW_123"


def test_sol_deactivate_uses_env_not_argv(monkeypatch):
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["env"] = kw.get("env")

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        return R()

    monkeypatch.setattr("sddc.tools.ipmitool.subprocess.run", fake_run)
    sol_deactivate("10.10.1.11", "admin", "TEST_FAKE_PW_456")

    assert "TEST_FAKE_PW_456" not in captured["cmd"]
    assert captured["env"]["IPMI_PASSWORD"] == "TEST_FAKE_PW_456"


def test_sol_activate_exec_uses_execvpe_not_execvp(monkeypatch):
    """execvp would propagate the parent's env wholesale and require us
    to mutate os.environ pre-exec; execvpe takes an explicit env so the
    IPMI_PASSWORD lives only in the child process.
    """
    captured = {}

    def fake_execvpe(path, args, env):
        captured["path"] = path
        captured["args"] = args
        captured["env"] = env
        # Don't actually exec - return so the test can complete.
        return None

    monkeypatch.setattr(
        "sddc.tools.ipmitool.subprocess.run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr("sddc.tools.ipmitool.os.execvpe", fake_execvpe)

    sol_activate_exec("10.10.1.11", "admin", "TEST_FAKE_PW_789")

    assert "TEST_FAKE_PW_789" not in captured["args"], f"password leaked into execvpe argv: {captured['args']}"
    assert captured["env"]["IPMI_PASSWORD"] == "TEST_FAKE_PW_789"
