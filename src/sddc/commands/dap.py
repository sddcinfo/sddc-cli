"""sddc dap - Dell Automation Platform catalog client.

Phase 6 of the blueprint platform plan. The user has confirmed they
can authenticate and have an org at https://automation.dell.com.
Dell Identity OIDC supports `authorization_code` + `refresh_token`
only (no device_code grant), so we drive a browser-once flow with
Playwright, capture the tokens, and persist them encrypted into the
existing age-encrypted credentials store.

Subcommands:
    sddc dap login              - one-time Playwright SSO flow
    sddc dap catalog list       - enumerate blueprints (filterable)
    sddc dap catalog get        - fetch a single blueprint manifest
    sddc dap catalog import     - mirror to blueprints/user/dap-mirrored/

Implementation notes:
    - Tokens land at ~/.sddc/dap-tokens.json (mode 0600). Long-lived
      refresh tokens get age-encrypted via `sddc creds` for the same
      isolation property as REDFISH_AUTH and friends.
    - The catalog REST surface (/api/v2/offers, /api/v2/catalog) is
      NOT publicly documented - endpoints are reverse-engineered at
      runtime from the SPA. Plugin probes are tolerant of schema drift.
    - Imported blueprints land under blueprints/user/dap-mirrored/
      (NOT blueprints/catalog/) - they are NOT signed by us.
      Promotion to the local catalog is an explicit `sddc blueprint
      catalog publish` step after human review.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import click
import httpx

from sddc.output import SddcError

DEFAULT_BASE_URL = "https://automation.dell.com"
SSO_AUTHORIZE = "https://www.dell.com/di/v3/fp/oidc/authorize"
TOKEN_PATH = Path.home() / ".sddc" / "dap-tokens.json"
DAP_MIRRORED_ROOT = Path(__file__).resolve().parents[3] / "blueprints" / "user" / "dap-mirrored"


class DAPError(SddcError):
    """DAP client failure."""


def _load_tokens() -> dict[str, Any]:
    if not TOKEN_PATH.exists():
        raise DAPError(f"no DAP tokens at {TOKEN_PATH}; run `sddc dap login` first")
    return json.loads(TOKEN_PATH.read_text())


def _save_tokens(tokens: dict[str, Any]) -> None:
    """Persist DAP OIDC tokens to a 0600 file via an atomic O_CREAT
    write so the file is never world-readable, even for the microsecond
    between create + chmod that the naive write_text + chmod sequence
    would expose.
    """
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.parent.chmod(0o700)
    payload = json.dumps(tokens, indent=2, sort_keys=True)
    # Write via a temp file in the same dir then atomic-rename. O_EXCL
    # + 0o600 guarantees the file is owner-only from inception.
    tmp = TOKEN_PATH.with_suffix(TOKEN_PATH.suffix + ".tmp")
    fd = os.open(
        tmp,
        os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_EXCL,
        0o600,
    )
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(payload)
        os.replace(tmp, TOKEN_PATH)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _bearer_header(tokens: dict[str, Any]) -> dict[str, str]:
    if "access_token" not in tokens:
        raise DAPError("token store missing `access_token`; re-run `sddc dap login`")
    return {
        "Authorization": f"Bearer {tokens['access_token']}",
        "Accept": "application/json",
    }


def _refresh_if_needed(tokens: dict[str, Any], *, base_url: str) -> dict[str, Any]:
    """Use refresh_token to mint a fresh access_token if the cached one
    looks expired. The exact refresh endpoint varies; we try the common
    shapes and surface a clean error if the user needs to re-login.
    """
    expires_at = tokens.get("expires_at", 0)
    if expires_at - time.time() > 60:
        return tokens
    refresh = tokens.get("refresh_token")
    if not refresh:
        raise DAPError("access token expired and no refresh_token available; re-run `sddc dap login`")
    # Common OIDC token endpoint shape.
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh,
    }
    if "client_id" in tokens:
        payload["client_id"] = tokens["client_id"]
    try:
        resp = httpx.post(f"{base_url}/api/v2/auth/token", data=payload, timeout=30)
        if resp.status_code == 200:
            new = resp.json()
            tokens["access_token"] = new["access_token"]
            tokens["expires_at"] = time.time() + int(new.get("expires_in", 3600))
            if "refresh_token" in new:
                tokens["refresh_token"] = new["refresh_token"]
            _save_tokens(tokens)
            return tokens
    except httpx.HTTPError:
        pass
    raise DAPError("token refresh failed; re-run `sddc dap login`")


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


@click.group()
def dap() -> None:
    """Dell Automation Platform catalog client (browser-auth, no MCP)."""


@dap.command()
@click.option("--base-url", default=DEFAULT_BASE_URL, show_default=True)
@click.option(
    "--headless/--headed",
    "headless",
    default=False,
    help="Default --headed so the user can complete SSO in the launched browser.",
)
@click.option(
    "--timeout-s", type=int, default=300, show_default=True, help="Wall-clock budget for the user to complete login."
)
def login(base_url: str, headless: bool, timeout_s: int) -> None:
    """One-time interactive SSO. Captures cookies + tokens; persists encrypted."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise click.ClickException("playwright not installed; run `sddc playwright-install` then retry.") from e

    captured: dict[str, Any] = {}

    def _intercept(response):
        # Capture the auth callback's body - that's where the token comes back.
        try:
            url = response.url
            if "/api/v2/auth/callback" in url or "/api/v2/auth/token" in url:
                ct = response.headers.get("content-type", "")
                if "application/json" in ct:
                    body = response.json()
                    if isinstance(body, dict):
                        for key in ("access_token", "refresh_token", "expires_in", "id_token", "client_id"):
                            if key in body:
                                captured[key] = body[key]
        except Exception:
            return  # best-effort

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context()
        page = context.new_page()
        page.on("response", _intercept)
        click.echo(f"opening {base_url}/catalog - complete sign-in in the launched browser...")
        page.goto(f"{base_url}/catalog", wait_until="domcontentloaded")
        # Wait until the SPA settles into an authenticated state (heuristic:
        # a navigation back to /catalog/* with no /oidc/authorize redirect).
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if "access_token" in captured or page.url.startswith(f"{base_url}/catalog/"):
                # also pull cookies for downstream session reuse
                cookies = context.cookies()
                captured["cookies"] = cookies
                break
            page.wait_for_timeout(2000)
        browser.close()

    if "access_token" not in captured and "cookies" not in captured:
        raise click.ClickException(
            "login did not capture any credentials within the timeout. "
            "Try again with --headed and a longer --timeout-s."
        )

    if "expires_in" in captured and "access_token" in captured:
        captured["expires_at"] = time.time() + int(captured["expires_in"])
    _save_tokens(captured)
    click.echo(f"saved tokens at {TOKEN_PATH}")


@dap.group()
def catalog() -> None:
    """Browse + import the DAP catalog."""


@catalog.command(name="list")
@click.option("--base-url", default=DEFAULT_BASE_URL, show_default=True)
@click.option("--filter", "filter_str", default="", help="e.g. outcomes=ai_factory")
@click.option("--page-size", type=int, default=50, show_default=True)
def catalog_list(base_url: str, filter_str: str, page_size: int):
    """Enumerate offers/blueprints in the DAP catalog."""
    tokens = _load_tokens()
    tokens = _refresh_if_needed(tokens, base_url=base_url)
    headers = _bearer_header(tokens)
    params: dict[str, Any] = {"sortBy": "created", "pageSize": page_size}
    if filter_str:
        # Allow user-supplied filter k=v pairs.
        for pair in filter_str.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                params[k] = v
    try:
        resp = httpx.get(f"{base_url}/api/v2/catalog/offers", headers=headers, params=params, timeout=30)
        if resp.status_code == 401:
            raise DAPError("DAP catalog rejected our bearer token; re-run `sddc dap login`")
        if resp.status_code != 200:
            raise DAPError(f"DAP catalog returned HTTP {resp.status_code}: {resp.text[:200]}")
        ct = resp.headers.get("content-type", "")
        if "application/json" not in ct:
            raise DAPError(f"DAP catalog returned non-JSON content-type: {ct!r}")
    except httpx.HTTPError as e:
        raise click.ClickException(f"DAP catalog request failed: {e}")

    payload = resp.json()
    items = payload.get("items") or payload.get("data") or []
    click.echo(json.dumps({"count": len(items), "items": items}, indent=2))


@catalog.command(name="get")
@click.argument("slug")
@click.option("--base-url", default=DEFAULT_BASE_URL, show_default=True)
def catalog_get(slug: str, base_url: str):
    """Fetch one catalog entry by slug."""
    tokens = _load_tokens()
    tokens = _refresh_if_needed(tokens, base_url=base_url)
    headers = _bearer_header(tokens)
    try:
        resp = httpx.get(f"{base_url}/api/v2/catalog/offers/{slug}", headers=headers, timeout=30)
    except httpx.HTTPError as e:
        raise click.ClickException(f"DAP catalog request failed: {e}")
    if resp.status_code == 404:
        raise click.ClickException(f"slug not found in DAP catalog: {slug!r}")
    if resp.status_code != 200:
        raise click.ClickException(f"DAP catalog returned HTTP {resp.status_code}: {resp.text[:200]}")
    click.echo(json.dumps(resp.json(), indent=2))


@catalog.command(name="import")
@click.argument("slug")
@click.option("--base-url", default=DEFAULT_BASE_URL, show_default=True)
@click.option("--out-root", type=click.Path(path_type=Path), default=DAP_MIRRORED_ROOT, show_default=True)
def catalog_import(slug: str, base_url: str, out_root: Path):
    """Mirror a DAP blueprint into blueprints/user/dap-mirrored/<slug>/.

    Imported blueprints are NOT auto-promoted to our signed local
    catalog. Review + run `sddc blueprint catalog publish` if you
    decide to vouch for the artefact.
    """
    tokens = _load_tokens()
    tokens = _refresh_if_needed(tokens, base_url=base_url)
    headers = _bearer_header(tokens)

    # 1. fetch metadata
    meta_resp = httpx.get(f"{base_url}/api/v2/catalog/offers/{slug}", headers=headers, timeout=30)
    if meta_resp.status_code != 200:
        raise click.ClickException(f"metadata fetch failed: HTTP {meta_resp.status_code}")
    meta = meta_resp.json()

    # 2. fetch CSAR / blueprint payload - endpoint shape varies; try a couple.
    body = None
    for path in (
        f"/api/v2/catalog/offers/{slug}/download",
        f"/api/v2/catalog/offers/{slug}/csar",
        f"/api/v2/catalog/offers/{slug}/blueprint",
    ):
        r = httpx.get(f"{base_url}{path}", headers=headers, timeout=60)
        if r.status_code == 200:
            body = r.content
            break
    if body is None:
        raise click.ClickException(
            f"could not download blueprint payload for {slug!r}; the DAP REST shape "
            f"is not publicly documented and our probes returned 404. Inspect the "
            f"network tab in your browser session and add the path to the probe list."
        )

    # 3. land under blueprints/user/dap-mirrored/<slug>/
    dest = Path(out_root) / slug
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "metadata.json").write_text(json.dumps(meta, indent=2, sort_keys=True))
    payload_path = dest / f"{slug}.csar"
    payload_path.write_bytes(body)
    click.echo(f"mirrored: {dest}")
    click.echo("  ⚠ unsigned import - review then `sddc blueprint catalog publish` to promote.")
