"""GL.iNet travel-router (GL-BE10000 / Slate 7 Pro) management commands."""

import click

from sddc.output import SddcError, get_json_mode, service_output
from sddc.tools import gl_router


def _conn_options(func):
    """Shared SSH connection options for the GL router."""
    func = click.option(
        "--host",
        default=gl_router.DEFAULT_HOST,
        show_default=True,
        help="GL router address.",
    )(func)
    func = click.option(
        "--user",
        default=gl_router.DEFAULT_USER,
        show_default=True,
        help="SSH user.",
    )(func)
    func = click.option(
        "--key",
        default=gl_router.DEFAULT_SSH_KEY,
        show_default=True,
        help="SSH private key.",
    )(func)
    return func


@click.group()
def gl():
    """GL.iNet travel-router (GL-BE10000 / Slate 7 Pro) management."""


@gl.group()
def ntp():
    """Time-sync (chronyd) configuration.

    This firmware syncs time with chronyd, which reads /etc/config/chrony --
    not busybox sysntpd / system.ntp. The stock config tags every source with
    NTS (a TLS handshake), which is fragile on the captive/flaky uplinks a
    travel router roams onto; plain NTP to a reliable anycast source is robust.
    """


@ntp.command("set")
@_conn_options
@click.option(
    "--server",
    default="time.cloudflare.com",
    show_default=True,
    help="NTP source hostname.",
)
@click.option(
    "--plain/--nts",
    "plain",
    default=True,
    show_default=True,
    help="Plain NTP (UDP 123) vs NTS. Plain survives captive/flaky uplinks "
    "and the no-RTC cold-boot cert chicken-and-egg.",
)
@click.option(
    "--exclusive/--keep-others",
    "exclusive",
    default=True,
    show_default=True,
    help="Make --server the sole source (disable the firmware's stock NTS servers).",
)
@click.pass_context
def ntp_set(ctx, host, user, key, server, plain, exclusive):
    """Point chrony at SERVER and force an immediate resync (idempotent)."""
    jm = get_json_mode(ctx)
    try:
        status = gl_router.configure_ntp(
            host,
            user,
            key,
            server,
            plain=plain,
            exclusive=exclusive,
        )
    except SddcError as e:
        raise SddcError(str(e), json_mode=jm) from e

    service_output(status, jm)
    if not jm:
        if status["synchronised"]:
            click.secho(
                f"\nSynchronised to {status['reference_id'] or server} ({status['mode']}).",
                fg="green",
                bold=True,
            )
        else:
            click.secho(
                "\nNot synchronised yet -- chrony may still be settling; re-check with `sddc gl ntp status`.",
                fg="yellow",
            )


@ntp.command("status")
@_conn_options
@click.pass_context
def ntp_status(ctx, host, user, key):
    """Show chrony sync state and the current source table."""
    jm = get_json_mode(ctx)
    try:
        status = gl_router.ntp_status(host, user, key)
    except SddcError as e:
        raise SddcError(str(e), json_mode=jm) from e
    service_output(status, jm)


@gl.command("status")
@_conn_options
@click.pass_context
def status(ctx, host, user, key):
    """Health snapshot: firmware, uptime, repeater uplink, WARP, clients, time-sync."""
    jm = get_json_mode(ctx)
    try:
        data = gl_router.device_status(host, user, key)
    except SddcError as e:
        raise SddcError(str(e), json_mode=jm) from e
    service_output(data, jm)


@gl.command("reboot")
@_conn_options
@click.option(
    "--wait/--no-wait",
    default=False,
    show_default=True,
    help="Block until the router answers SSH again.",
)
@click.option(
    "--timeout",
    default=180,
    show_default=True,
    help="Seconds to wait for it to return (with --wait).",
)
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def reboot(ctx, host, user, key, wait, timeout, yes):
    """Reboot the router -- the documented recovery for the RX-collapse defect."""
    jm = get_json_mode(ctx)
    if not yes and not jm:
        click.confirm(f"Reboot GL router at {host}?", abort=True)
    try:
        result = gl_router.reboot(host, user, key, wait=wait, timeout=timeout)
    except SddcError as e:
        raise SddcError(str(e), json_mode=jm) from e
    service_output(result, jm)
    if not jm and wait:
        if result.get("back_online"):
            click.secho("Router back online.", fg="green", bold=True)
        else:
            click.secho(f"Router did not return within {timeout}s.", fg="yellow")


@gl.group()
def repeater():
    """Repeater (WISP uplink) configuration for the RX-collapse workaround."""


@repeater.command("apply")
@_conn_options
@click.option(
    "--sqm-cap",
    default=25000,
    show_default=True,
    type=int,
    help="SQM cake download cap (kbit) on the apclii0 uplink; stops the RX collapse-to-zero. 0 = leave unchanged.",
)
@click.option(
    "--disable-5g-ap/--keep-5g-ap",
    default=True,
    show_default=True,
    help="Disable the unused 5 GHz AP (rai0) that shares the STA radio.",
)
@click.option(
    "--bssid",
    default=None,
    help="Pin the STA to a specific upstream BSSID (env-specific; default: leave as-is).",
)
@click.option(
    "--channel",
    default=None,
    type=int,
    help="Pin the 5 GHz radio channel (e.g. 120). DFS channels may need manual DFS enablement.",
)
@click.pass_context
def repeater_apply(ctx, host, user, key, sqm_cap, disable_5g_ap, bssid, channel):
    """Apply the best-effort repeater config (idempotent, minimally disruptive).

    Codifies the persistent, UCI-expressible anti-collapse settings -- the SQM
    cake cap on the uplink and disabling the unused 5 GHz AP -- plus optional
    BSSID/channel pins. (The runtime rro/DFS tweaks aren't UCI options and
    didn't fix the defect, so they're left to manual application.) Only the
    settings that actually change are committed and reloaded.
    """
    jm = get_json_mode(ctx)
    try:
        result = gl_router.apply_repeater_config(
            host,
            user,
            key,
            sqm_cap=sqm_cap,
            disable_5g_ap=disable_5g_ap,
            bssid=bssid,
            channel=channel,
        )
    except SddcError as e:
        raise SddcError(str(e), json_mode=jm) from e
    service_output(result, jm)
    if not jm:
        click.secho("repeater config applied.", fg="green", bold=True)
