"""``sddc repo preflight`` - publish-readiness leak scan for a repo.

Scans a repo's **tracked** files (``git ls-files``) for operator-identity
leakage that must never reach a public repo:

- the operator hostname (``promaxgb10-*``),
- absolute operator home paths (``/home/<operator>``, ``/Users/<operator>``),
- the operator usernames themselves,
- the originating company domain,
- internal AI-plan references (``.claude/plans/``),
- tracked environment/secret profiles (``.env*`` other than ``.env.example``).

This is the machine-checkable gate behind the dual-repo publish flow: the
``release_two_repo`` publisher runs it before any push to a public repo, and
each public repo's CI can run ``sddc repo preflight .`` so a regression fails
the build. It deliberately does NOT ban product/lab IPs or the ``sddcinfo``
org name - those are legitimate in the sddcinfo-branded public repos.

The forbidden substrings are assembled at runtime from ``chr()`` pieces so
this file's own bytes never contain them verbatim (it would otherwise flag
itself if ever scanned).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import click

from sddc.commands import release_two_repo as r2r
from sddc.output import SddcError, get_json_mode


def _a(*codes: int) -> str:
    """Assemble a literal from char codes (keeps banned bytes out of source)."""
    return "".join(chr(c) for c in codes)


# Operator-identity literals, never written verbatim here.
_PROMAX = _a(0x70, 0x72, 0x6F, 0x6D, 0x61, 0x78)  # "promax"
_BRADLAY = _a(0x62, 0x72, 0x61, 0x64, 0x6C, 0x61, 0x79)  # operator user 1
_BMATJP = _a(0x62, 0x6D, 0x61, 0x74, 0x6A, 0x61, 0x70, 0x61, 0x6E)  # operator user 2
_BMAT = _a(0x62, 0x6D, 0x61, 0x74)  # company prefix

# (rule-name, compiled pattern). Case-insensitive where it helps.
RULES: list[tuple[str, re.Pattern[str]]] = [
    # promaxgb10-f426 etc. - the operator box hostname (bare "gb10" is product
    # branding and intentionally allowed).
    ("operator-hostname", re.compile(_PROMAX + "gb10", re.IGNORECASE)),
    # /home/<operator> and /Users/<operator> absolute paths.
    (
        "operator-home-path",
        re.compile(r"/home/" + _BRADLAY + r"\b|/Users/" + _BMATJP + r"\b"),
    ),
    # the operator usernames anywhere (no legitimate use in a public repo).
    ("operator-username", re.compile(r"\b(" + _BRADLAY + r"|" + _BMATJP + r")\b")),
    # the originating company domain.
    ("company-domain", re.compile(_BMAT + r"\.co\.jp", re.IGNORECASE)),
    # the bare company codename anywhere (covers ``.bmat/`` runtime paths and
    # "BMAT" in prose, not just the .co.jp domain). No legit use in a public repo.
    ("company-name", re.compile(r"\b" + _BMAT + r"\b", re.IGNORECASE)),
    # internal AI-agent planning references.
    ("ai-plan-path", re.compile(r"\.claude/plans/")),
]


# Detection/redaction machinery legitimately CONTAINS the banned patterns
# (a scanner must name what it scans for). Such files are excluded from the
# content scan - exactly as dapcli's rules-as-tests excludes its own hygiene
# files. Matched as a substring of the tracked path.
_SKIP_FILE_MARKERS = (
    "public_readiness_gate",
    "public-readiness",  # autoswe rubric: deny-pattern definitions
    "publication-deny",  # autoswe rubric: deny-pattern definitions
    "redactor",
    "precommit_scanner",
    "check_secrets",
    "test_repo_hygiene",
    "test_journey_synth",  # autoswe redactor test: fixtures are leak inputs by design
    "repo_preflight",
    # sddc-cli IS the detection toolchain, so several of its own files define the
    # very identity/plan patterns the gate looks for (a scanner must name what it
    # scans). Exclude them exactly as the rubric/redactor files above.
    "repo_audit/redact",
    "repo_audit/rules",
    "commands/precommit",
    "test_repo_audit",
)


def _is_detection_file(rel: str) -> bool:
    return any(m in rel for m in _SKIP_FILE_MARKERS)


# Narrow allowlist: an operator-username match is permitted when it is the
# published public marketplace slug ``<operator>/claude-code-recipes`` - a real
# public dependency the appliance documents (the hooks live there). Every other
# operator-username reference still fails the gate.
_RECIPES_SUFFIX = "/claude-code-recipes"


def _allowed(rule: str, line: str, match: re.Match[str]) -> bool:
    if rule == "operator-username" and line[match.end() :].startswith(_RECIPES_SUFFIX):
        return True
    return False


def _tracked_files(path: Path) -> list[str]:
    res = r2r._git(path, "ls-files", check=False)
    tracked = [ln for ln in res.stdout.splitlines() if ln.strip()]
    # Drop tracked-but-gitignored paths: the publish orphan rebuilds with
    # `git add .` (which honors .gitignore), so a gitignored file never ships
    # even though it is still tracked on the source branch. Matching that here
    # keeps preflight aligned with the actual published tree (e.g. autoswe's
    # internal .claude/ + .bmat/ tooling, ignored for publish, kept on private).
    ig = r2r._git(path, "ls-files", "-i", "-c", "--exclude-standard", check=False)
    ignored = {ln for ln in ig.stdout.splitlines() if ln.strip()}
    return [f for f in tracked if f not in ignored]


def _bad_env_files(files: list[str]) -> list[str]:
    """Tracked ``.env*`` profiles (a secret-shaped file class), bar examples."""
    bad = []
    for f in files:
        name = Path(f).name
        if name.startswith(".env") and name not in (".env.example", ".env.sample"):
            bad.append(f)
    return bad


def _tracked_audit_cache(files: list[str]) -> list[str]:
    """Tracked ``.repo-audit/`` files - the audit metadata DB lives only in the
    private monorepo and must never ship in a published repo."""
    return [f for f in files if f == ".repo-audit" or f.startswith(".repo-audit/")]


# Public repos in the sddcinfo org. A published repo may reference these by
# github.com/sddcinfo/<slug> or sddcinfo.github.io/<slug>; a stale or misspelled
# slug (e.g. the old hyphenated ``meeting-scribe``/``auto-sre``/``ppt-craft``)
# 404s for every reader. This is the link class that has bitten us most, so it is
# a hard gate. (Non-sddcinfo links are out of scope here - no network in preflight.)
CANONICAL_PUBLIC_REPOS = frozenset(
    {
        "meetingscribe",
        "autosre",
        "autoswe",
        "dapcli",
        "pptcraft",
        "provisioning",
        "website",
        "sddc-cli",
        "glean-powershell",
    }
)

_SDDCINFO_SLUG = re.compile(r"(?:github\.com/sddcinfo/|sddcinfo\.github\.io/)([A-Za-z0-9._-]+)")
_MD_LINK = re.compile(r"\]\(\s*([^)\s]+?)\s*\)")


def _scan_links(root: Path, files: list[str]) -> list[dict]:
    """Flag stale sddcinfo repo/Pages slugs and broken internal doc links.

    Two fail-closed classes the AI/secret/identity scans never covered:
      * ``github.com/sddcinfo/<slug>`` or ``sddcinfo.github.io/<slug>`` whose slug
        is not a real public repo (the hyphenated-alias 404).
      * a relative markdown link whose target file does not exist in the tree.
    """
    out: list[dict] = []
    for rel in files:
        if not rel.endswith((".md", ".markdown")):
            continue
        fp = root / rel
        try:
            text = fp.read_text(encoding="utf-8")
        except UnicodeDecodeError, OSError:
            continue
        fdir = (root / rel).parent
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in _SDDCINFO_SLUG.finditer(line):
                slug = m.group(1).removesuffix(".git").split("/")[0].split("#")[0]
                if slug and slug not in CANONICAL_PUBLIC_REPOS:
                    out.append(
                        {
                            "file": rel,
                            "line": lineno,
                            "rule": "stale-repo-slug",
                            "text": f"sddcinfo/{slug} is not a public repo",
                        }
                    )
            for m in _MD_LINK.finditer(line):
                tgt = m.group(1)
                if tgt.startswith(("http://", "https://", "mailto:", "tel:", "#", "//")):
                    continue
                tgt = tgt.split("#")[0].split("?")[0].strip()
                if not tgt:
                    continue
                if not (fdir / tgt).exists() and not (root / tgt).exists():
                    out.append(
                        {
                            "file": rel,
                            "line": lineno,
                            "rule": "broken-internal-link",
                            "text": f"missing target: {tgt}",
                        }
                    )
    return out


def _scan_content(path: Path, files: list[str]) -> list[dict]:
    """Return [{file, line, rule, text}] for every operator-identity hit."""
    violations: list[dict] = []
    for rel in files:
        if _is_detection_file(rel):
            continue
        fp = path / rel
        try:
            text = fp.read_text(encoding="utf-8")
        except UnicodeDecodeError, OSError:
            continue  # binary / unreadable - skipped (env-file rule covers names)
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pat in RULES:
                for m in pat.finditer(line):
                    if _allowed(name, line, m):
                        continue
                    violations.append({"file": rel, "line": lineno, "rule": name, "text": line.strip()[:100]})
                    break  # one violation per rule per line is enough
    return violations


@click.command("preflight")
@click.argument(
    "path",
    required=False,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.pass_context
def preflight(ctx: click.Context, path: Path | None) -> None:
    """Scan a repo's tracked files for operator-identity leakage before publish.

    Exit 0 = publish-clean; exit 1 = a leak rule fired. Run on the repo you are
    about to release (the dual-repo publisher invokes it automatically).
    """
    jm = get_json_mode(ctx)
    start = (path or Path.cwd()).resolve()
    res = r2r._git(start, "rev-parse", "--show-toplevel", check=False)
    if res.returncode != 0 or not res.stdout.strip():
        raise SddcError(f"not a git repository: {start}", json_mode=jm)
    root = Path(res.stdout.strip())

    files = _tracked_files(root)
    env_bad = _bad_env_files(files)
    audit_bad = _tracked_audit_cache(files)
    content_bad = _scan_content(root, files)
    link_bad = _scan_links(root, files)

    if jm:
        click.echo(
            json.dumps(
                {
                    "repo": str(root),
                    "tracked_env_files": env_bad,
                    "tracked_audit_cache": audit_bad,
                    "violations": content_bad,
                    "broken_links": link_bad,
                    "clean": not (env_bad or audit_bad or content_bad or link_bad),
                },
                indent=2,
            )
        )
    else:
        click.echo(f"preflight: {root}  ({len(files)} tracked files)")
        if env_bad:
            click.secho("  tracked env/secret profiles (must not be committed):", fg="red")
            for f in env_bad:
                click.echo(f"    {f}")
        if audit_bad:
            click.secho("  tracked .repo-audit/ cache (must not ship publicly):", fg="red")
            for f in audit_bad:
                click.echo(f"    {f}")
        if content_bad:
            click.secho(f"  {len(content_bad)} operator-identity leak(s):", fg="red")
            for v in content_bad[:50]:
                click.echo(f"    {v['file']}:{v['line']}  [{v['rule']}]  {v['text']}")
            if len(content_bad) > 50:
                click.echo(f"    … and {len(content_bad) - 50} more")
        if link_bad:
            click.secho(f"  {len(link_bad)} broken link(s) / stale slug(s):", fg="red")
            for v in link_bad[:50]:
                click.echo(f"    {v['file']}:{v['line']}  [{v['rule']}]  {v['text']}")
            if len(link_bad) > 50:
                click.echo(f"    … and {len(link_bad) - 50} more")
        if not (env_bad or audit_bad or content_bad or link_bad):
            click.secho("  ✓ publish-clean - no operator-identity leakage, no broken links", fg="green")

    if env_bad or audit_bad or content_bad or link_bad:
        ctx.exit(1)
