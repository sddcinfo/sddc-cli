"""``sddc repo audit`` Click command group."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import click

from sddc.output import SddcError, get_json_mode

from . import apply as apply_mod
from . import ceiling, codex, llm, report, scan, store, walk
from . import deps as deps_mod
from . import security as security_mod
from .review import cli as review_cli


def _resolve(path: Path | None, jm: bool) -> tuple[Path, str]:
    try:
        return walk.resolve_repo(path or Path.cwd())
    except ValueError as e:
        raise SddcError(str(e), json_mode=jm) from e


@click.group("audit")
def audit() -> None:
    """AI-cached file-metadata audit for public-release prep.

    Builds a persistent per-file metadata DB (unchanged files are never
    re-scanned), flags dead code / one-off scripts / stale files and disqualifying
    language, validates findings with codex, and gates an ``apply`` step.
    """


audit.add_command(review_cli.review_group)


@audit.command("scan")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--ai/--no-ai", default=True, help="Use the local Qwen tier (skips to regex-only if the backend is down)."
)
@click.option("--full", is_flag=True, help="Re-run the AI tier on every file, ignoring the content-hash cache.")
@click.pass_context
def scan_cmd(ctx, path, ai, full) -> None:
    """Build/refresh the metadata DB for a repo (content-hash cached)."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    summary = scan.scan_repo(root, name, ai=ai, full=full)
    if jm:
        click.echo(json.dumps(summary, indent=2))
        return
    click.echo(f"scan: {name}  ({summary['total']} files)")
    if not summary["backend_up"] and ai:
        click.secho(
            f"  Qwen backend ({llm._base()}) down - regex tier only; AI findings marked pending.",
            fg="yellow",
        )
    click.echo(f"  ai-scanned={summary['ai_scanned']} cached={summary['cached']} pending={summary['ai_pending']}")
    fails = summary.get("ai_failures") or {}
    if fails:
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(fails.items(), key=lambda kv: -kv[1]))
        click.secho(f"  ai-failures: {breakdown}", fg="yellow")
    click.echo(
        f"  actions: delete={summary.get('delete', 0)} clean={summary.get('clean', 0)} keep={summary.get('keep', 0)}"
    )


@audit.command("validate")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--allow-raw", is_flag=True, help="DANGER: send raw flagged lines to codex instead of normalized placeholders."
)
@click.option(
    "--deletes-only",
    is_flag=True,
    help="Validate only delete candidates (the destructive action codex gates), skipping the "
    "high-volume, FP-prone 'clean' language findings.",
)
@click.pass_context
def validate_cmd(ctx, path, allow_raw, deletes_only) -> None:
    """Run codex over candidate findings (per-finding + repo sweep)."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    if not codex.codex_available():
        raise SddcError("codex CLI not found on PATH", json_mode=jm)
    if allow_raw and not jm:
        click.secho("  --allow-raw: RAW flagged content will be sent to codex.", fg="red")
    records = list(store.load(name).values())
    if not records:
        raise SddcError(f"no audit DB for {name}; run `sddc repo audit scan` first", json_mode=jm)
    targets = {"delete"} if deletes_only else {"delete", "clean"}
    n_validated, sweep = codex.validate_and_sweep(records, targets, allow_raw=allow_raw)
    store.save(name, records)
    store.save_sweep(name, {**sweep, "scanned_at": scan._now()}, scan.walk.inventory(root)[1])
    if jm:
        click.echo(json.dumps({"validated": n_validated, "sweep": sweep}, indent=2))
        return
    click.echo(f"validate: {name} -{n_validated} findings judged by codex")
    if sweep.get("false_delete"):
        click.secho(f"  false-delete: {sweep['false_delete']}", fg="red")
    if sweep.get("missed"):
        click.secho(f"  missed-cleanup: {sweep['missed']}", fg="yellow")


@audit.command("ceiling")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def ceiling_cmd(ctx, path) -> None:
    """Fail if any hand-authored code file exceeds the line ceiling.

    Fast and deterministic (no AI, no cache) so it can gate every commit, push
    and CI run. Reuses the audit's file classification, so it agrees with
    ``scan``'s ``oversized-file`` finding. No allowlist: any code file over
    ``MAX_FILE_LINES`` fails -- existing offenders are not grandfathered.
    """
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    over = ceiling.offenders(root)
    if jm:
        click.echo(json.dumps({"repo": name, "ceiling": store.MAX_FILE_LINES, "offenders": over}, indent=2))
        if over:
            ctx.exit(1)
        return
    if not over:
        click.secho(f"ceiling: {name}  all code files <= {store.MAX_FILE_LINES} lines", fg="green")
        return
    click.secho(f"ceiling: {name}  {len(over)} file(s) over {store.MAX_FILE_LINES} lines:", fg="red")
    for rel, n in over:
        click.echo(f"  {n:>6}  {rel}")
    raise SddcError(
        f"{len(over)} file(s) exceed the {store.MAX_FILE_LINES}-line ceiling; "
        "break them into sub-modules (no grandfathering).",
        json_mode=jm,
    )


_TEMPLATES = Path(__file__).resolve().parent / "templates"
_VENDOR_FILES = (
    ("tools/check_file_ceiling.py", "check_file_ceiling.py.tmpl"),
    ("tests/test_file_ceiling.py", "test_file_ceiling.py.tmpl"),
)


@audit.command("vendor-ceiling")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def vendor_ceiling_cmd(ctx, path) -> None:
    """Drop a standalone copy of the ceiling gate into a target repo.

    Writes ``tools/check_file_ceiling.py`` (a stdlib-only port with parity to
    ``ceiling``) + ``tests/test_file_ceiling.py`` so a standalone repo (which
    can't import ``sddc``) can enforce the same line ceiling in its own CI.
    Idempotent -- re-run to refresh the vendored copy after the template
    changes (keeps the N copies from drifting).
    """
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    written: list[str] = []
    for rel, tmpl in _VENDOR_FILES:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((_TEMPLATES / tmpl).read_text())
        written.append(rel)
    if jm:
        click.echo(json.dumps({"repo": name, "written": written}, indent=2))
        return
    click.secho(f"vendor-ceiling: {name}", fg="green")
    for rel in written:
        click.echo(f"  wrote {rel}")
    click.echo("  wire it into this repo's pre-push / CI (pytest auto-discovers the test).")


_PROSE_FILES = (
    ("tools/check_prose_hygiene.py", "check_prose_hygiene.py.tmpl"),
    ("tests/test_prose_hygiene.py", "test_prose_hygiene.py.tmpl"),
)


@audit.command("vendor-prose-gate")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def vendor_prose_gate_cmd(ctx, path) -> None:
    """Drop a standalone prose-hygiene gate into a target repo.

    Writes ``tools/check_prose_hygiene.py`` (stdlib-only: bans em/en-dashes,
    decorative emoji in comments/docs, and AI-speak phrases) +
    ``tests/test_prose_hygiene.py`` so a standalone repo enforces the same prose
    hygiene in its own pre-push / CI. Idempotent -- re-run to refresh the copy.
    """
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    written: list[str] = []
    for rel, tmpl in _PROSE_FILES:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((_TEMPLATES / tmpl).read_text())
        written.append(rel)
    if jm:
        click.echo(json.dumps({"repo": name, "written": written}, indent=2))
        return
    click.secho(f"vendor-prose-gate: {name}", fg="green")
    for rel in written:
        click.echo(f"  wrote {rel}")
    click.echo("  wire tools/check_prose_hygiene.py into pre-push / CI (pytest auto-discovers the test).")


@audit.command("prose")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--fix", is_flag=True, help="Deterministically repair dashes + decorative emoji in place.")
@click.pass_context
def prose_cmd(ctx, path, fix) -> None:
    """Scan (or --fix) tracked files for em/en-dashes, decorative emoji, AI-speak.

    Single source of truth is the vendored gate template, run as a subprocess so
    the ``sddc`` surface and the per-repo vendored copy never drift.
    """
    root, _name = _resolve(path, get_json_mode(ctx))
    tmpl = _TEMPLATES / "check_prose_hygiene.py.tmpl"
    cmd = [sys.executable, str(tmpl), *(["--fix"] if fix else []), str(root)]
    ctx.exit(subprocess.run(cmd, check=False).returncode)


def _run_one_security(root, name, engines, *, jm, no_persist):
    """Scan one repo + return (report, gate-ready baseline)."""
    report_obj = security_mod.run_security(root, name, engines=engines)
    if not no_persist:
        security_mod.store.save(report_obj)
    return report_obj


@audit.command("security")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--gate", is_flag=True, help="Fail-closed regression gate: exit 1 on NEW findings >= threshold.")
@click.option(
    "--threshold", type=click.Choice(["critical", "high", "medium", "low"]), default="high", show_default=True
)
@click.option("--accept-baseline", is_flag=True, help="Snapshot current findings as the accepted baseline.")
@click.option(
    "--prune-stale",
    is_flag=True,
    help="Drop accepted-baseline identities that no live finding matches (stale suppressions).",
)
@click.option("--all", "scan_all", is_flag=True, help="Scan every repo under the monorepo `repos/`.")
@click.option("--engines", default=None, help="Comma list of engine categories: deps,sast (default all).")
@click.option("--name", "name_override", default=None, help="Canonical repo name (for temp-dir release clones).")
@click.option("--no-persist", is_flag=True, help="Do not write the security cache (release-clone scans).")
@click.option("--preflight", "preflight_only", is_flag=True, help="Only verify the host toolchain, then exit.")
@click.pass_context
def security_cmd(
    ctx,
    path,
    gate,
    threshold,
    accept_baseline,
    prune_stale,
    scan_all,
    engines,
    name_override,
    no_persist,
    preflight_only,
) -> None:
    """Local dependency-vuln + SAST scan (replicates Dependabot + CodeQL)."""
    jm = get_json_mode(ctx)
    cats = [c.strip() for c in engines.split(",")] if engines else None

    if preflight_only:
        ok, detail = security_mod.scanners.preflight()
        if jm:
            click.echo(json.dumps({"preflight": ok, "detail": detail}, indent=2))
        else:
            click.secho(f"preflight: {detail}", fg="green" if ok else "red")
        ctx.exit(0 if ok else 1)

    # Gate mode is fail-closed: the host toolchain must be provisioned first.
    if gate:
        ok, detail = security_mod.scanners.preflight()
        if not ok:
            raise SddcError(detail, json_mode=jm)

    if scan_all:
        repos_dir = store.monorepo_root() / "repos"
        worst = 0
        agg = []
        for child in sorted(p for p in repos_dir.iterdir() if (p / ".git").exists()):
            root, name = walk.resolve_repo(child)
            rep = _run_one_security(root, name, cats, jm=jm, no_persist=no_persist)
            base = security_mod.baseline.load_baseline(name)
            g = security_mod.report.gate(rep, base, threshold)
            pruned = 0
            if prune_stale and g.stale and not g.control_failures:
                security_mod.baseline.prune_stale(name, set(g.stale), rep.scanned_at)
                pruned = len(g.stale)
            agg.append(
                {
                    "repo": name,
                    "findings": len(rep.findings),
                    "new_blocking": len(g.blocking),
                    "stale": len(g.stale),
                    "pruned": pruned,
                    "passed": g.passed,
                }
            )
            if not jm:
                security_mod.report.render_human(rep, base, threshold)
                if pruned:
                    click.secho(
                        f"  pruned {pruned} stale identit{'ies' if pruned != 1 else 'y'} from {name}", fg="yellow"
                    )
            if gate and not g.passed:
                worst = 1
        if jm:
            click.echo(json.dumps({"repos": agg}, indent=2))
        ctx.exit(worst if gate else 0)

    root, name = _resolve(path, jm)
    name = name_override or name
    rep = _run_one_security(root, name, cats, jm=jm, no_persist=no_persist)
    if accept_baseline:
        # Fail-closed: never overwrite a good baseline from a PARTIAL scan. If any
        # required engine could not be evaluated (unavailable/error), the finding
        # set is incomplete - accepting it would silently shrink the baseline and
        # let a later real finding slip in. Refuse rather than save.
        controls = [f"{e.engine}: {e.detail or e.status}" for e in rep.engines if e.failed_control]
        if controls:
            raise SddcError(
                "refusing --accept-baseline: engine control failure - " + "; ".join(controls),
                json_mode=jm,
            )
        ids = security_mod.baseline.save_baseline(name, rep.findings, rep.scanned_at)
        if not jm:
            click.secho(f"  accepted {len(ids)} findings as the baseline for {name}", fg="yellow")
    base = security_mod.baseline.load_baseline(name)
    g = security_mod.report.gate(rep, base, threshold)
    pruned = 0
    if prune_stale:
        # Fail-closed like --accept-baseline: a partial scan (engine control
        # failure) yields no findings for that category, so its baseline entries
        # would look falsely stale. derive_stale already returns [] in that case,
        # but refuse explicitly so a partial run never silently no-ops a prune.
        if g.control_failures:
            raise SddcError(
                "refusing --prune-stale: engine control failure - " + "; ".join(g.control_failures),
                json_mode=jm,
            )
        if g.stale:
            security_mod.baseline.prune_stale(name, set(g.stale), rep.scanned_at)
            pruned = len(g.stale)
    if jm:
        click.echo(
            json.dumps(
                {
                    **rep.full(),
                    "gate": {
                        "passed": g.passed,
                        "control_failures": g.control_failures,
                        "new_blocking": [f.committed() for f in g.blocking],
                        "stale": g.stale,
                        "pruned": pruned,
                    },
                },
                indent=2,
            )
        )
    else:
        security_mod.report.render_human(rep, base, threshold)
        if pruned:
            click.secho(f"  pruned {pruned} stale identit{'ies' if pruned != 1 else 'y'} from {name}", fg="yellow")
    if gate and not g.passed:
        raise SddcError(
            f"security gate failed for {name}: {len(g.blocking)} new finding(s) >= {threshold}"
            + (f"; controls unevaluated: {g.control_failures}" if g.control_failures else ""),
            json_mode=jm,
        )


@audit.command("report")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--action", type=click.Choice(["delete", "clean", "keep"]), help="Only show this action.")
@click.pass_context
def report_cmd(ctx, path, action) -> None:
    """Show the audit findings for a repo."""
    jm = get_json_mode(ctx)
    _root, name = _resolve(path, jm)
    records = list(store.load(name).values())
    if not records:
        raise SddcError(f"no audit DB for {name}; run `sddc repo audit scan` first", json_mode=jm)
    rep = report.build(records, action=action, sweep=store.load_sweep(name))
    if jm:
        click.echo(json.dumps(rep, indent=2))
    else:
        report.render_human(rep)


@audit.command("apply")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--kind", type=click.Choice(["delete", "clean"]), default="delete", show_default=True)
@click.option("--execute", is_flag=True, help="Actually apply (default: dry-run). Verifies in a worktree first.")
@click.option("--required-only", is_flag=True, help="Run only the required verification check (precommit).")
@click.option(
    "--only-kind",
    type=click.Choice(sorted(store.REVISION_KINDS)),
    default=None,
    help="Narrow a clean to one finding kind's lines (default: every revision kind).",
)
@click.pass_context
def apply_cmd(ctx, path, kind, execute, required_only, only_kind) -> None:
    """Gated cleanup - verifies in a disposable worktree before touching the tree."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    result = apply_mod.apply_repo(
        root, name, kind=kind, execute=execute, required_only=required_only, only_kind=only_kind
    )
    if jm:
        click.echo(json.dumps(result, indent=2))
        return
    click.echo(f"apply ({kind}): {name} -{result['note']}")
    for p in result["planned"]:
        click.echo(
            f"  {p['op']:6} {p['path']}"
            + (f"  removed_lines={p['removed_lines']}" if p.get("removed_lines") else "")
            + (f"  [{p['note']}]" if p.get("note") else "")
        )
    for v in result.get("verify", []):
        color = {"pass": "green", "fail": "red", "timeout": "red"}.get(v["status"], "yellow")
        click.secho(f"  verify {v['check']}: {v['status']}", fg=color)


@audit.command("status")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def status_cmd(ctx, path) -> None:
    """Coverage + cache-hit + finding counts for a repo."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    records = list(store.load(name).values())
    _per_file, inv_hash = walk.inventory(root)
    fresh = sum(1 for r in records if r.policy.get("repo_inventory_hash") == inv_hash)
    summary = report.summarize(records, store.load_sweep(name))
    auditable = len(walk.auditable_files(root))
    backend_up = llm.backend_available()
    codex_up = codex.codex_available()
    out = {
        "repo": name,
        "tracked_audited": auditable,
        "db_records": len(records),
        "inventory_fresh": fresh,
        "backend_up": backend_up,
        "codex_available": codex_up,
        "summary": summary,
    }
    if jm:
        click.echo(json.dumps(out, indent=2))
    else:
        click.echo(f"status: {name}")
        click.echo(f"  auditable files: {auditable}  db records: {len(records)}")
        click.echo(f"  inventory-fresh records: {fresh}/{len(records)}")
        click.echo(f"  Qwen backend up: {backend_up}  codex available: {codex_up}")
        click.echo(f"  {summary['by_action']}")


@audit.command("freshness")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def freshness_cmd(ctx, path) -> None:
    """Report which cached records are stale vs the current tree."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    per_file, inv_hash = walk.inventory(root)
    records = store.load(name)
    policy = scan.build_policy(root, inv_hash)
    stale = [rel for rel, sha in per_file.items() if rel not in records or not records[rel].language_fresh(sha, policy)]
    new = [rel for rel in per_file if rel not in records]
    removed = [rel for rel in records if rel not in per_file]
    out = {
        "repo": name,
        "stale": sorted(stale),
        "new": sorted(new),
        "removed": sorted(removed),
        "fresh": len(per_file) - len(stale),
    }
    if jm:
        click.echo(json.dumps(out, indent=2))
    else:
        click.echo(
            f"freshness: {name} -{out['fresh']}/{len(per_file)} fresh, "
            f"{len(stale)} stale, {len(new)} new, {len(removed)} removed"
        )


@audit.command("deps")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--offline", is_flag=True, help="Skip the network lookup; list pins only.")
@click.pass_context
def deps_cmd(ctx, path, offline) -> None:
    """Flag dependency pins that are behind the latest upstream release.

    Reads pyproject / requirements.lock / containers Dockerfiles / mise.toml,
    looks up the latest on PyPI (and ``mise latest`` for tools), and reports
    anything ``behind``. Intentional pins recorded in ``.repo-audit/deps-holds.toml``
    show as ``held`` (with reason) and escalate to ``held_stale`` the moment a
    release newer than the last-reviewed one appears. Exits non-zero on any
    ``behind`` / ``held_stale`` so it can gate CI or a scheduled run.
    """
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    findings = deps_mod.evaluate(root, offline=offline)
    failed = deps_mod.gate_failed(findings)
    if jm:
        click.echo(
            json.dumps(
                {
                    "repo": name,
                    "ok": not failed,
                    "findings": [f.__dict__ for f in findings],
                },
                indent=2,
            )
        )
    else:
        rank = {"held_stale": 0, "behind": 1, "held": 2, "unknown": 3, "current": 4}
        for f in sorted(findings, key=lambda x: (rank.get(x.status, 9), x.name)):
            if f.status == "current":
                continue
            tag = {
                "behind": "BEHIND     ",
                "held_stale": "HELD-STALE ",
                "held": "held       ",
                "unknown": "unknown    ",
            }.get(f.status, f.status)
            line = f"  {tag} {f.name:24} {f.current:>14} -> {f.latest or '?':<14} ({f.source})"
            if f.reason:
                line += f"\n               hold: {f.reason}"
            click.echo(line)
        n_behind = sum(1 for f in findings if f.status == "behind")
        n_stale = sum(1 for f in findings if f.status == "held_stale")
        n_held = sum(1 for f in findings if f.status == "held")
        n_cur = sum(1 for f in findings if f.status == "current")
        click.echo(
            f"deps: {name} - {n_cur} current, {n_behind} behind, "
            f"{n_stale} held-stale, {n_held} held ({len(findings)} pins)"
        )
    if failed:
        sys.exit(1)
