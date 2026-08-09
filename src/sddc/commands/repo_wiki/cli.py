"""``sddc repo wiki`` Click command group."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import click

from sddc.commands.repo_audit import walk
from sddc.commands.repo_audit.security.naming import canonical_repo_name
from sddc.output import SddcError, get_json_mode

from . import build as build_mod
from . import combined as combined_mod
from . import diagrams, hygiene, render


def _resolve(path: Path | None, jm: bool) -> tuple[Path, str]:
    try:
        return walk.resolve_repo(path or Path.cwd())
    except ValueError as e:
        raise SddcError(str(e), json_mode=jm) from e


@click.group("wiki")
def wiki() -> None:
    """LLM-generated, line-cited code wiki (per repo) + Astro Starlight site.

    Grounded on the repo-audit tier1/tier2 scans. ``build`` generates the wiki
    into ``docs/wiki/`` and the ``wiki-site/`` scaffold; ``serve`` previews it;
    ``status`` reports freshness; ``scaffold`` refreshes the site harness only.
    """


@wiki.command("build")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--full", is_flag=True, help="Re-run the AI summary pass on every file, ignoring the cache.")
@click.option("--no-ai", is_flag=True, help="Skip the planner LLM (deterministic directory-grouped plan).")
@click.option("--base", default=None, help="GitHub Pages base path override (default /<repo>).")
@click.option("--no-write", is_flag=True, help="Generate + validate only; do not write files into the repo.")
@click.option("--name", default=None, help="Canonical repo name override (for temp clones).")
@click.option("--combined", is_flag=True, help="Build the PRIVATE combined monorepo wiki (aggregates repos/*).")
@click.option(
    "--from-scratch",
    is_flag=True,
    help="Ignore the committed wiki and re-plan + re-synthesize from scratch "
    "(restructures the page set). Default revises the committed wiki in place.",
)
@click.pass_context
def build_cmd(ctx, path, full, no_ai, base, no_write, name, combined, from_scratch) -> None:
    """Build the wiki for a repo (ground -> plan -> synth -> validate -> render).

    With ``--combined``, instead aggregates every already-built ``repos/*`` wiki
    into the private monorepo combined view (never published)."""
    jm = get_json_mode(ctx)
    if combined:
        from sddc.creds import state_root

        from . import paths

        mono = state_root()
        info = combined_mod.build_combined(mono, paths.repos_base())
        if jm:
            click.echo(json.dumps(info, indent=2))
            return
        click.echo(f"combined wiki: {len(info['repos'])} repos, {info['pages']} pages -> {info['out']}")
        click.echo(f"  repos: {', '.join(info['repos'])}")
        click.echo("  serve: sddc repo wiki serve --combined")
        return
    root, resolved = _resolve(path, jm)
    repo = name or canonical_repo_name(resolved)
    result = build_mod.build_repo(
        root, repo, full=full, use_llm=not no_ai, base_override=base, write=not no_write, anchor=not from_scratch
    )
    rep = result.report
    if jm:
        click.echo(
            json.dumps(
                {
                    "repo": repo,
                    "sha12": result.sha12,
                    "pages": len(result.pages),
                    "ok": rep.ok,
                    "unverifiable_total": rep.unverifiable_total,
                    "summarized": result.summary_stats.get("summarized"),
                    "pages_detail": [
                        {
                            "slug": p.slug,
                            "words": p.word_count,
                            "citations": p.citations,
                            "density": p.density,
                            "unverifiable": len(p.unverifiable),
                            "has_secret": p.has_secret,
                            "issues": p.issues,
                        }
                        for p in rep.pages
                    ],
                },
                indent=2,
            )
        )
        return
    click.echo(f"wiki: {repo}  @{result.sha12}  ({len(result.pages)} pages)")
    s = result.summary_stats
    click.echo(f"  summaries: {s.get('summarized', 0)}/{s.get('total', 0)}  backend={s.get('backend_up')}")
    d = result.diagrams
    if d.get("ok") or d.get("drop"):
        warn = "  (d2 missing? run `sddc repo wiki ensure-tools`)" if not diagrams.available() else ""
        click.echo(f"  diagrams: {d.get('ok', 0)} rendered, {d.get('drop', 0)} dropped{warn}")
    c = result.cites.get("stripped", 0)
    if c:
        click.echo(f"  citations: {c} unparsed marker(s) dropped")
    for p in rep.pages:
        flag = "" if (not p.unverifiable and not p.has_secret) else "  <<"
        issues = f"  [{'; '.join(p.issues)}]" if p.issues else ""
        click.echo(f"  {p.slug:<28} {p.word_count:>5}w  cites={p.citations:<3} d={p.density}{issues}{flag}")
    if rep.ok:
        click.secho("  validation: OK", fg="green")
    else:
        click.secho(
            f"  validation: FAILED ({rep.unverifiable_total} unverifiable; secrets on "
            f"{sum(1 for p in rep.pages if p.has_secret)} pages)",
            fg="red",
        )


@wiki.command("status")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def status_cmd(ctx, path) -> None:
    """Report wiki presence, page count, and audit-scan freshness."""
    jm = get_json_mode(ctx)
    root, resolved = _resolve(path, jm)
    name = canonical_repo_name(resolved)
    wiki_dir = render.content_dir(root)
    pages = sorted(p.name for p in wiki_dir.glob("*.md")) if wiki_dir.exists() else []
    stale = build_mod.stale_audit_files(root, name)
    site = (root / "wiki-site").exists()
    info = {
        "repo": name,
        "wiki_pages": len(pages),
        "wiki_site_scaffold": site,
        "audit_stale_files": len(stale),
        "audit_fresh": not stale,
    }
    if jm:
        click.echo(json.dumps(info, indent=2))
        return
    click.echo(f"wiki status: {name}")
    click.echo(f"  pages: {len(pages)}  scaffold: {'yes' if site else 'no'}")
    click.echo(f"  audit-scan stale files: {len(stale)} ({'fresh' if not stale else 'STALE - rebuild before publish'})")


@wiki.command("scaffold")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--base", default=None, help="GitHub Pages base path override (default /<repo>).")
@click.pass_context
def scaffold_cmd(ctx, path, base) -> None:
    """Refresh the Astro Starlight scaffold + Pages workflow only (no LLM).

    Re-copies the pinned scaffold (config/CSS), re-derives the sidebar from the
    markdown already in ``wiki-site/src/content/docs/``, and re-applies any
    ``wiki-merge.toml``. Use after a template/CSS/dependency bump without
    re-running generation."""
    jm = get_json_mode(ctx)
    root, resolved = _resolve(path, jm)
    name = canonical_repo_name(resolved)
    site_dir = render.write_site(root, name, site=build_mod.PAGES_SITE, base=build_mod.pages_base(name, base))
    pages = len(list(render.content_dir(root).glob("*.md"))) if render.content_dir(root).exists() else 0
    if jm:
        click.echo(json.dumps({"repo": name, "scaffold": str(site_dir), "pages": pages}, indent=2))
        return
    click.echo(f"scaffold refreshed: {site_dir}  ({pages} pages)")


@wiki.command("scrub")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def scrub_cmd(ctx, path) -> None:
    """Scrub publish-forbidden identity references from generated pages (in-place).

    Drops prose lines mentioning the lab IPs / org short-names / sibling projects
    and normalizes dashes, so the wiki passes the repo's publish-hygiene gate. No
    LLM, no rebuild - safe on a large repo."""
    jm = get_json_mode(ctx)
    root, _ = _resolve(path, jm)
    cd = render.content_dir(root)
    changed = 0
    dropped = 0
    for md in sorted(cd.glob("**/*.md")) if cd.exists() else []:
        text = md.read_text(encoding="utf-8")
        clean, n = hygiene.scrub(text)
        if clean != text:
            md.write_text(clean, encoding="utf-8")
            changed += 1
            dropped += n
    if jm:
        click.echo(json.dumps({"files_changed": changed, "lines_dropped": dropped}, indent=2))
        return
    click.echo(f"scrub: {changed} file(s) cleaned, {dropped} line(s) dropped")


@wiki.command("ensure-tools")
@click.pass_context
def ensure_tools_cmd(ctx) -> None:
    """Install the pinned diagram toolchain (d2) if absent. Idempotent."""
    jm = get_json_mode(ctx)
    path = diagrams.ensure_d2()
    if jm:
        click.echo(json.dumps({"d2": path, "available": path is not None}, indent=2))
        return
    if path:
        click.secho(f"d2 ready: {path}", fg="green")
    else:
        raise SddcError("could not install d2 (need `go` + network)", json_mode=jm)


@wiki.command("serve")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--host", default="0.0.0.0", show_default=True, help="Bind address (0.0.0.0 = reachable remotely).")
@click.option("--port", default=4321, show_default=True, type=int, help="Dev server port.")
@click.option("--combined", is_flag=True, help="Serve the PRIVATE combined monorepo wiki.")
@click.pass_context
def serve_cmd(ctx, path, host, port, combined) -> None:
    """Preview the wiki (npm install if needed, then astro dev).

    Binds 0.0.0.0 by default so the site is reachable from another machine at
    ``http://<this-host>:<port><base>`` (the base path is ``/<repo>``)."""
    jm = get_json_mode(ctx)
    if combined:
        from sddc.creds import state_root

        root = state_root()
    else:
        root, _ = _resolve(path, jm)
    site_dir = root / "wiki-site"
    if not site_dir.exists():
        raise SddcError("no wiki-site/ scaffold; run `sddc repo wiki build` first", json_mode=jm)
    npm = shutil.which("npm")
    if not npm:
        raise SddcError("npm not found on PATH", json_mode=jm)
    from . import publish as publish_mod

    if publish_mod.deps_need_install(site_dir):
        click.echo("installing wiki-site dependencies (npm install)...")
    publish_mod.ensure_deps_installed(site_dir, npm)
    click.echo(f"starting astro dev server on {host}:{port} (ctrl-c to stop)...")
    subprocess.run([npm, "run", "dev", "--", "--host", host, "--port", str(port)], cwd=site_dir, check=False)


@wiki.command("regen")
@click.argument("repo", required=False)
@click.option("--all", "all_repos", is_flag=True, help="Mark every fleet repo dirty (full rebuild).")
@click.option("--detach", is_flag=True, help="Mark dirty + nudge the worker in the background, then return.")
@click.option(
    "--worker-only", is_flag=True, help="Internal: drain the dirty set without re-marking (used by --detach)."
)
@click.option("--no-ai", is_flag=True, help="Rebuild from cached summaries only (skip the planner/synth LLM).")
@click.pass_context
def regen_cmd(ctx, repo, all_repos, detach, worker_only, no_ai) -> None:
    """Rebuild the dirty repo(s) from their committed HEAD and republish the fleet.

    Triggers (post-commit hook, ``gb10 upgrade``, this command) mark repos dirty;
    a single serialized worker rebuilds only what changed (incremental plan + page
    caches) and atomically swaps the served site. With ``--detach`` the worker
    runs in the background so a commit returns immediately."""
    jm = get_json_mode(ctx)
    from . import paths
    from . import publish as publish_mod
    from . import worker as worker_mod

    use_llm = not no_ai
    if worker_only:
        info = worker_mod.drain(use_llm=use_llm)
        click.echo(
            json.dumps(info, indent=2) if jm else f"worker: {info.get('status')} (rounds={info.get('rounds', 0)})"
        )
        return

    if all_repos:
        targets = publish_mod.discoverable_repos(paths.repos_base())
    elif repo:
        targets = [canonical_repo_name(repo)]
    else:
        raise SddcError("specify a repo name or --all", json_mode=jm)
    if not targets:
        raise SddcError(f"no repos found under {paths.repos_base()}", json_mode=jm)

    worker_mod.mark_dirty(targets)
    if detach:
        worker_mod.nudge_detached(use_llm=use_llm)
        click.echo(json.dumps({"queued": targets}, indent=2) if jm else f"queued: {', '.join(targets)}")
        return
    info = worker_mod.drain(use_llm=use_llm)
    if jm:
        click.echo(json.dumps(info, indent=2))
        return
    if info.get("status") == "busy":
        click.echo("a worker is already running; marked dirty (it will be picked up)")
        return
    if info.get("status") == "deferred":
        click.echo("backend busy with another workload; deferred (marked dirty, will retry on the next trigger)")
        return
    click.echo(f"published fleet wiki: built {info.get('built')}, sha {info.get('sha')} -> {info.get('current')}")


@wiki.command("deploy")
@click.option("--no-ai", is_flag=True, help="Build the initial site from cached summaries only.")
@click.option("--wait-timeout", default=300, show_default=True, type=int, help="Helm --wait timeout (seconds).")
@click.pass_context
def deploy_cmd(ctx, no_ai, wait_timeout) -> None:
    """One-shot setup of the always-on fleet wiki in k3s.

    Builds the initial combined site, deploys the nginx chart (host port 4321),
    and installs the per-repo post-commit hooks so future commits auto-regenerate
    the wiki. Idempotent: safe to re-run."""
    jm = get_json_mode(ctx)
    from sddc.commands.k3s.deploy import _deploy_repo_wiki

    from . import paths
    from . import publish as publish_mod
    from . import worker as worker_mod

    base = paths.repos_base()
    repos = publish_mod.discoverable_repos(base)
    if not repos:
        raise SddcError(f"no git checkouts found under {base}", json_mode=jm)

    click.echo(f"building initial fleet wiki ({len(repos)} repos) ...")
    worker_mod.mark_dirty(repos)
    pub = worker_mod.drain(use_llm=not no_ai)

    click.echo("deploying repo-wiki chart to k3s ...")
    _deploy_repo_wiki(wait_timeout)

    installed, skipped = worker_mod.install_post_commit_hooks(base)
    if jm:
        click.echo(json.dumps({"publish": pub, "hooks_installed": installed, "hooks_skipped": skipped}, indent=2))
        return
    click.echo(f"post-commit hooks installed: {', '.join(installed) or 'none'}")
    if skipped:
        click.echo(f"  skipped (foreign post-commit present): {', '.join(skipped)}")
    click.secho("fleet wiki deployed. Browse http://<gb10>:4321/", fg="green")
