"""Power management commands: status, on, off, cycle, reset."""

import click

from sddc import REDFISH_RESET_ACTION, REDFISH_SYSTEMS
from sddc.context import pass_context, run_on_nodes


@click.group()
def power():
    """Power management commands."""
    pass


@power.command()
@pass_context
def status(nctx):
    """Get power status."""

    def _op(client, node):
        data = client.get(REDFISH_SYSTEMS)
        return {
            "PowerState": data.get("PowerState", "Unknown"),
            "Name": data.get("Name", ""),
            "Id": data.get("Id", ""),
        }

    run_on_nodes(nctx, _op, label="power status")


@power.command()
@pass_context
def on(nctx):
    """Power on the server."""

    def _op(client, node):
        return client.post(REDFISH_RESET_ACTION, {"ResetType": "On"})

    run_on_nodes(nctx, _op, label="power on")


@power.command()
@click.option("--force", is_flag=True, help="Force immediate power off (ForceOff) instead of graceful shutdown.")
@pass_context
def off(nctx, force):
    """Shut down the server. Use --force if the OS is unresponsive."""
    reset_type = "ForceOff" if force else "GracefulShutdown"

    def _op(client, node):
        return client.post(REDFISH_RESET_ACTION, {"ResetType": reset_type})

    run_on_nodes(nctx, _op, label="power off")


@power.command()
@pass_context
def cycle(nctx):
    """Force restart the server."""

    def _op(client, node):
        return client.post(REDFISH_RESET_ACTION, {"ResetType": "ForceRestart"})

    run_on_nodes(nctx, _op, label="power cycle")


@power.command()
@pass_context
def reset(nctx):
    """Gracefully restart the server."""

    def _op(client, node):
        return client.post(REDFISH_RESET_ACTION, {"ResetType": "GracefulRestart"})

    run_on_nodes(nctx, _op, label="power reset")
