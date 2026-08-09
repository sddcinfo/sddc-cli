"""``sddc aigw up`` - deploy/reconcile the LiteLLM gateway. Idempotent."""

from __future__ import annotations

import click

from sddc.commands.aigw import _core as c
from sddc.commands.aigw._group import aigw


@aigw.command("up")
def up() -> None:
    """Deploy the AI gateway (LiteLLM -> vLLM, traces -> Langfuse). Idempotent."""
    creds = c.required_creds()  # raises if Langfuse creds are absent
    ca = c.ca_pem()

    # Namespace first (configmaps/secret need it to exist).
    c.kubectl("create", "namespace", c.NS, "--dry-run=client", "-o", "yaml")
    c.apply_file(c.data_dir() / "deploy.yaml")  # creates ns + deployment + service

    c.apply_secret(creds)
    # The config CM carries both the litellm config and the context-guard hook it
    # references (litellm_settings.callbacks); both mount at /etc/litellm.
    c.apply_configmap_from_files(
        c.CONFIG_CM,
        {
            "config.yaml": (c.data_dir() / "config.yaml").read_text(),
            "context_guard.py": (c.data_dir() / "context_guard.py").read_text(),
        },
    )
    if ca:
        c.apply_configmap_from_file(c.CA_CM, "ca.pem", ca)
        click.secho("Internal CA mounted for verified Langfuse TLS.", fg="green")
    else:
        click.secho(
            "No Langfuse CA found (LANGFUSE_CA_BUNDLE / state-repo); assuming a "
            "public cert. If Langfuse uses an internal CA, traces will fail to ship.",
            fg="yellow",
        )

    # Re-apply deploy so a config/secret change rolls the pod.
    c.kubectl("-n", c.NS, "rollout", "restart", f"deploy/{c.APP}", timeout=60)
    click.echo("Waiting for the gateway to become Ready ...")
    if not c.wait_rollout():
        raise click.ClickException(f"LiteLLM did not become Ready. Check: kubectl -n {c.NS} logs deploy/{c.APP}")

    ip = c.lan_ip()
    click.secho("AI gateway up.", fg="green", bold=True)
    click.echo(f"  Endpoint (LAN):   http://{ip}:{c.LAN_PORT}/v1")
    click.echo("  Auth:             none (keyless, like the vLLM engine it fronts)")
    click.echo(f"  Langfuse target:  {creds['LANGFUSE_HOST']}")
    click.echo("  Point each connector's OpenAI base_url at the endpoint above; vLLM")
    click.echo("  stays ClusterIP-only so every request is captured.")
