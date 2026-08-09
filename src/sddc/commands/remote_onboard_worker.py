"""``sddc remote onboard-worker``: the zero-credential onboarding Worker.

Extracted from ``commands/remote.py`` (1000-line ceiling). The group is defined
here and attached to the ``remote`` group in ``remote.py`` via ``add_command``.
``_load_creds`` / ``_mgr`` are imported lazily from ``remote`` inside the command
so there is no import-time cycle (remote.py imports this module at load).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import click

from sddc.remote import paths

ONBOARD_WORKER_NAME = "sddc-onboard"
ONBOARD_HOSTNAME = "onboard.sddc.info"


@click.group("onboard-worker")
def onboard_worker_grp():
    """The zero-credential onboarding Worker (admin box only)."""


@onboard_worker_grp.command("deploy")
@click.option("--name", default=ONBOARD_WORKER_NAME, help="Worker script name.")
@click.option("--hostname", default=ONBOARD_HOSTNAME, help="Public onboarding hostname (custom domain).")
@click.option("--zone", default="sddc.info", help="Zone hosting the onboarding + rs records.")
@click.option("--dev-subdomain", is_flag=True, help="Also enable the workers.dev subdomain (testing only).")
def onboard_worker_deploy(name: str, hostname: str, zone: str, dev_subdomain: bool):
    """Deploy/refresh the onboarding Worker + bind it to the public hostname.

    Uses the Global API Key (admin box) for Worker + domain management; the
    Worker's own runtime credential is a freshly-minted SCOPED token (tunnel +
    Access + DNS for the zone), set as the CF_TOKEN secret. Outward-facing: this
    creates/updates a Worker + a custom domain in the Cloudflare account.
    """
    import httpx

    from sddc import creds
    from sddc.cloudflare import CFClient
    from sddc.cloudflare.token_mint import mint_support_token
    from sddc.commands.remote import _load_creds, _mgr
    from sddc.remote import admin as admin_mod
    from sddc.remote import enroll

    _load_creds()
    gclient = CFClient(
        api_key=os.environ.get("CLOUDFLARE_API_KEY"),
        api_email=os.environ.get("CLOUDFLARE_EMAIL"),
        force_global_key=True,
    )
    account_id = gclient.require_account_id()
    zone_id = gclient.get_zone_id(zone)

    # Prereqs the Worker references at runtime.
    mgr = _mgr()
    token_id, new_creds = enroll.ensure_connect_token(mgr)
    if new_creds:
        creds.set_credentials(new_creds)
    admin_pub = admin_mod.ensure_admin_key()

    # The only credential the Worker holds: a scoped token incl. DNS for the zone.
    scoped = mint_support_token(gclient, zone_id=zone_id)

    script = (Path(__file__).resolve().parent.parent / "remote" / "onboard_worker.js").read_text()
    metadata = {
        "main_module": "worker.js",
        "compatibility_date": "2024-11-01",
        "bindings": [
            {"type": "plain_text", "name": "ACCOUNT_ID", "text": account_id},
            {"type": "plain_text", "name": "ZONE_ID", "text": zone_id},
            {"type": "plain_text", "name": "CONNECT_TOKEN_ID", "text": token_id},
            {"type": "plain_text", "name": "ADMIN_PUBKEY", "text": admin_pub.strip()},
            {"type": "plain_text", "name": "RS_SUFFIX", "text": enroll.RS_SUFFIX},
            {"type": "plain_text", "name": "SSHD_PORT", "text": str(paths.SUPPORT_SSHD_PORT)},
            {"type": "secret_text", "name": "CF_TOKEN", "text": scoped["value"]},
        ],
    }
    base = str(gclient.sdk.base_url).rstrip("/")
    auth = gclient.get_auth_headers()
    put = httpx.put(
        f"{base}/accounts/{account_id}/workers/scripts/{name}",
        headers=auth,
        files={
            "metadata": (None, json.dumps(metadata), "application/json"),
            "worker.js": ("worker.js", script, "application/javascript+module"),
        },
        timeout=60.0,
    )
    if not put.json().get("success", False):
        raise click.ClickException(f"worker upload failed: {put.json().get('errors')}")

    # Bind the public hostname via Workers Custom Domains (manages DNS + route).
    dom = httpx.put(
        f"{base}/accounts/{account_id}/workers/domains",
        headers={**auth, "Content-Type": "application/json"},
        json={"environment": "production", "hostname": hostname, "service": name, "zone_id": zone_id},
        timeout=30.0,
    )
    domain_ok = bool(dom.json().get("success", False))

    if dev_subdomain:
        httpx.post(
            f"{base}/accounts/{account_id}/workers/scripts/{name}/subdomain",
            headers={**auth, "Content-Type": "application/json"},
            json={"enabled": True},
            timeout=30.0,
        )

    click.echo(
        json.dumps(
            {
                "deployed": name,
                "url": f"https://{hostname}/onboard",
                "healthz": f"https://{hostname}/healthz",
                "custom_domain_bound": domain_ok,
                "scoped_token_groups": scoped["groups"],
                "note": "boxes self-onboard here on bootstrap; onboarding grants no access.",
            },
            indent=2,
        )
    )
