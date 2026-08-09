"""Code quality commands: lint, format, typecheck, test.

Thin wrappers around ``ruff``, ``mypy``, and ``pytest`` that give the
sddcinfo monorepo a single entrypoint for code-quality operations so the
Claude Code bash guard can steer those invocations through a
project-aware CLI (``sddc lint`` / ``sddc format`` / ``sddc typecheck`` /
``sddc test``) instead of bare tool calls.

Every tool is pinned in ``sddc-cli/pyproject.toml`` and resolved via
``sys.executable`` so we pick up the exact version shipped with the
sddc interpreter rather than whatever happens to be on $PATH.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import click


def _tool_argv(module: str) -> list[str]:
    """Return the argv prefix for invoking ``python -m <module>`` under the sddc interpreter."""
    return [sys.executable, "-m", module]


def _find_project_venv(path: Path) -> Path | None:
    """Walk *up* from ``path`` looking for a ``.venv/bin/python``.

    Returns the python executable path if found, ``None`` otherwise.
    Projects like ``repos/meeting-scribe`` ship their own venv with
    heavy deps (numpy, PyAV, torch) that the sddc interpreter doesn't
    carry.  When ``sddc test`` targets such a project we delegate to
    its venv so imports resolve correctly.
    """
    current = path if path.is_dir() else path.parent
    while True:
        candidate = current / ".venv" / "bin" / "python"
        if candidate.is_file():
            return candidate
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def _resolve_target(target: str | None) -> Path:
    """Resolve the lint/format target to an absolute path.

    Defaults to the current working directory. Ruff walks upward from the
    target to find the governing ``pyproject.toml`` / ``ruff.toml``, so we
    don't do any project auto-detection ourselves.
    """
    path = Path(target).resolve() if target else Path.cwd().resolve()
    if not path.exists():
        raise click.ClickException(f"target not found: {path}")
    return path


@click.command("lint")
@click.argument("target", required=False)
@click.option("--fix", is_flag=True, help="Auto-fix fixable lint findings.")
@click.option("--quiet", "-q", is_flag=True, help="Only emit errors.")
@click.option("--select", "-s", "select_rules", help="Only check these rule codes.")
@click.option("--ignore", "-i", "ignore_rules", help="Skip these rule codes.")
def lint(
    target: str | None,
    fix: bool,
    quiet: bool,
    select_rules: str | None,
    ignore_rules: str | None,
) -> None:
    """Run ruff check on TARGET (default: current directory).

    \b
    Examples:
      sddc lint                    # lint cwd
      sddc lint sddc-cli/src       # lint a specific path
      sddc lint --fix              # auto-fix fixable findings
      sddc lint -s E501            # only check one rule code
    """
    path = _resolve_target(target)
    argv = [*_tool_argv("ruff"), "check", str(path)]
    if fix:
        argv.append("--fix")
    if quiet:
        argv.append("--quiet")
    if select_rules:
        argv.extend(["--select", select_rules])
    if ignore_rules:
        argv.extend(["--ignore", ignore_rules])
    sys.exit(subprocess.run(argv, check=False).returncode)


@click.command("format")
@click.argument("target", required=False)
@click.option("--check", is_flag=True, help="Check only; do not modify files.")
@click.option("--diff", is_flag=True, help="Show diff of pending changes.")
def format_cmd(target: str | None, check: bool, diff: bool) -> None:
    """Run ruff format on TARGET (default: current directory).

    \b
    Examples:
      sddc format                  # format cwd
      sddc format sddc-cli/src     # format a specific path
      sddc format --check          # check only, don't rewrite
      sddc format --diff           # show pending diff
    """
    path = _resolve_target(target)
    argv = [*_tool_argv("ruff"), "format", str(path)]
    if check:
        argv.append("--check")
    if diff:
        argv.append("--diff")
    sys.exit(subprocess.run(argv, check=False).returncode)


@click.command("typecheck")
@click.argument("target", required=False)
@click.option("--strict", is_flag=True, help="Enable mypy --strict mode.")
@click.option("--no-incremental", is_flag=True, help="Disable mypy's incremental cache.")
@click.option(
    "--package",
    "-p",
    "package",
    help="Type-check an installed package by name (passes --package to mypy).",
)
def typecheck(
    target: str | None,
    strict: bool,
    no_incremental: bool,
    package: str | None,
) -> None:
    """Run mypy on TARGET (default: current directory).

    \b
    Examples:
      sddc typecheck                    # type-check cwd
      sddc typecheck sddc-cli/src       # type-check a path
      sddc typecheck --strict           # strict mode
      sddc typecheck -p sddc            # type-check an installed package
    """
    argv = [*_tool_argv("mypy")]
    if strict:
        argv.append("--strict")
    if no_incremental:
        argv.append("--no-incremental")
    if package:
        argv.extend(["--package", package])
    else:
        path = _resolve_target(target)
        argv.append(str(path))
    sys.exit(subprocess.run(argv, check=False).returncode)


@click.command("test")
@click.argument("target", required=False)
@click.option("--verbose", "-v", is_flag=True, help="Verbose pytest output.")
@click.option("-k", "keyword", help="Only run tests matching KEYWORD.")
@click.option("-m", "marker", help="Only run tests matching MARKER expression (overrides addopts).")
@click.option("-x", "exitfirst", is_flag=True, help="Stop on first failure.")
@click.option("--cov", is_flag=True, help="Enable coverage reporting (requires pytest-cov).")
@click.option("--lf", "last_failed", is_flag=True, help="Re-run only last failed tests.")
def test(
    target: str | None,
    verbose: bool,
    keyword: str | None,
    marker: str | None,
    exitfirst: bool,
    cov: bool,
    last_failed: bool,
) -> None:
    """Run pytest on TARGET (default: current directory).

    \b
    Examples:
      sddc test                      # run tests in cwd
      sddc test sddc-cli/tests       # run a specific path
      sddc test -k test_foo          # filter by keyword
      sddc test -m browser -v        # run browser tests only
      sddc test -v -x                # verbose, stop on first failure
      sddc test --cov                # with coverage
    """
    path = _resolve_target(target)
    # If the target lives inside a project with its own venv, delegate
    # to that venv's python so heavy deps (numpy, PyAV, etc.) resolve.
    venv_python = _find_project_venv(path)
    if venv_python:
        argv = [str(venv_python), "-m", "pytest", str(path)]
    else:
        argv = [*_tool_argv("pytest"), str(path)]
    if marker:
        # -o addopts= clears the default marker filter from pyproject.toml
        # so the explicit -m takes precedence.
        argv.extend(["-o", "addopts=", "-m", marker])
    if verbose:
        argv.append("-v")
    if keyword:
        argv.extend(["-k", keyword])
    if exitfirst:
        argv.append("-x")
    if cov:
        argv.append("--cov")
    if last_failed:
        argv.append("--lf")
    sys.exit(subprocess.run(argv, check=False).returncode)


@click.command("playwright-install")
@click.argument("browser", default="chromium")
def playwright_install(browser: str) -> None:
    """Install Playwright browser binaries for the project venv.

    \b
    Examples:
      sddc playwright-install              # install chromium (default)
      sddc playwright-install firefox      # install firefox
    """
    path = Path.cwd().resolve()
    venv_python = _find_project_venv(path)
    if not venv_python:
        raise click.ClickException(f"no .venv found above {path} - playwright-install requires a project venv")
    argv = [str(venv_python), "-m", "playwright", "install", browser]
    sys.exit(subprocess.run(argv, check=False).returncode)
