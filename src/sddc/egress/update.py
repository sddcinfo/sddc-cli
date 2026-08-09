"""Push a code change to a running egress node, without reinstalling it.

`up` rebuilds the box from its cloud-init, which is the right way to prove the
machine is reproducible and the wrong way to iterate: a one-line change to the
relay costs ten minutes, a WARP re-enrolment and a fresh set of credentials.
That tax is what pushes people into editing files on the box by hand, which is
the drift the rebuild path exists to prevent.

So this ships the same files from the same source. The cloud-init template is
rendered exactly as `up` renders it, the `write_files` entries are read back out
of the result, and the ones this owns are compared against the box and written
where they differ. There is no second copy of the relay to keep in step,
because there is no second copy: both paths read the same YAML.

What it deliberately cannot do is anything that only a boot can. Adding a user,
installing a package or changing the enrolment are not file writes, and a tool
that pretended otherwise would leave a box that looks updated and is not. Those
are detected and refused, with the rebuild named as the answer.
"""

from __future__ import annotations

import hashlib
import shlex
import subprocess
from dataclasses import dataclass, field
from typing import Any

import yaml

from . import provision, zerotrust
from .lifecycle import Node

# The paths this path owns. Everything here is either source we inline or a
# unit that runs it, so a change is a file write plus a restart.
#
# An allowlist rather than "every write_files entry", because the template also
# writes things whose meaning is tied to the boot that wrote them: the WARP
# enrolment document, the tunnel's credentials, sshd's configuration and the
# sysctl that disables IPv6. Rewriting those on a live box would either do
# nothing or do something surprising.
OWNED_PREFIXES = (
    "/opt/sddc/relay/",
    "/opt/sddc/health_server.py",
    "/opt/sddc/setup-egress-firewall.sh",
    "/opt/sddc/egress-boot-guard.sh",
    "/opt/sddc/direct-route.sh",
    "/etc/systemd/system/sddc-",
    # Search configuration and the generator that expands it. Neither carries a
    # secret and neither needs a boot: the base file is settings the daemon
    # rereads on restart, and the generator turns the installed engine catalogue
    # into the enabled list, so shipping them is exactly a restart.
    "/etc/searxng/settings.base.yml",
    "/usr/local/sbin/sddc-searxng-engines.py",
)

# Which unit a given file belongs to, so only what changed is restarted. A
# blanket restart of everything would bounce WARP and the management tunnel to
# ship a change to the renderer.
UNIT_FOR_PATH = {
    "/opt/sddc/relay/guard.py": ("sddc-relay-warp", "sddc-relay-direct"),
    "/opt/sddc/relay/relay.py": ("sddc-relay-warp", "sddc-relay-direct"),
    "/opt/sddc/relay/render.py": ("sddc-render",),
    "/opt/sddc/health_server.py": ("sddc-health",),
    "/opt/sddc/direct-route.sh": ("sddc-direct-route",),
    "/etc/searxng/settings.base.yml": ("sddc-searxng",),
    "/usr/local/sbin/sddc-searxng-engines.py": ("sddc-searxng",),
}

# Marks a credential this path deliberately did not supply. `render_for` fills
# every credential with it, because the files shipped here carry none: they are
# source and units, and everything holding a secret is excluded on purpose.
# True today, checked rather than trusted, because it is one template edit away
# from not being true and the failure would be writing this string over a live
# credential and taking the box off the air.
PLACEHOLDER = "unused-by-update"


@dataclass
class UpdatePlan:
    """What an update would change, so it can be read before it is done."""

    node: Node
    changed: list[str] = field(default_factory=list)
    units: list[str] = field(default_factory=list)
    reload_firewall: bool = False
    blocked: list[str] = field(default_factory=list)

    @property
    def possible(self) -> bool:
        return not self.blocked


def _ssh(host: str, command: str, *, key: str, check: bool = True) -> str:
    """Run one command on the box over its Access-gated SSH.

    `BatchMode` deliberately: this runs unattended, and a prompt would hang
    rather than fail.
    """
    result = subprocess.run(
        [
            "ssh",
            "-i",
            key,
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            f"root@{host}",
            command,
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"{host}: {command.split()[0]} failed: {result.stderr.strip()}")
    return result.stdout


def owned(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in OWNED_PREFIXES)


def rendered_files(rendered: str) -> dict[str, dict[str, Any]]:
    """The write_files entries this path owns, keyed by destination."""
    document = yaml.safe_load(rendered)
    return {
        entry["path"]: entry
        for entry in document.get("write_files", [])
        if owned(entry["path"])
    }


def rendered_users(rendered: str) -> set[str]:
    document = yaml.safe_load(rendered)
    return {user["name"] for user in document.get("users", []) if "name" in user}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def plan(node: Node, rendered: str, *, key: str) -> UpdatePlan:
    """Compare the rendered files against the box, and say what would change.

    Reads only. The point is that the destructive-sounding word here is
    "restart", and even that is scoped to the units whose files moved.
    """
    # The box's own address, not its tunnel hostname. The tunnel one needs
    # `cloudflared access ssh` in front of it, whereas port 22 is already
    # open to the management address by an explicit firewall rule: that is
    # the break-glass path, and this is exactly the kind of maintenance it
    # exists for.
    host = node.label
    result = UpdatePlan(node=node)

    # A new user is the signal that this change needs a boot. The firewall
    # matches on uid and the units run as those users, so shipping the files
    # for a service whose account does not exist produces a unit that fails to
    # start and a ruleset that cannot be rendered.
    wanted = rendered_users(rendered)
    present = set(_ssh(host, "cut -d: -f1 /etc/passwd", key=key).split())
    missing = sorted(wanted - present)
    if missing:
        result.blocked.append(
            f"cloud-init declares {', '.join(missing)}, which this box does not have. "
            f"Users are created at boot, so this change needs `sddc egress up`."
        )

    files = rendered_files(rendered)
    carrying = sorted(
        path for path, entry in files.items() if PLACEHOLDER in entry.get("content", "")
    )
    if carrying:
        result.blocked.append(
            f"{', '.join(carrying)} would be written with placeholder credentials. "
            f"A file holding a secret belongs to the boot that minted it, so either "
            f"drop it from OWNED_PREFIXES or use `sddc egress up`."
        )

    # One round trip for every hash, rather than one per file.
    paths = " ".join(shlex.quote(path) for path in sorted(files))
    listing = _ssh(
        host,
        f"for f in {paths}; do "
        f'if [ -f "$f" ]; then echo "$(sha256sum "$f" | cut -d\\  -f1) $f"; '
        f'else echo "absent $f"; fi; done',
        key=key,
    )
    on_box = {}
    for line in listing.splitlines():
        checksum, _, path = line.partition(" ")
        on_box[path.strip()] = checksum

    units: set[str] = set()
    for path, entry in sorted(files.items()):
        content = entry.get("content", "")
        if on_box.get(path) == digest(content):
            continue
        result.changed.append(path)
        if path.startswith("/etc/systemd/system/"):
            units.add(path.rsplit("/", 1)[1].removesuffix(".service"))
        for unit in UNIT_FOR_PATH.get(path, ()):
            units.add(unit)
        if path == "/opt/sddc/setup-egress-firewall.sh":
            result.reload_firewall = True

    result.units = sorted(units)
    return result


def apply(node: Node, rendered: str, *, key: str) -> dict[str, Any]:
    """Write the changed files, reload what needs it, and prove the box is well.

    The health check at the end is not decoration. A relay that fails to import
    still leaves the port closed and the old process gone, and without asking
    afterwards the update would report success over a node that had just
    stopped answering.
    """
    host = node.label
    intended = plan(node, rendered, key=key)
    if not intended.possible:
        raise RuntimeError("; ".join(intended.blocked))
    if not intended.changed:
        return {"changed": [], "units": [], "health": zerotrust.wait_for_health(node.name, max_attempts=3)}

    files = rendered_files(rendered)
    for path in intended.changed:
        entry = files[path]
        content = entry.get("content", "")
        permissions = str(entry.get("permissions", "0644")).lstrip("0") or "644"
        # Written through a heredoc with a quoted delimiter, so nothing in the
        # file is expanded by the shell on the way in.
        _ssh(
            host,
            f"mkdir -p {shlex.quote(path.rsplit('/', 1)[0])} && "
            f"cat > {shlex.quote(path)} <<'SDDC_EOF'\n{content}\nSDDC_EOF\n"
            f"chmod {permissions} {shlex.quote(path)}",
            key=key,
        )

    _ssh(host, "systemctl daemon-reload", key=key)
    if intended.reload_firewall:
        _ssh(host, "/opt/sddc/setup-egress-firewall.sh", key=key)
    for unit in intended.units:
        # `|| true`: a unit that was not enabled on this box is not a reason to
        # abandon an update that has already written its files.
        _ssh(host, f"systemctl restart {unit}.service || true", key=key)

    return {
        "changed": intended.changed,
        "units": intended.units,
        "firewall_reloaded": intended.reload_firewall,
        # Asked from the far side of the tunnel, which is the only vantage that
        # proves the box is still reachable after whatever was just restarted.
        "health": zerotrust.wait_for_health(node.name, max_attempts=12),
    }


def render_for(node: Node, *, management_ip: str, ssh_public_key: str, git_commit_sha: str) -> str:
    """Render the cloud-init purely to read files out of it.

    The credentials are placeholders. Nothing this path writes contains one:
    the owned list is source and units, and every file that carries a secret is
    excluded precisely because it belongs to the boot that minted it.
    """
    return provision.render(
        node_name=node.name,
        creds=provision.EgressCreds(
            team_name=PLACEHOLDER,
            warp_client_id=PLACEHOLDER,
            warp_client_secret=PLACEHOLDER,
            mgmt_tunnel_token=PLACEHOLDER,
            root_password=PLACEHOLDER,
            relay_token=PLACEHOLDER,
            searxng_secret=PLACEHOLDER,
            connector_token=PLACEHOLDER,
        ),
        management_ip=management_ip,
        ssh_public_key=ssh_public_key,
        git_commit_sha=git_commit_sha,
        egress_bypass_v4=node.egress_bypass_v4,
    )
