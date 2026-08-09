"""HuggingFace Hub operations (model download, cache inspection, pinned-commit
verification).

Wraps ``huggingface_hub`` so every repo-wide HF action goes through a
single sddc subcommand - ``sddc hf download`` / ``sddc hf list`` -
rather than bare ``hf`` / ``huggingface-cli`` invocations or ad-hoc
``python -c "snapshot_download(...)"`` snippets.

``sddc hf manifest`` / ``sddc hf verify`` are reproducibility infrastructure: a
model repo is pinned to a commit, a content manifest is generated once and
committed alongside the pipeline that consumes it, and any later pull can be
checked byte-exact against that manifest rather than trusted on faith. These
two talk to the HF REST API directly (not through ``huggingface_hub``) since
they need the raw tree listing and per-file content hashes, not a download.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote

import click
import httpx

# Conventional location on the GB10 dev box when HF_HOME / HF_HUB_CACHE
# are not set. Matches the pre-existing cache populated by earlier
# manual `hf download --cache-dir /data/huggingface` runs.
GB10_DEFAULT_HUB_CACHE = Path("/data/huggingface/hub")


def _default_cache_dir() -> str | None:
    """Resolve the hub cache dir the same way huggingface_hub would,
    with one extra fallback: the GB10 ``/data/huggingface/hub`` tree.
    """
    if hub_cache := os.environ.get("HF_HUB_CACHE"):
        return hub_cache
    if hf_home := os.environ.get("HF_HOME"):
        return str(Path(hf_home) / "hub")
    if GB10_DEFAULT_HUB_CACHE.is_dir():
        return str(GB10_DEFAULT_HUB_CACHE)
    return None


def _require_hf_hub():
    try:
        import huggingface_hub  # noqa: F401
    except ImportError as e:
        raise click.ClickException(
            "huggingface_hub is not installed in the sddc interpreter. "
            "Install it into the same python that runs `sddc`:\n"
            f"  {_pip_exe()} install huggingface-hub"
        ) from e


def _pip_exe() -> str:
    import sys

    return str(Path(sys.executable).with_name("pip"))


@click.group("hf")
def hf() -> None:
    """HuggingFace Hub operations (model download, cache management)."""


@hf.command("download")
@click.argument("repos", nargs=-1, required=True)
@click.option(
    "--cache-dir",
    default=None,
    help="Hub cache dir. Defaults to $HF_HUB_CACHE, $HF_HOME/hub, or /data/huggingface/hub.",
)
@click.option("--revision", default=None, help="Git revision (branch/tag/sha).")
@click.option(
    "--include",
    "allow",
    multiple=True,
    help="Only download files matching this glob (repeatable).",
)
@click.option(
    "--exclude",
    "ignore",
    multiple=True,
    help="Skip files matching this glob (repeatable).",
)
@click.option(
    "--workers",
    type=int,
    default=2,
    show_default=True,
    help="Number of repos to download in parallel.",
)
@click.option(
    "--max-workers-per-repo",
    type=int,
    default=None,
    help="Threads per repo for file transfer (passed to snapshot_download).",
)
def download(
    repos: tuple[str, ...],
    cache_dir: str | None,
    revision: str | None,
    allow: tuple[str, ...],
    ignore: tuple[str, ...],
    workers: int,
    max_workers_per_repo: int | None,
) -> None:
    """Download one or more HuggingFace repos into the hub cache.

    \b
    Examples:
      sddc hf download Qwen/Qwen3.6-35B-A3B
      sddc hf download Qwen/Qwen3.6-35B-A3B Qwen/Qwen3.6-35B-A3B-FP8
      sddc hf download meta-llama/Llama-3-8B --include "*.safetensors"
    """
    _require_hf_hub()
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import HfHubHTTPError

    target = cache_dir or _default_cache_dir()
    click.echo(f"cache_dir: {target or '<huggingface_hub default>'}")
    click.echo(f"repos:     {', '.join(repos)}")
    click.echo(f"workers:   {workers}")

    def _one(repo: str) -> tuple[str, str | None, str | None]:
        try:
            kwargs: dict = {
                "repo_id": repo,
                "cache_dir": target,
                "revision": revision,
                "allow_patterns": list(allow) or None,
                "ignore_patterns": list(ignore) or None,
            }
            if max_workers_per_repo is not None:
                kwargs["max_workers"] = max_workers_per_repo
            path = snapshot_download(**kwargs)
            return repo, path, None
        except HfHubHTTPError as e:
            status = getattr(e.response, "status_code", "?") if getattr(e, "response", None) else "?"
            return repo, None, f"HTTP {status}: {e}"
        except Exception as e:
            return repo, None, f"{type(e).__name__}: {e}"

    failures: list[tuple[str, str]] = []
    n_workers = max(1, min(workers, len(repos)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as pool:
        for repo, path, err in pool.map(_one, repos):
            if err:
                click.echo(click.style(f"  FAIL  {repo}: {err}", fg="red"), err=True)
                failures.append((repo, err))
            else:
                click.echo(click.style(f"  OK    {repo} -> {path}", fg="green"))

    if failures:
        raise click.ClickException(f"{len(failures)} repo(s) failed to download.")


@hf.command("list")
@click.option(
    "--cache-dir",
    default=None,
    help="Hub cache dir (same resolution as `sddc hf download`).",
)
def list_cache(cache_dir: str | None) -> None:
    """List locally cached HuggingFace repos with sizes."""
    _require_hf_hub()
    from huggingface_hub import scan_cache_dir

    target = cache_dir or _default_cache_dir()
    info = scan_cache_dir(cache_dir=target)
    if not info.repos:
        click.echo(f"(no repos found in {target or '<default>'})")
        return

    click.echo(f"{'SIZE':>10}  {'FILES':>6}  REPO")
    for repo in sorted(info.repos, key=lambda r: r.repo_id):
        size_gb = repo.size_on_disk / (1024**3)
        click.echo(f"{size_gb:>9.2f}G  {repo.nb_files:>6}  {repo.repo_id}")
    total_gb = info.size_on_disk / (1024**3)
    click.echo("-" * 32)
    click.echo(f"{total_gb:>9.2f}G  total across {len(info.repos)} repo(s)")


# ---------------------------------------------------------------------------
# manifest / verify: pinned-commit content manifests for reproducible pulls
# ---------------------------------------------------------------------------

_HF_BASE = "https://huggingface.co"
_HASH_CHUNK_SIZE = 1 << 20


def _hf_headers() -> dict[str, str]:
    """Bearer auth for gated/private repos. This module talks to the REST API
    directly rather than through huggingface_hub, so it has to read the token
    itself; mirrors huggingface_hub's own HF_TOKEN convention."""
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _tree_url(repo: str, commit: str) -> str:
    return f"{_HF_BASE}/api/models/{quote(repo, safe='/')}/tree/{quote(commit, safe='/')}"


def _resolve_url(repo: str, commit: str, path: str) -> str:
    return f"{_HF_BASE}/{quote(repo, safe='/')}/resolve/{quote(commit, safe='/')}/{quote(path, safe='/')}"


def _fetch_tree(repo: str, commit: str) -> list[dict]:
    """Fetch every tree entry for repo@commit from the HF tree API.

    Paginates via the ``Link: rel="next"`` header (httpx parses it into
    ``response.links``) until the API stops returning one, so repos with more
    entries than a single page holds are still covered in full.
    """
    entries: list[dict] = []
    with httpx.Client(timeout=60.0, follow_redirects=True, headers=_hf_headers()) as client:
        url: str | None = _tree_url(repo, commit)
        params: dict[str, str] | None = {"recursive": "true", "expand": "true"}
        while url:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            entries.extend(resp.json())
            next_link = resp.links.get("next")
            url = next_link["url"] if next_link else None
            params = None  # the next-page URL already carries the full query
    return entries


def _fetch_file_bytes(repo: str, commit: str, path: str) -> bytes:
    """Fetch one file's content at the pinned commit.

    Used only for non-LFS entries: the tree API's ``oid`` for those is a git
    blob sha1, not a content sha256, so the only way to get a content hash is
    to fetch the bytes and hash them locally. These are the small config /
    tokenizer / README files a model repo carries alongside its LFS weights.
    """
    with httpx.Client(timeout=60.0, follow_redirects=True, headers=_hf_headers()) as client:
        resp = client.get(_resolve_url(repo, commit, path))
        resp.raise_for_status()
        return resp.content


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_HASH_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


@hf.command("manifest")
@click.argument("repo")
@click.option(
    "--commit",
    required=True,
    help="Commit SHA to pin. The tree is queried, and every file is hashed, at this exact revision.",
)
@click.option(
    "--out",
    "out_path",
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Where to write the JSON manifest.",
)
def manifest(repo: str, commit: str, out_path: Path) -> None:
    """Generate a pinned-commit content manifest for a HF repo.

    Walks the repo tree at --commit via the HF tree API and records every
    file's content sha256: LFS files report it directly (``lfs.sha256``); small
    regular files (config/tokenizer json, README, .gitattributes) have no
    content hash in the tree listing, so each is fetched at the pinned commit
    and hashed locally. The manifest is written sorted by path so re-running it
    against the same commit reproduces an identical file, and ``sddc hf
    verify`` can later check a downloaded snapshot against it byte-exact.

    \b
    Example:
      sddc hf manifest black-forest-labs/FLUX.1-dev --commit 0f5f6d6 \\
          --out flux1-dev.snapshot.json
    """
    click.echo(f"repo:   {repo}")
    click.echo(f"commit: {commit}")

    file_entries = [e for e in _fetch_tree(repo, commit) if e.get("type") == "file"]
    click.echo(f"tree:   {len(file_entries)} file(s)")

    records: list[dict] = []
    for entry in file_entries:
        path = entry["path"]
        lfs = entry.get("lfs")
        if lfs:
            records.append(
                {"path": path, "size": lfs["size"], "sha256": (lfs.get("sha256") or lfs["oid"]).removeprefix("sha256:")}
            )
            continue
        content = _fetch_file_bytes(repo, commit, path)
        records.append({"path": path, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})
        click.echo(f"  hashed {path} ({len(content)} bytes)")

    records.sort(key=lambda r: r["path"])
    data = {"repo": repo, "commit": commit, "file_count": len(records), "files": records}

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    click.echo(click.style(f"wrote {out_path} ({len(records)} file(s))", fg="green"))


@hf.command("verify")
@click.argument("local_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--manifest",
    "manifest_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Manifest JSON produced by `sddc hf manifest`.",
)
def verify(local_dir: Path, manifest_path: Path) -> None:
    """Verify a local snapshot is byte-exact to a pinned manifest.

    Refuses (non-zero exit) on any discrepancy: a manifest file missing on
    disk, a local file the manifest doesn't know about, or a size / sha256
    mismatch. Success means every manifest entry is present locally with a
    matching size and sha256, and nothing extra is present either - the
    directory is bit-for-bit reproducible from the commit the manifest pinned.
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected: dict[str, dict] = {f["path"]: f for f in data["files"]}
    local: dict[str, Path] = {p.relative_to(local_dir).as_posix(): p for p in local_dir.rglob("*") if p.is_file()}

    missing = sorted(set(expected) - set(local))
    extra = sorted(set(local) - set(expected))
    mismatched: list[str] = []
    for path in sorted(set(expected) & set(local)):
        record = expected[path]
        actual_path = local[path]
        actual_size = actual_path.stat().st_size
        if actual_size != record["size"]:
            mismatched.append(f"{path}: size mismatch (expected {record['size']}, got {actual_size})")
            continue
        actual_sha = _sha256_file(actual_path)
        if actual_sha != record["sha256"]:
            mismatched.append(f"{path}: sha256 mismatch (expected {record['sha256']}, got {actual_sha})")

    click.echo(f"repo:     {data.get('repo', '?')}")
    click.echo(f"commit:   {data.get('commit', '?')}")
    click.echo(f"expected: {len(expected)} file(s)")
    click.echo(f"local:    {len(local)} file(s)")

    for path in missing:
        click.echo(click.style(f"  MISSING  {path}", fg="red"), err=True)
    for path in extra:
        click.echo(click.style(f"  EXTRA    {path}", fg="red"), err=True)
    for msg in mismatched:
        click.echo(click.style(f"  MISMATCH {msg}", fg="red"), err=True)

    if missing or extra or mismatched:
        raise click.ClickException(
            f"verification FAILED: {len(missing)} missing, {len(extra)} extra, {len(mismatched)} mismatched."
        )
    click.echo(click.style(f"OK: {local_dir} is byte-exact to the manifest.", fg="green"))
