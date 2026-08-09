"""sddc dapo bootstrap-customer-admin-client.

Provisions a customer-org admin API client (Path D, 2026-05-19).

DAP 2.0.0.1 ships without an operator-usable admin API client in the
customer org. Bearer tokens minted from the system bootstrap-client
live in ``org=internal`` and are rejected by the orchestrator's
session-svc with ``user org id do not match orchestrator org id``.

This subcommand walks the only chain that actually produces a
customer-org credential without manual SaaS-portal steps:

  1. Browser-style OIDC login as admin/<DAPO_ADMIN_PASSWORD> against
     the portal Keycloak - yields a session.id JWT whose ``org_id``
     claim is the customer org.
  2. Decode the JWT in-place; pull the ``csrf`` claim. The Lua filter
     on dap-portal nginx validates state-changing requests against
     this CSRF value - sourced from the session.id JWT, NOT from any
     response header.
  3. POST /api/v1/iam/clients with role_ids → client is created
     ``status=disabled`` regardless of input.
  4. PATCH /api/v1/iam/clients/<id> with ``{enabled, roles[],
     description}`` flips status to enabled. The ``description`` field
     is MANDATORY - iam-mgmt-svc nil-deref panics if it is missing
     (DAP 2.0.0.1 upstream bug; file with Dell).
  5. POST /api/v1/iam/clients/<id>/generate-secret returns the
     plaintext secret as ``{"response": "<base64-ish>"}``.

The minted Bearer is presented for paste into the age store
(``sddc creds set DAPO_API_CLIENT_ID`` etc.). Idempotent: if the named
client already exists, the command short-circuits and re-runs
generate-secret to rotate.

API contract gotchas (encoded as constants below so the docstring and
the code can't drift):

- Bearer tokens are sent via ``Cookie: session.id=<jwt>``, NOT via
  ``Authorization: Bearer <jwt>``. The orchestrator's session-svc
  base64-decodes the raw header value; the literal ``Bearer `` prefix
  trips at byte 6.
- The plaintext secret returned by generate-secret contains ``+``,
  ``/``, ``=`` - every token-mint must URL-encode them, never raw -d.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.parse

import click
import httpx

from sddc.config import load_cluster_config
from sddc.creds import get_credential, set_credentials
from sddc.output import SddcError

from ._core import DEFAULT_DAP_CLUSTER

# Customer-org predefined role IDs (DAP 2.0.0.1, dap-staging realm).
# These are stable within a cluster realm - confirmed via
# GET /api/v1/iam/roles. Hardcoded here so the bootstrap command works
# without first having an admin client.
ORCH_ADMIN_ROLE = "e340c105-6d34-447b-9bd1-82682fec803f"
PORTAL_ADMIN_ROLE = "9250d503-cece-4e66-bfef-5e0119d8b00c"

DEFAULT_CLIENT_NAME = "sddc-dapo-admin"
DEFAULT_DESCRIPTION = "sddc-cli administrative client (Path D)"
CRED_EXP_DAYS = 365


def _state_for(landing_path: str = "/home") -> str:
    """Encode *landing_path* the way the portal callback expects.

    The callback decodes ``state`` as base64; sending raw URL-encoded
    ``%2Fhome`` causes the callback to mis-decode and bounce to
    dell.com. Match the SPA's encoding exactly.
    """
    b64 = base64.b64encode(landing_path.encode()).decode().rstrip("=")
    return urllib.parse.quote(b64 + "=" if landing_path else b64)


def _decode_jwt_payload(jwt: str) -> dict:
    """Decode the JWT payload to a dict (no signature verify)."""
    _, payload_b64, _ = jwt.split(".")
    payload_b64 += "=" * (-len(payload_b64) % 4)
    return json.loads(base64.urlsafe_b64decode(payload_b64).decode())


_REALM_RE = re.compile(r"/auth/realms/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/")


def _discover_realm_uuid(portal_url: str, orch_url: str, *, insecure: bool, timeout: float) -> str:
    """Probe public endpoints to discover the customer realm UUID.

    The orchestrator root path 302s to the portal's OIDC auth URL,
    which carries the customer realm UUID as a path segment. The
    portal's own ``/api/v2/auth/details`` returns an ``x-login-url``
    header with the same UUID when called unauthenticated. Both are
    public surfaces, so a fresh install can self-discover its realm.
    """
    with httpx.Client(verify=not insecure, timeout=timeout, follow_redirects=False) as cx:
        # Path 1: orchestrator root -> 302 to portal OIDC with realm in path.
        try:
            r = cx.get(orch_url + "/", follow_redirects=False)
            loc = r.headers.get("location", "")
            m = _REALM_RE.search(loc)
            if m:
                return m.group(1)
        except httpx.HTTPError:
            pass

        # Path 2: portal /api/v2/auth/details -> 401 with x-login-url header.
        try:
            r = cx.get(portal_url + "/api/v2/auth/details")
            login_url = r.headers.get("x-login-url", "")
            m = _REALM_RE.search(login_url)
            if m:
                return m.group(1)
        except httpx.HTTPError:
            pass

    raise SddcError(
        f"could not discover realm UUID from {orch_url}/ or {portal_url}/api/v2/auth/details - is the portal reachable?"
    )


def _portal_oidc_login(
    portal_url: str,
    username: str,
    password: str,
    *,
    orch_url: str | None = None,
    insecure: bool = True,
    timeout: float = 30.0,
) -> tuple[httpx.Cookies, str, str]:
    """Walk the OIDC code flow.

    Returns ``(cookies, csrf_claim, org_id_claim)``. The csrf and
    org_id are pulled from the resulting session.id JWT - the same
    JWT the SPA uses for state-changing requests.
    """
    realm = _discover_realm_uuid(
        portal_url,
        orch_url or portal_url.replace("dap-portal", "dap-orchestrator"),
        insecure=insecure,
        timeout=timeout,
    )
    state = _state_for("/home")
    auth_url = (
        f"{portal_url}/auth/realms/{realm}/protocol/openid-connect/auth"
        f"?client_id=auth-client&redirect_uri={portal_url}/api/v2/auth/callback"
        f"&response_type=code&scope=openid+profile&state={state}"
    )
    with httpx.Client(verify=not insecure, timeout=timeout, follow_redirects=True) as cx:
        r = cx.get(auth_url)
        form = re.search(rb'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', r.content)
        if not form:
            # Don't surface the body - it can contain stateful auth
            # artifacts (session_code, tab_id, redirect URIs) that the
            # operator does not need for debugging and that we should
            # not park in shell error logs.
            raise SddcError(
                "could not find Keycloak login form on portal "
                f"(realm changed? final url host: "
                f"{getattr(r.url, 'host', '<unknown>')}, status: {r.status_code})"
            )
        action = form.group(1).decode().replace("&amp;", "&")
        if action.startswith("/"):
            action = portal_url + action

        r = cx.post(
            action,
            data={"username": username, "password": password, "credentialId": ""},
        )
        if "/home" not in str(r.url) and "/portal" not in str(r.url):
            # Surface the Keycloak feedback so the operator can tell
            # password-wrong / locked / eula apart from network glitches.
            kc_err = re.search(
                rb"(?:kc-feedback-text|alert-text)[^>]*>\s*([^<]+)",
                r.content,
            )
            hint = kc_err.group(1).decode(errors="replace").strip() if kc_err else None
            raise SddcError(
                f"portal OIDC login failed at {r.url}: "
                f"{hint or f'no Keycloak feedback parsed (status={r.status_code})'}"
            )

        sess = cx.cookies.get("session.id")
        if not sess:
            raise SddcError("portal login appeared to succeed but no session.id cookie was set")
        claims = _decode_jwt_payload(sess)
        org_id = claims.get("org_id")
        csrf = claims.get("csrf")
        if not org_id or not csrf:
            raise SddcError(f"session.id JWT missing required claims: have {sorted(claims)}")
        return cx.cookies, csrf, org_id


def _iam_client(
    cookies: httpx.Cookies, csrf: str, portal_url: str, *, insecure: bool = True, timeout: float = 30.0
) -> httpx.Client:
    """httpx.Client preconfigured with the portal session cookie + CSRF."""
    return httpx.Client(
        base_url=portal_url,
        cookies=cookies,
        headers={"CSRF-Token": csrf, "Accept": "application/json"},
        verify=not insecure,
        timeout=timeout,
    )


def _find_existing_client(cx: httpx.Client, name: str) -> dict | None:
    """Look up a client by name; return its row or None."""
    r = cx.get("/api/v1/iam/clients?offset=0&limit=500")
    if r.status_code != 200:
        raise SddcError(f"GET /api/v1/iam/clients failed: HTTP {r.status_code} {r.text[:200]}")
    for c in r.json().get("results", []) or []:
        if c.get("name") == name:
            return c
    return None


def _create_client(cx: httpx.Client, name: str, description: str, role_ids: list[str]) -> str:
    """POST /api/v1/iam/clients; return new client id."""
    r = cx.post(
        "/api/v1/iam/clients",
        json={
            "name": name,
            "description": description,
            "credentials_expiration_days": CRED_EXP_DAYS,
            "role_ids": role_ids,
        },
    )
    if r.status_code not in (200, 201):
        raise SddcError(f"create client failed: HTTP {r.status_code} {r.text[:400]}")
    return r.json()["id"]


def _enable_client(cx: httpx.Client, client_id: str, role_ids: list[str], description: str) -> None:
    """PATCH /api/v1/iam/clients/<id> with enabled=true.

    ``description`` is MANDATORY in the body - without it iam-mgmt-svc
    nil-deref panics (DAP 2.0.0.1 chart bug).
    """
    r = cx.patch(
        f"/api/v1/iam/clients/{client_id}",
        json={
            "enabled": True,
            "roles": role_ids,
            "description": description,
        },
    )
    if r.status_code not in (200, 204):
        raise SddcError(f"enable client failed: HTTP {r.status_code} {r.text[:400]}")


def _generate_secret(cx: httpx.Client, client_id: str) -> str:
    """POST /api/v1/iam/clients/<id>/generate-secret; return plaintext."""
    r = cx.post(
        f"/api/v1/iam/clients/{client_id}/generate-secret",
        json={"credentials_expiration_days": CRED_EXP_DAYS},
    )
    if r.status_code not in (200, 201):
        raise SddcError(f"generate-secret failed: HTTP {r.status_code} {r.text[:400]}")
    body = r.json()
    secret = body.get("response") or body.get("secret") or body.get("client_secret")
    if not secret:
        raise SddcError(f"generate-secret returned no secret-bearing field: {body}")
    return secret


def _verify_token(
    portal_url: str, orch_url: str, client_id: str, client_secret: str, org_id: str, *, insecure: bool = True
) -> tuple[bool, str]:
    """Mint a Bearer with the new creds and probe /api/v3.1/plugins.

    Returns (ok, message). Token is sent via Cookie not Authorization
    (orchestrator session-svc bug: base64-decodes the raw header value
    and trips at the space in ``Bearer ``).
    """
    with httpx.Client(verify=not insecure, timeout=30) as cx:
        tr = cx.post(
            f"{portal_url}/api/v1/oidc/token",
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
                "org_id": org_id,
            },
        )
        if tr.status_code != 200:
            return False, f"token mint failed: HTTP {tr.status_code} {tr.text[:200]}"
        token = tr.json().get("access_token")
        if not token:
            return False, f"no access_token in mint response: {tr.text[:200]}"

        # Probe Cloudify Manager API
        pr = cx.get(
            f"{orch_url}/api/v3.1/plugins?_size=1",
            headers={"Cookie": f"session.id={token}"},
        )
        if pr.status_code != 200:
            return False, f"orchestrator probe failed: HTTP {pr.status_code} {pr.text[:200]}"
        return True, f"orchestrator returned {len(pr.json().get('items', []))} plugin(s)"


def provision_customer_admin_client(
    portal_url: str,
    orch_url: str,
    admin_username: str,
    admin_password: str,
    *,
    client_name: str = DEFAULT_CLIENT_NAME,
    description: str = DEFAULT_DESCRIPTION,
    role_ids: list[str] | None = None,
    insecure: bool = True,
) -> tuple[str, str, str, str]:
    """Run the full Path D flow.

    Returns ``(client_id, client_secret, org_id, verify_msg)``.
    The org_id is the customer realm UUID, extracted from the admin
    user's session.id JWT during OIDC login.

    Idempotent: if a client of the given name already exists, its
    secret is rotated via generate-secret and the existing id is
    reused.
    """
    roles = role_ids or [ORCH_ADMIN_ROLE, PORTAL_ADMIN_ROLE]

    # Keycloak session_code expires fast and the SPA-style redirect can
    # bounce to dell.com on a stale session. Retry the OIDC walk a few
    # times before giving up - each attempt opens a fresh client.
    last_err: SddcError | None = None
    cookies = csrf = org_id = None
    for attempt in range(1, 6):
        try:
            cookies, csrf, org_id = _portal_oidc_login(
                portal_url,
                admin_username,
                admin_password,
                orch_url=orch_url,
                insecure=insecure,
            )
            break
        except SddcError as e:
            last_err = e
            if attempt == 5:
                raise
    if cookies is None or csrf is None or org_id is None:
        raise last_err or SddcError("OIDC login retry loop exited without result")

    with _iam_client(cookies, csrf, portal_url, insecure=insecure) as cx:
        existing = _find_existing_client(cx, client_name)
        if existing:
            client_id = existing["id"]
            if existing.get("status") != "enabled":
                _enable_client(cx, client_id, roles, description)
        else:
            client_id = _create_client(cx, client_name, description, roles)
            _enable_client(cx, client_id, roles, description)

        secret = _generate_secret(cx, client_id)

    ok, msg = _verify_token(portal_url, orch_url, client_id, secret, org_id, insecure=insecure)
    if not ok:
        raise SddcError(f"client provisioned but verify failed: {msg}")
    return client_id, secret, org_id, msg


def register(dapo_group: click.Group) -> None:
    """Register ``sddc dapo bootstrap-customer-admin-client`` on the group."""

    @dapo_group.command(name="bootstrap-customer-admin-client")
    @click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
    @click.option(
        "--name", "client_name", default=DEFAULT_CLIENT_NAME, show_default=True, help="Display name for the new client."
    )
    @click.option("--username", "admin_username", default="admin", show_default=True, help="DAP admin username.")
    @click.option("--insecure/--secure", default=True, help="Skip TLS verify (self-signed sddc-dap CA).")
    def bootstrap_customer_admin_client(cluster: str, client_name: str, admin_username: str, insecure: bool) -> None:
        """Provision a customer-org admin API client (Path D).

        Walks the OIDC login chain as <admin>/<DAPO_ADMIN_PASSWORD>,
        creates or rotates the named client via the iam-mgmt-svc REST
        API, persists the new credentials DIRECTLY into the age store
        (encrypted at rest), and verifies the resulting Bearer against
        the orchestrator's Cloudify Manager API.

        The plaintext client_secret is NEVER echoed to stdout - that
        would leak it into terminal scrollback, tmux logs, and any
        captured CI artifacts. The only place it lands is
        ``.credentials.env.age`` (encrypted) and at runtime in memory
        of processes that explicitly resolve it.
        """
        config = load_cluster_config(cluster=cluster)
        domain = config.get("cluster", {}).get("domain", "sddc.info")
        portal_url = f"https://dap-portal.{domain}"
        orch_url = f"https://dap-orchestrator.{domain}"
        password = get_credential("DAPO_ADMIN_PASSWORD")
        if not password:
            raise SddcError("DAPO_ADMIN_PASSWORD not set in age store - `sddc creds set` it.")

        click.echo(f"=== bootstrap-customer-admin-client ({cluster}) ===")
        click.echo(f"  portal:  {portal_url}")
        click.echo(f"  user:    {admin_username}")
        click.echo(f"  client:  {client_name}")
        click.echo("")

        client_id, secret, org_id, verify_msg = provision_customer_admin_client(
            portal_url=portal_url,
            orch_url=orch_url,
            admin_username=admin_username,
            admin_password=password,
            client_name=client_name,
            insecure=insecure,
        )

        # Persist directly into the age-encrypted credential store.
        # `set_credentials` writes via a temp file that is unlinked, so
        # the plaintext never lives in the repo tree.
        set_credentials(
            {
                "DAPO_API_CLIENT_ID": client_id,
                "DAPO_API_CLIENT_SECRET": secret,
                "DAPO_API_ORG_ID": org_id,
            }
        )

        click.echo("=== success ===")
        click.echo(f"  client_id:    {client_id}")
        click.echo(f"  org_id:       {org_id}")
        click.echo("  client_secret: <persisted to age store, NOT printed>")
        click.echo(f"  verify:       {verify_msg}")
        click.echo("")
        click.echo("Credentials are now in the encrypted age store at")
        click.echo("  .credentials.env.age (key: DAPO_API_CLIENT_SECRET).")
        click.echo("Other sddc dapo subcommands resolve them automatically.")
