"""End-to-end proof of the box-side remote-support lifeline (no Cloudflare).

Runs scripts/remote_loopback_rehearsal.py, which stands up a REAL sshd on a
loopback port with the rendered cert-only config + ForceCommand PIN gate, arms
the admin key, then drives real SSH sessions:
  * correct PIN -> shell runs
  * wrong PIN   -> denied, attempt incremented
  * exhaustion  -> fail-closed teardown (keys cleared, session wiped)

All in a throwaway tmpdir via the SDDC_REMOTE_* path overrides: no root, no
Cloudflare, and the system sshd (port 22) is never touched. This is the gate
that caught the 3.14-only `except` syntax crashing the engine under the box
system python (see tests/test_remote_engine_syntax.py for the always-on guard).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REHEARSAL = REPO_ROOT / "scripts" / "remote_loopback_rehearsal.py"

pytestmark = pytest.mark.remote_e2e


@pytest.mark.skipif(not Path("/usr/sbin/sshd").exists(), reason="needs /usr/sbin/sshd")
def test_remote_lifeline_pin_gate_e2e() -> None:
    proc = subprocess.run(
        [sys.executable, str(REHEARSAL)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"loopback rehearsal failed:\n{proc.stdout}\n{proc.stderr}"
    assert "PASS:" in proc.stdout, proc.stdout
