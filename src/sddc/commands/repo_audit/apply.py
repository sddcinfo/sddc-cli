"""Gated cleanup - verify in a disposable worktree, then touch the real tree.

Nothing is applied to the working tree until candidate changes have been staged
in a throwaway ``git worktree`` and the repo's verification contract has passed
there. This is the "no delete until tested" rule made mechanical: the
destructive step happens only after the gate is green.

Eligibility is strict - a finding must be all of:

* recommended ``delete`` or ``clean`` (not ``keep``),
* ``codex_verdict.agree is True`` (codex confirmed it),
* not listed in the codex repo-sweep's ``false_delete``,
* above the confidence floor, and
* (for ``delete``) free of any structural entrypoint signal.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from sddc.commands.release import _git

from . import depgraph, store

CONF_FLOOR = 0.6
_COMMENT_PREFIXES = ("#", "//", "*", "<!--", "-", ";", "%")


def eligible(rec: store.FileRecord, sweep: dict, kind: str) -> tuple[bool, str]:
    if rec.recommendation.action != kind:
        return False, "action-mismatch"
    if rec.codex_verdict.agree is not True:
        return False, "codex-unconfirmed"
    if rec.path in set(sweep.get("false_delete", [])):
        return False, "codex-false-delete"
    if rec.recommendation.confidence < CONF_FLOOR:
        return False, "below-confidence-floor"
    if kind == "delete" and depgraph.has_entrypoint(rec.entrypoint_signals):
        return False, "reachable-entrypoint"
    return True, "eligible"


def _clean_text(text: str, lines: set[int]) -> tuple[str, list[int], list[int]]:
    """Remove flagged comment/doc lines; return (new_text, removed, manual_skip)."""
    removed, skipped = [], []
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        if i in lines:
            if line.strip().startswith(_COMMENT_PREFIXES) or not line.strip():
                removed.append(i)
                continue
            skipped.append(i)  # code line - manual only, keep it
        out.append(line)
    trailing = "\n" if text.endswith("\n") else ""
    return "\n".join(out) + trailing, removed, skipped


def _candidate_changes(records, sweep, kind, only_kind: str | None = None):
    """Yield (record, op) for eligible records. op is ('delete',) or
    ('clean', new_text, removed_lines, skipped_lines).

    ``only_kind`` narrows a ``clean`` to one finding kind's lines. Without it a
    clean removes EVERY revision-kind line in the file, which is the wrong
    blast radius when a rollout targets a single new rule (an em-dash comment
    should be reworded, not deleted, just because a narration line in the same
    file was approved for removal).
    """
    wanted = store.REVISION_KINDS if only_kind is None else {only_kind} & store.REVISION_KINDS
    for rec in records:
        ok, _why = eligible(rec, sweep, kind)
        if not ok:
            continue
        if kind == "delete":
            yield rec, ("delete",)
        else:
            flagged = {f.line for f in rec.findings if f.kind in wanted and f.line > 0}
            yield rec, ("clean", flagged)


def _verify_contract(repo_name: str, cwd: Path) -> list[tuple[str, list[str]]]:
    """Explicit per-repo verification commands. precommit is always required."""
    cmds: list[tuple[str, list[str]]] = [
        ("precommit", ["sddc", "precommit", "--repo", ".", "--include-all-tracked"]),
    ]
    venv_py = cwd / ".venv" / "bin" / "python"
    py = str(venv_py) if venv_py.exists() else sys.executable
    if (cwd / "scripts" / "ci_local.py").exists():
        cmds.append(("ci_local", [py, "scripts/ci_local.py"]))
    elif (cwd / "scripts" / "run_checks.py").exists():
        cmds.append(("run_checks", [py, "scripts/run_checks.py", "--stage", "ci"]))
    elif (cwd / "tests").is_dir() and repo_name != "provisioning":
        cmds.append(("pytest", [py, "-m", "pytest", "-q"]))
    if (cwd / "package.json").exists():
        cmds.append(("npm-build", ["npm", "run", "build"]))
    return cmds


def _run_verify(repo_name: str, cwd: Path, *, required_only: bool, env: dict[str, str] | None = None) -> list[dict]:
    results: list[dict[str, object]] = []
    for label, argv in _verify_contract(repo_name, cwd):
        is_required = label == "precommit"
        if required_only and not is_required:
            results.append({"check": label, "status": "skipped", "note": "required-only"})
            continue
        try:
            proc = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=900)
            status = "pass" if proc.returncode == 0 else "fail"
            results.append(
                {"check": label, "status": status, "code": proc.returncode, "tail": proc.stderr.strip()[-400:]}
            )
        except FileNotFoundError:
            results.append(
                {"check": label, "status": "tool-absent", "note": f"{argv[0]} not on PATH", "required": is_required}
            )
        except subprocess.TimeoutExpired:
            results.append({"check": label, "status": "timeout", "required": is_required})
    return results


def _verify_failed(results: list[dict]) -> bool:
    for r in results:
        if r["status"] in ("fail", "timeout"):
            return True
        if r["status"] == "tool-absent" and r.get("required"):
            return True
    return False


def apply_repo(
    root: Path,
    repo_name: str,
    *,
    kind: str,
    execute: bool,
    required_only: bool = False,
    only_kind: str | None = None,
) -> dict:
    """Plan (and, with ``execute``, perform) the gated cleanup for one repo."""
    records = list(store.load(repo_name).values())
    sweep = store.load_sweep(repo_name)
    changes = list(_candidate_changes(records, sweep, kind, only_kind))

    planned: list[dict] = []
    wt_changes: list[tuple[str, str, str | None]] = []  # (rel, op, payload)
    for rec, op in changes:
        if op[0] == "delete":
            planned.append({"path": rec.path, "op": "delete"})
            wt_changes.append((rec.path, "delete", None))
        else:
            flagged = op[1]
            # need full text from the real tree to compute the edit
            text = (root / rec.path).read_text(encoding="utf-8", errors="ignore")
            new_text, removed, skipped = _clean_text(text, flagged)
            if not removed:
                planned.append(
                    {
                        "path": rec.path,
                        "op": "clean",
                        "skipped_lines": skipped,
                        "note": "no auto-removable lines (manual review)",
                    }
                )
                continue
            planned.append({"path": rec.path, "op": "clean", "removed_lines": removed, "skipped_lines": skipped})
            wt_changes.append((rec.path, "clean", new_text))

    if not wt_changes:
        return {
            "repo": repo_name,
            "kind": kind,
            "planned": planned,
            "verify": [],
            "applied": False,
            "note": "nothing eligible",
        }

    # ── disposable worktree gate ──
    verify_results = _run_worktree_verify(root, repo_name, wt_changes, required_only)
    gate_ok = not _verify_failed(verify_results)

    applied = False
    if execute and gate_ok:
        _apply_to_tree(root, wt_changes)
        applied = True

    return {
        "repo": repo_name,
        "kind": kind,
        "planned": planned,
        "verify": verify_results,
        "gate_ok": gate_ok,
        "applied": applied,
        "note": (
            "applied"
            if applied
            else "gate failed - not applied"
            if not gate_ok
            else "dry-run (pass --execute to apply)"
        ),
    }


def _run_worktree_verify(root, repo_name, wt_changes, required_only) -> list[dict]:
    tmp = Path(tempfile.mkdtemp(prefix="sddc-audit-wt-"))
    wt = tmp / "wt"
    links: list[Path] = []
    try:
        _git(root, "worktree", "add", "--detach", str(wt), "HEAD")
        _trust_toolchain(wt)
        links = _link_build_env(root, wt)
        _stage(wt, wt_changes)
        return _run_verify(repo_name, wt, required_only=required_only, env=_toolchain_env(root))
    finally:
        # Unlink our symlinks BEFORE removing the worktree so neither git nor
        # rmtree can follow them into the source repo's real .venv/node_modules.
        for link in links:
            link.unlink(missing_ok=True)
        _git(root, "worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(tmp, ignore_errors=True)


def _toolchain_env(root: Path) -> dict[str, str] | None:
    """The source repo's mise-resolved environment, for verify subprocesses.

    The disposable worktree lives under /tmp, OUTSIDE the source repo's mise
    config walk-up, so tools the repo inherits from parent configs (the
    monorepo pins node for meetingscribe) vanish from PATH there and ci_local
    fails its preflight before ever exercising the staged change. Capture the
    PATH as the source checkout resolves it and inject it into the verify
    subprocesses; cwd stays the worktree so the staged tree is what gets
    tested. None (inherit) when mise is absent or the probe fails.
    """
    if shutil.which("mise") is None:
        return None
    proc = subprocess.run(
        ["mise", "-C", str(root), "exec", "--", "printenv", "PATH"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    path = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if proc.returncode != 0 or not path:
        return None
    return {**os.environ, "PATH": path}


def _trust_toolchain(wt: Path) -> None:
    """Trust the worktree's mise config so tool resolution works there.

    mise refuses config files under a fresh tmp path (untrusted), and with an
    untrusted config present it refuses ALL tool resolution for that directory,
    including globally-installed tools like node. ci_local then fails its PATH
    preflight (node/npm missing) before ever exercising the staged change, so
    the verification gate could never pass full mode for a repo with a
    mise.toml. Harmless no-op when mise or the config is absent.
    """
    if shutil.which("mise") is None:
        return
    for name in ("mise.toml", ".mise.toml"):
        cfg = wt / name
        if cfg.exists():
            subprocess.run(["mise", "trust", str(cfg)], capture_output=True, text=True, check=False)


def _link_build_env(root: Path, wt: Path) -> list[Path]:
    """Symlink the source repo's build env into the disposable worktree.

    A fresh ``git worktree`` carries only tracked files, so gitignored build
    dirs (``.venv``, ``node_modules``, ``.tools``) are absent and the repo's
    ci_local lanes (ruff, pip-audit, the package import, the css/npm build, the
    Tailwind CLI at ``.tools/tailwindcss``) cannot run there. Without them the
    extended verification always failed on a missing environment rather than on
    the staged change, so ``apply`` could only ever pass in ``--required-only``
    mode. Link the environment from the source checkout so the gate actually
    exercises the change. Editable installs resolve back to the source ``src/``
    tree, which is intended: the deletes we gate are unreferenced one-offs, never
    the importable package itself.

    Returns the created symlink paths so the caller can unlink them before
    tearing the worktree down.
    """
    created: list[Path] = []
    candidates = [
        root / ".venv",
        root / "node_modules",
        root / ".tools",
        *sorted(root.glob("*/node_modules")),
    ]
    for src in candidates:
        if not src.exists():
            continue
        dst = wt / src.relative_to(root)
        if dst.exists() or dst.is_symlink():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src, target_is_directory=True)
        created.append(dst)
    return created


def _stage(cwd: Path, wt_changes) -> None:
    for rel, op, payload in wt_changes:
        if op == "delete":
            _git(cwd, "rm", "-q", "--", rel, check=False)
        else:
            (cwd / rel).write_text(payload, encoding="utf-8")
            _git(cwd, "add", "--", rel, check=False)


def _apply_to_tree(root: Path, wt_changes) -> None:
    for rel, op, payload in wt_changes:
        if op == "delete":
            _git(root, "rm", "-q", "--", rel, check=False)
        else:
            (root / rel).write_text(payload, encoding="utf-8")
