"""Cloudflare management commands: status, dns, workers, token."""

import os

import click

from sddc.cloudflare import CloudflareError, get_cloudflare_client
from sddc.output import SddcError, get_json_mode, run_service_command, service_output


def _get_client():
    """Get CloudflareClient from environment variables."""
    return get_cloudflare_client()


@click.group()
def cloudflare():
    """Cloudflare management commands for sddc.info."""
    pass


@cloudflare.command()
@click.pass_context
def status(ctx):
    """Verify credentials and show account/zone status."""
    jm = get_json_mode(ctx)
    try:
        client = _get_client()
        data = {}

        user_info = client.verify()
        data["account"] = {
            "email": user_info.get("email", ""),
            "user_id": user_info.get("id", ""),
            "account_id": client.account_id,
        }

        # Zone info
        zone = client.get_zone_info()
        data["zone"] = zone

        service_output(data, jm)

    except CloudflareError as e:
        raise SddcError(str(e), json_mode=jm) from e


# ──────────────────────────────────────────────────────────────────────────
# DNS subcommands
# ──────────────────────────────────────────────────────────────────────────


@cloudflare.group()
def dns():
    """DNS record management for sddc.info."""
    pass


@dns.command(name="list")
@click.option("--type", "record_type", default=None, help="Filter by record type (A, CNAME, TXT, etc.)")
@click.option("--name", default=None, help="Filter by record name")
@click.pass_context
def dns_list(ctx, record_type, name):
    """List DNS records."""

    def _op(client):
        records = client.list_dns_records(type=record_type, name=name)
        return {"records": records}

    run_service_command(ctx, _get_client, _op, CloudflareError)


@dns.command(name="create")
@click.option("--type", "record_type", required=True, help="Record type (A, CNAME, TXT, MX, etc.)")
@click.option("--name", required=True, help="Record name (e.g., 'www' or 'sddc.info')")
@click.option("--content", required=True, help="Record content (IP address, target, etc.)")
@click.option("--proxied/--no-proxied", default=True, help="Enable Cloudflare proxy (default: proxied)")
@click.pass_context
def dns_create(ctx, record_type, name, content, proxied):
    """Create a DNS record."""

    def _op(client):
        record = client.create_dns_record(
            type=record_type,
            name=name,
            content=content,
            proxied=proxied,
        )
        return {"created": record}

    run_service_command(ctx, _get_client, _op, CloudflareError)


@dns.command(name="update")
@click.argument("record_id")
@click.option("--content", default=None, help="New record content")
@click.option("--proxied/--no-proxied", default=None, help="Enable/disable Cloudflare proxy")
@click.pass_context
def dns_update(ctx, record_id, content, proxied):
    """Update a DNS record by ID."""

    def _op(client):
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if proxied is not None:
            kwargs["proxied"] = proxied
        if not kwargs:
            raise CloudflareError("No changes specified. Use --content or --proxied/--no-proxied.")
        record = client.update_dns_record(record_id, **kwargs)
        return {"updated": record}

    run_service_command(ctx, _get_client, _op, CloudflareError)


@dns.command(name="delete")
@click.argument("record_id")
@click.pass_context
def dns_delete(ctx, record_id):
    """Delete a DNS record by ID."""

    def _op(client):
        result = client.delete_dns_record(record_id)
        return result

    run_service_command(ctx, _get_client, _op, CloudflareError)


# ──────────────────────────────────────────────────────────────────────────
# Turnstile subcommands
# ──────────────────────────────────────────────────────────────────────────


@cloudflare.group()
def turnstile():
    """Turnstile CAPTCHA widget management."""
    pass


@turnstile.command(name="list")
@click.pass_context
def turnstile_list(ctx):
    """List Turnstile widgets."""

    def _op(client):
        widgets = client.list_turnstile_widgets()
        return {"widgets": widgets}

    run_service_command(ctx, _get_client, _op, CloudflareError)


@turnstile.command(name="create")
@click.option("--name", required=True, help="Widget name (e.g., 'sddc.info contact form')")
@click.option(
    "--domain",
    "domains",
    multiple=True,
    required=True,
    help="Domain(s) to protect (repeatable, e.g., --domain sddc.info --domain www.sddc.info)",
)
@click.option(
    "--mode",
    type=click.Choice(["managed", "non-interactive", "invisible"]),
    default="managed",
    help="Challenge mode (default: managed)",
)
@click.pass_context
def turnstile_create(ctx, name, domains, mode):
    """Create a Turnstile widget. Outputs sitekey and secret."""

    def _op(client):
        widget = client.create_turnstile_widget(
            name=name,
            domains=list(domains),
            mode=mode,
        )
        return {"created": widget}

    run_service_command(ctx, _get_client, _op, CloudflareError)


@turnstile.command(name="get")
@click.argument("sitekey")
@click.pass_context
def turnstile_get(ctx, sitekey):
    """Get details of a Turnstile widget by sitekey."""

    def _op(client):
        widget = client.get_turnstile_widget(sitekey)
        return widget

    run_service_command(ctx, _get_client, _op, CloudflareError)


@turnstile.command(name="rotate-secret")
@click.argument("sitekey")
@click.option("--no-invalidate", is_flag=True, help="Don't invalidate the old secret immediately (grace period)")
@click.pass_context
def turnstile_rotate(ctx, sitekey, no_invalidate):
    """Rotate the secret key for a Turnstile widget."""

    def _op(client):
        result = client.rotate_turnstile_secret(
            sitekey=sitekey,
            invalidate_immediately=not no_invalidate,
        )
        return {"rotated": result}

    run_service_command(ctx, _get_client, _op, CloudflareError)


@turnstile.command(name="delete")
@click.argument("sitekey")
@click.pass_context
def turnstile_delete(ctx, sitekey):
    """Delete a Turnstile widget by sitekey."""

    def _op(client):
        result = client.delete_turnstile_widget(sitekey)
        return result

    run_service_command(ctx, _get_client, _op, CloudflareError)


# ──────────────────────────────────────────────────────────────────────────
# Workers subcommands
# ──────────────────────────────────────────────────────────────────────────


@cloudflare.group()
def workers():
    """Cloudflare Workers management."""
    pass


@workers.command(name="list")
@click.pass_context
def workers_list(ctx):
    """List Worker scripts."""

    def _op(client):
        scripts = client.list_workers()
        return {"workers": scripts}

    run_service_command(ctx, _get_client, _op, CloudflareError)


# ──────────────────────────────────────────────────────────────────────────
# Token subcommands (scoped Zero Trust token for remote-support provisioning)
# ──────────────────────────────────────────────────────────────────────────


@cloudflare.group()
def token():
    """Scoped Zero Trust API token management (admin box)."""
    pass


@token.command(name="whoami")
@click.pass_context
def token_whoami(ctx):
    """Show which Cloudflare auth mode the Zero Trust client will use."""
    jm = get_json_mode(ctx)
    try:
        from sddc.cloudflare import get_client

        client = get_client()
        service_output(
            {
                "auth_method": client.auth_method,
                "account_id": client.account_id,
                "has_scoped_token": not client.is_global_api_key,
            },
            jm,
        )
    except CloudflareError as e:
        raise SddcError(str(e), json_mode=jm) from e


@token.command(name="mint-support")
@click.option("--yes", is_flag=True, help="Skip confirmation and store the token.")
@click.pass_context
def token_mint_support(ctx, yes):
    """Mint a scoped Zero Trust token from the Global API Key and store it.

    Stores the secret into the age credential store as CLOUDFLARE_API_TOKEN.
    Requires the Global API Key (CLOUDFLARE_API_KEY + CLOUDFLARE_EMAIL) to mint.
    """
    jm = get_json_mode(ctx)
    try:
        from sddc import creds
        from sddc.cloudflare import CFClient
        from sddc.cloudflare.token_mint import TOKEN_NAME, mint_support_token

        client = CFClient(
            api_key=os.environ.get("CLOUDFLARE_API_KEY"),
            api_email=os.environ.get("CLOUDFLARE_EMAIL"),
            force_global_key=True,  # minting requires the Global key, not a token
        )
        if not yes and not jm:
            click.echo(f"About to mint scoped token '{TOKEN_NAME}' and store as CLOUDFLARE_API_TOKEN.")
            click.confirm("Proceed?", abort=True)
        result = mint_support_token(client)
        creds.set_credentials({"CLOUDFLARE_API_TOKEN": result["value"]})
        # Never echo the secret value back.
        service_output(
            {
                "minted": True,
                "id": result["id"],
                "name": result["name"],
                "expires_on": result["expires_on"],
                "permission_groups": result["groups"],
                "stored_as": "CLOUDFLARE_API_TOKEN",
                "note": "Run 'direnv reload' to load the new token into the environment.",
            },
            jm,
        )
    except CloudflareError as e:
        raise SddcError(str(e), json_mode=jm) from e
