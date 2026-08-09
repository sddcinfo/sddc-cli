"""Contract test: blueprint plugins may not import sddc.commands.*.

The blueprint platform plan makes sddc.tools.* the stable plugin API
surface. sddc.commands.* is Click-shaped and may evolve in shape as
CLI ergonomics change; coupling plugins to it would re-create the
layering problem we're trying to fix.

This test scans every Python module under sddc.blueprint.plugins.*
(when that package exists) and rejects any top-level
`from sddc.commands` or `import sddc.commands` line.

Until the plugin package lands, the test trivially passes - at which
point its job is to keep the layering rule enforceable forever.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGINS_PKG = REPO_ROOT / "sddc-cli" / "src" / "sddc" / "blueprint" / "plugins"


def _plugin_modules() -> list[Path]:
    if not PLUGINS_PKG.exists():
        return []
    return [p for p in PLUGINS_PKG.rglob("*.py") if p.name != "__init__.py"]


def _imports_sddc_commands(source: str) -> list[str]:
    """Return a list of offending import statements, empty if clean."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # Syntax errors are caught by other tests; don't double-fail here.
        return []

    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "sddc.commands" or mod.startswith("sddc.commands."):
                offenders.append(f"from {mod} import {', '.join(a.name for a in node.names)}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sddc.commands" or alias.name.startswith("sddc.commands."):
                    offenders.append(f"import {alias.name}")
    return offenders


@pytest.mark.parametrize("path", _plugin_modules())
def test_plugin_does_not_import_commands(path: Path) -> None:
    """Every blueprint plugin module imports only from sddc.tools.* (not sddc.commands.*)."""
    source = path.read_text()
    offenders = _imports_sddc_commands(source)
    assert not offenders, (
        f"{path.relative_to(REPO_ROOT)}:\n"
        f"  blueprint plugins must import from sddc.tools.* only.\n"
        f"  offending imports:\n" + "\n".join(f"    {line}" for line in offenders)
    )


def test_contract_fixture_self_check() -> None:
    """Sanity check: the AST scanner correctly flags an offending import."""
    bad = "from sddc.commands.k8s import deploy_cni\n"
    good = "from sddc.tools.k8s import render_manifest\n"
    assert _imports_sddc_commands(bad) == ["from sddc.commands.k8s import deploy_cni"]
    assert _imports_sddc_commands(good) == []


def test_plugins_package_layout_when_present() -> None:
    """If sddc.blueprint.plugins exists, it must be a proper Python package."""
    if not PLUGINS_PKG.exists():
        pytest.skip("plugin package not yet created")
    init = PLUGINS_PKG / "__init__.py"
    assert init.exists(), f"missing {init.relative_to(REPO_ROOT)}"
