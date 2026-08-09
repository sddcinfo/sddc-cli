"""Render the Japanese egress node's cloud-init from its descriptor.

Ported from the Mac fleet CLI's host provisioning module. The important property is
kept exactly: rendering raises if any placeholder is left unfilled, so a missing
credential can never ship a box that is running but unconfigured, which on a
machine whose whole job is a locked-down egress path would be worse than one
that failed to boot.

Two placeholders are new. The relay lives as real files under
`provisioning/vultr/relay/` so it can be linted and tested like code, and is
inlined here because the box has no access to the repo.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..creds import state_root

TEMPLATE = "provisioning/vultr/cloud-init/jp-egress.yml"
RELAY_DIR = "provisioning/vultr/relay"

# cloud-init `write_files` content is a block scalar, so every line of an
# inlined file has to carry the block's indentation.
RELAY_INDENT = " " * 6


@dataclass
class EgressCreds:
    """Per-boot credentials baked into the node's cloud-init.

    All short-lived. The WARP enrolment token especially: Vultr retains
    submitted user-data, so a durable one sitting there is a standing way to
    register a device in the Zero Trust account. It is revoked once the device
    has enrolled and the stored user-data is overwritten.
    """

    team_name: str
    warp_client_id: str
    warp_client_secret: str
    mgmt_tunnel_token: str
    root_password: str
    relay_token: str
    # SearXNG's session secret. Minted per rebuild like everything else here,
    # because it lands in user-data and user-data is retained.
    searxng_secret: str = ""
    connector_token: str = ""


def _indent(text: str, prefix: str = RELAY_INDENT) -> str:
    return "\n".join(prefix + line if line.strip() else "" for line in text.splitlines())


def render(
    *,
    node_name: str,
    creds: EgressCreds,
    management_ip: str,
    ssh_public_key: str,
    git_commit_sha: str,
    egress_bypass_v4: list[str] | None = None,
    root: Path | None = None,
    template: str | None = None,
    relay_sources: dict[str, str] | None = None,
) -> str:
    """Substitute every placeholder. Pure, so it can be tested without an account.

    Raises when a placeholder survives, because a half-filled cloud-init is the
    one failure mode that produces a live box with no firewall.
    """
    # Reach for the state repo only when something is still going to be read out
    # of it. A caller that hands over both the template and the relay source is
    # making a pure call, and it has to keep working where no state repo exists
    # at all: a public CI runner, or a fresh clone before SDDC_STATE_DIR is set.
    base = root
    if base is None and (template is None or relay_sources is None):
        base = state_root()
    if template is None:
        template = (base / TEMPLATE).read_text(encoding="utf-8")
    if relay_sources is None:
        relay_sources = {
            name: (base / RELAY_DIR / f"{name}.py").read_text(encoding="utf-8")
            for name in ("guard", "relay", "render")
        }

    subs = {
        "__NODE_NAME__": node_name,
        "__MANAGEMENT_IP__": management_ip,
        "__SSH_PUBLIC_KEY__": ssh_public_key,
        "__ROOT_PASSWORD__": creds.root_password,
        "__TEAM_NAME__": creds.team_name,
        "__WARP_CLIENT_ID__": creds.warp_client_id,
        "__WARP_CLIENT_SECRET__": creds.warp_client_secret,
        "__MGMT_TUNNEL_TOKEN__": creds.mgmt_tunnel_token,
        "__CONNECTOR_TOKEN__": creds.connector_token,
        "__RELAY_TOKEN__": creds.relay_token,
        "__SEARXNG_SECRET__": creds.searxng_secret,
        "__EGRESS_BYPASS_V4__": " ".join(egress_bypass_v4 or []),
        "__GIT_COMMIT_SHA__": git_commit_sha,
    }

    rendered = template
    for placeholder, value in subs.items():
        rendered = rendered.replace(placeholder, value)

    # The relay goes in last and keeps its own indentation, so a substitution
    # above cannot accidentally rewrite something inside it.
    for name, source in relay_sources.items():
        marker = f"__{name.upper()}_PY__"
        if marker not in rendered:
            raise ValueError(f"cloud-init has no slot for {marker}")
        rendered = rendered.replace(RELAY_INDENT + marker, _indent(source))

    leftover = sorted(
        placeholder for placeholder in list(subs) + ["__GUARD_PY__", "__RELAY_PY__"] if placeholder in rendered
    )
    if leftover:
        raise ValueError(f"unfilled cloud-init placeholders: {leftover}")

    check_no_duplicate_keys(rendered)
    return rendered


class _StrictLoader(yaml.SafeLoader):
    """A loader that refuses a mapping with the same key twice."""


def _no_duplicates(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    seen: set = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise ValueError(f"cloud-init defines {key!r} twice; the second one silently replaces the first")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


def check_no_duplicate_keys(rendered: str) -> None:
    """Refuse a cloud-init that says the same thing twice.

    cloud-init takes a single YAML document, so a repeated top-level key does
    not merge, it replaces, and neither YAML nor cloud-init says a word about
    it. That cost this node a boot: `users:` appeared twice, the second block
    holding only root, and the three service accounts in the first block were
    thrown away. The box came up with SSH working, relays that could not start
    as users that did not exist, and a firewall that could not resolve the uids
    it matches on, which is to say an egress node with no egress.

    Cheap to check and impossible to notice by reading, which is exactly the
    kind of thing the renderer should be refusing.
    """
    yaml.load(rendered, Loader=_StrictLoader)


def as_user_data(rendered: str) -> str:
    """Base64 for the Vultr API, which is how user-data is submitted."""
    return base64.b64encode(rendered.encode("utf-8")).decode("ascii")


def scrub_user_data() -> str:
    """What replaces the stored user-data once the box has enrolled.

    Vultr keeps whatever was submitted, and cloud-init shreds only the on-disk
    copy. The API copy is the one that outlives the boot, so it is overwritten
    rather than left holding an enrolment token.
    """
    return as_user_data(
        "#cloud-config\n"
        "# Scrubbed after enrolment. The real cloud-init carried short-lived\n"
        "# credentials and Vultr retains submitted user-data, so it does not\n"
        "# stay here. Rebuild renders a fresh one with freshly minted tokens.\n"
    )
