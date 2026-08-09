"""Push-auth preflight for the two-repo publisher.

Split out of ``_helpers`` to keep that module under the file-size ceiling.
Seams still resolve through the package: ``_helpers`` re-exports
``_verify_push_auth`` and this module reaches ``_seam`` lazily to avoid an
import cycle.
"""

from __future__ import annotations

import subprocess
import time

import click


def _verify_push_auth(public_url: str) -> None:
    """Prove non-interactive git auth to the public URL works *before*
    any destructive call. Mirrors the plan's wipe-and-publish step 7.

    Retries with backoff to absorb GitHub's post-rename eventual-
    consistency window: immediately after PATCH-private + PATCH-rename
    + create-fresh-public, the old-name URL can briefly 301-redirect
    to a transiently *disabled* private repo (GitHub disables a repo
    for a few seconds-to-minutes during a rapid privatise+rename, and
    the redirect from the freed name lags behind the fresh-public
    create). A single-shot check spuriously hard-aborts a perfectly
    recoverable migration (this is exactly what stranded the first
    auto-sre run). A real auth failure persists across all retries;
    only a transient propagation window clears.
    """
    from ._helpers import _seam

    _seam("_gh")("auth", "setup-git", "--hostname", "github.com", check=False)
    delays = [0, 5, 10, 20, 30, 30]  # ~95s total worst case
    last = ""
    for attempt, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        proc = subprocess.run(
            ["git", "ls-remote", public_url, "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            env={"GIT_TERMINAL_PROMPT": "0", **_seam("_env_passthrough")()},
        )
        if proc.returncode == 0:
            return
        last = proc.stderr.strip()
        if "not found" in last.lower():
            # First publish: the public repo has never existed, so ls-remote
            # can never succeed and the retry loop would abort a valid run.
            # An authenticated API 404 (owner token, own org) proves genuine
            # absence rather than a permissions mask; there is nothing
            # destructive to protect yet and the create-fresh step runs
            # before any push touches this URL.
            owner, name = _seam("_parse_owner_repo")(public_url)
            if _seam("_gh_api_json")(f"/repos/{owner}/{name}") is None:
                click.echo(
                    f"  push-auth: {owner}/{name} does not exist yet "
                    "(API confirms absence); first publish will create it"
                )
                return
        transient = (
            "is disabled" in last
            or "404" in last
            or "not found" in last.lower()
            or "could not resolve host" in last.lower()
        )
        if not transient:
            break  # a hard auth/permission error - no point retrying
        if attempt < len(delays) - 1:
            click.echo(
                f"  push-auth: transient post-rename window "
                f"(attempt {attempt + 1}/{len(delays)}): {last.splitlines()[-1] if last else ''} - retrying"
            )
    raise click.ClickException(
        "push-auth preflight failed: cannot authenticate to "
        f"{public_url} after retries.\n{last}\n"
        "Aborting BEFORE any destructive step. Fix gh credential "
        "helper (`gh auth setup-git`) and retry, or re-run with "
        "`--resume-from` once the repo is accessible."
    )
