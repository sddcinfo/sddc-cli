"""The remote stdlib engine must run under the MANAGED interpreter, never system python.

ctl_impl/gate_impl/paths are copied to /usr/local/lib/sddc and launched via a
generated `sddc-remote-ctl` / `sddc-remote-gate` shebang in the ForceCommand +
sudo context. The box's system python is 3.12 (Ubuntu 24.04 / the GB10); the
engine is written against the appliance's managed 3.14 (this repo is
`requires-python >=3.14`, ruff `target-version py314`, so the formatter emits
3.14-only syntax such as paren-free `except A, B:`). Pinning the launcher
shebang to `/usr/bin/env python3` therefore ran the engine under 3.12 and
crashed the remote-support PIN gate with a SyntaxError.

The fix is structural: `connector._launcher` bakes the absolute path of the
managed interpreter that performed the install (resolved through any venv
symlink to the stable mise base, root-owned + world-readable under /opt on the
appliance), so the engine is GUARANTEED to run under 3.14 and never the system
interpreter. These tests pin that guarantee.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sddc.remote import connector

ENGINE_DIR = Path(connector.__file__).resolve().parent


def _shebang(text: str) -> str:
    first = text.splitlines()[0]
    assert first.startswith("#!"), f"launcher has no shebang: {first!r}"
    return first[2:]


@pytest.mark.parametrize("module", ("ctl_impl", "gate_impl"))
def test_launcher_shebang_pins_managed_interpreter(module: str) -> None:
    """The generated launcher must pin an absolute managed interpreter, never
    `/usr/bin/env python3` (which resolves to the box's system 3.12)."""
    interp = _shebang(connector._launcher(module))
    assert interp == os.path.realpath(sys.executable), (
        f"launcher shebang {interp!r} is not the managed interpreter "
        f"{os.path.realpath(sys.executable)!r} that generated it"
    )
    assert os.path.isabs(interp), f"shebang interpreter must be absolute, got {interp!r}"
    assert "env" not in Path(interp).name, f"shebang must not use env-based lookup: {interp!r}"
    # The system interpreters on a GB10 live at /usr/bin/python3 (3.12). The
    # managed mise interpreter never lives there, so this catches a regression
    # that points the engine back at system python.
    assert interp not in ("/usr/bin/python3", "/bin/python3", "/usr/bin/python"), (
        f"shebang points at a system interpreter: {interp!r}"
    )


def test_install_engine_writes_pinned_executable_launchers(tmp_path: Path) -> None:
    """install_engine emits both launchers with the managed-interpreter shebang
    and the exec bit, into a self-contained lib dir."""
    connector.install_engine(dest_lib=tmp_path)
    for name in ("sddc-remote-ctl", "sddc-remote-gate"):
        p = tmp_path / name
        assert p.exists(), f"{name} not installed"
        assert os.access(p, os.X_OK), f"{name} is not executable"
        assert _shebang(p.read_text()) == os.path.realpath(sys.executable)


@pytest.mark.parametrize("module_name", connector._IMPL_FILES)
def test_copied_engine_module_compiles_under_managed_python(module_name: str) -> None:
    """Each copied engine module must compile under the managed interpreter the
    launcher pins (the one running this test). A parse error here would crash the
    PIN gate at runtime."""
    src = (ENGINE_DIR / module_name).read_text()
    ast.parse(src, filename=module_name)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_onboard_worker_js_parses() -> None:
    """The onboarding Worker ships as self-contained JS (no build step); a
    syntax slip would only surface at deploy time without this gate."""
    proc = subprocess.run(
        ["node", "--check", str(ENGINE_DIR / "onboard_worker.js")], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
