"""sddc aidp token - print the aidp UI login token (the aidp-ui-token Secret)."""

from __future__ import annotations

import click

from sddc.commands.aidp import _core
from sddc.commands.aidp._group import aidp
from sddc.output import SddcError


@aidp.command("token")
def token() -> None:
    """Print the aidp-ui-token Secret value (the amd-gaming UI login token)."""
    val = _core.read_ui_token()
    if val is None:
        raise SddcError(
            f"no {_core.AIDP_UI_TOKEN_SECRET} Secret in the {_core.AIDP_NAMESPACE} namespace. "
            "Deploy first (`sddc k3s deploy --stack aidp --profile amd`). On the GB10 the aidp UI "
            "token is the appliance password instead: `sddc gb10 admin password show`."
        )
    click.echo(val)
