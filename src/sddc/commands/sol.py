"""SOL (Serial Over LAN) commands: connect, capture."""

import click

from sddc.context import pass_context
from sddc.output import SddcError


@click.group()
def sol():
    """Serial Over LAN (SOL) commands."""
    pass


@sol.command()
@pass_context
def connect(nctx):
    """Connect to SOL console (interactive)."""
    from sddc.tools.ipmitool import sol_activate_exec

    if not nctx.nodes:
        raise SddcError("No node specified. Use --node.", json_mode=nctx.json_mode)
    if len(nctx.nodes) > 1:
        raise SddcError("SOL connect only supports a single node.", json_mode=nctx.json_mode)

    node = nctx.nodes[0]
    click.echo(f"Connecting to SOL on {node.hostname} ({node.console_ip})...")
    click.echo("Use ~. to disconnect.")
    sol_activate_exec(node.console_ip, nctx.username, nctx.password)


@sol.command()
@click.option("--duration", type=int, default=None, help="Capture duration in seconds (default: until Ctrl+C).")
@click.option("--output", "output_file", default=None, help="Output file path (default: sol_<hostname>.log).")
@click.option("--stream", is_flag=True, default=False, help="Stream SOL output to terminal while capturing to file.")
@pass_context
def capture(nctx, duration, output_file, stream):
    """Capture SOL output to a file."""
    from sddc.tools.ipmitool import sol_capture

    if not nctx.nodes:
        raise SddcError("No node specified. Use --node.", json_mode=nctx.json_mode)
    if len(nctx.nodes) > 1:
        raise SddcError("SOL capture only supports a single node.", json_mode=nctx.json_mode)

    node = nctx.nodes[0]
    if not output_file:
        output_file = f"sol_{node.hostname}.log"

    click.echo(f"Capturing SOL from {node.hostname} ({node.console_ip}) to {output_file}")
    if stream:
        click.echo("Streaming to terminal (output also saved to file)")
    if duration:
        click.echo(f"Duration: {duration}s")
    else:
        click.echo("Press Ctrl+C to stop capture.")

    success, message = sol_capture(
        node.console_ip,
        nctx.username,
        nctx.password,
        output_file,
        duration=duration,
        stream=stream,
    )
    click.echo(message)
    if not success:
        raise click.exceptions.Exit(1)
