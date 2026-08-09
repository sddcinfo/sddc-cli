"""Cloudflare Zero Trust resources for the Japanese egress node.

Ported from the Mac fleet CLI's `hosts/egress_zt.py`, onto sddc-cli's own AccessManager
and TunnelManager and onto the sddc.info zone. The lifecycle split is kept
exactly, because it is what makes access to the box independent of its address:

  persistent identity: the tunnel id and its <id>.cfargotunnel.com records,
    which are not secrets and survive a rebuild
  per-boot secrets: the tunnel token and the WARP enrolment token, minted just
    before a rebuild and revoked once the box is up

Two things differ from the box this was copied from, and both are corrections
rather than preferences. Applications are reconciled rather than merely ensured
to exist, and the split tunnel goes on a profile scoped to this node instead of
the account-wide default.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..cloudflare.access import AccessManager
from ..cloudflare.client import get_client
from ..cloudflare.device_settings import (
    ARGOTUNNEL_EDGE_V4,
    DeviceSettingsManager,
    SplitTunnelEntry,
)
from ..cloudflare.tunnel import get_tunnel_manager

ZONE = "sddc.info"

# One cloudflared daemon carries all of these. The two relay ingresses are HTTP
# rather than the TCP route the US box uses for SOCKS, because the client here
# is a Worker: it authenticates with Access service-token headers on an
# ordinary fetch, and cannot run `cloudflared access tcp`.
WARP_RELAY_PORT = 8080
DIRECT_RELAY_PORT = 8081
# Our own metasearch, so a person lookup stops depending on scraping an engine
# that answers Cloudflare egress with a block page.
SEARCH_PORT = 8888


def hostnames(node: str) -> dict[str, str]:
    return {
        "ssh": f"{node}-ssh.{ZONE}",
        "health": f"{node}-health.{ZONE}",
        "warp": f"{node}-egress.{ZONE}",
        "direct": f"{node}-egress-direct.{ZONE}",
        "search": f"{node}-search.{ZONE}",
    }


@dataclass
class EgressSession:
    """Everything a rebuild needs, all of it short-lived except the tunnel id."""

    team_name: str
    tunnel_id: str
    tunnel_token: str
    warp_token_id: str
    warp_client_id: str
    warp_client_secret: str
    relay_token_id: str
    relay_client_id: str
    relay_client_secret: str


def ensure_ingress(node: str) -> tuple[str, str]:
    """The tunnel, its routes, its DNS, and the applications in front of them.

    Idempotent: the tunnel id is reused across rebuilds, which is what keeps
    access working when the box's address is the only thing that did not change.
    """
    cf = get_client()
    access = AccessManager(cf)
    # Tunnels are TunnelManager's, not AccessManager's. Both expose a
    # create_tunnel, which is exactly why this was worth getting wrong once:
    # only one of them can configure ingress.
    tunnels = get_tunnel_manager(cf)
    names = hostnames(node)

    tunnel_name = f"sddc-{node}-mgmt"
    existing = access.get_tunnel_by_name(tunnel_name)
    if existing:
        tunnel_id = existing.id
        token = access.get_tunnel_token(tunnel_id)
    else:
        created = access.create_tunnel(tunnel_name)
        tunnel_id = created.id
        token = created.token or access.get_tunnel_token(tunnel_id)

    tunnels.update_tunnel_config(
        tunnel_id,
        [
            {"hostname": names["ssh"], "service": "ssh://localhost:22"},
            {"hostname": names["health"], "service": "http://localhost:3000"},
            {"hostname": names["warp"], "service": f"http://localhost:{WARP_RELAY_PORT}"},
            {"hostname": names["direct"], "service": f"http://localhost:{DIRECT_RELAY_PORT}"},
            {"hostname": names["search"], "service": f"http://localhost:{SEARCH_PORT}"},
            {"service": "http_status:404"},
        ],
    )

    ensure_tunnel_dns(tunnel_id, list(names.values()))
    return tunnel_id, token


def wait_for_tunnel(tunnel_id: str, *, max_attempts: int = 90, interval: float = 10.0) -> bool:
    """Wait for the box's cloudflared to connect, which is the proof of a boot.

    This is the only signal available from here that says the machine came up
    running the configuration that was rendered for it. It cannot be faked by a
    box that merely booted: connecting requires the tunnel token that was in the
    user-data, so a healthy tunnel means cloud-init ran and got that far.

    Generous, because it waits on a full reinstall: package installs, the WARP
    enrolment and its settle poll all happen before cloudflared starts.
    """
    import time

    access = AccessManager(get_client())
    for _ in range(max_attempts):
        tunnel = access.get_tunnel(tunnel_id)
        if tunnel and (tunnel.status == "healthy" or tunnel.conns_active > 0):
            return True
        time.sleep(interval)
    return False


def access_headers(client_id: str, client_secret: str) -> dict[str, str]:
    """The service-token headers, in the casing Cloudflare Access requires.

    Built here rather than inline because the casing is load-bearing and does
    not look it. `urllib` capitalises header names on the way out, turning
    these into `Cf-access-client-id`, which Access answers with a 403 that is
    indistinguishable from a wrong token or a box that is down. curl sends them
    unchanged and is let straight through, which made the CLI look broken
    against a node that was working perfectly.

    `httpx` preserves what it is given, so callers use that.
    """
    return {"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": client_secret}


def wait_for_health(node: str, *, max_attempts: int = 60, interval: float = 10.0) -> dict | None:
    """Wait until the box answers from the far side of its own firewall.

    A connected tunnel is not the end of the boot. cloudflared starts before the
    firewall loads, so a run can watch the tunnel come up, treat that as proof
    the box is configured, and be wrong minutes later when the lockdown severs
    the path it was measured over. That is not hypothetical: it is how a node
    ended up powered on, answering ping, and reachable by nothing.

    So the signal is `/health` reporting the firewall applied, which can only
    come from a box that loaded the ruleset and is still able to say so.

    Returns the payload, or None if it never answered that way. A degraded box
    still counts: 503 is an answer, and which exits are usable is the caller's
    decision, not a reason to call the whole node unreachable.
    """
    import time

    import httpx

    from ..creds import get_credential

    client_id = get_credential("EGRESS_MONITOR_ACCESS_ID")
    client_secret = get_credential("EGRESS_MONITOR_ACCESS_SECRET")
    if not client_id or not client_secret:
        return None

    url = f"https://{hostnames(node)['health']}/health"
    headers = access_headers(client_id, client_secret)
    for _ in range(max_attempts):
        payload = None
        try:
            # A 503 is the box reporting itself degraded, which is an answer;
            # a 502 or 530 is Cloudflare saying there is no origin behind the
            # tunnel, which is not. Both are non-2xx, so the body decides.
            payload = httpx.get(url, headers=headers, timeout=15).json()
        except (httpx.HTTPError, ValueError):
            payload = None
        if payload and payload.get("firewall"):
            return payload
        time.sleep(interval)
    return None


def ensure_tunnel_dns(tunnel_id: str, hosts: list[str]) -> list[str]:
    """Point each hostname at the tunnel, converging content rather than only
    creating.

    A record left pointing at an old tunnel id resolves and fails, which reads
    as the box being down rather than as a stale record, so an existing record
    with the wrong content is corrected instead of skipped.
    """
    from ..cloudflare import get_cloudflare_client

    dns = get_cloudflare_client()
    cname = f"{tunnel_id}.cfargotunnel.com"
    changed: list[str] = []
    existing = {record["name"]: record for record in dns.list_dns_records(type="CNAME")}
    for host in hosts:
        held = existing.get(host)
        if held is None:
            dns.create_dns_record("CNAME", host, cname, proxied=True)
            changed.append(f"{host} created")
        elif held["content"] != cname:
            dns.update_dns_record(held["id"], type="CNAME", name=host, content=cname, proxied=True)
            changed.append(f"{host} repointed")
    return changed


def reconcile_application(
    access: AccessManager,
    *,
    name: str,
    domain: str,
    app_type: str,
    token_ids: list[str],
    policy_name: str,
) -> str:
    """Converge an application to exactly the policies it should have.

    `ensure_application` only checks that a domain exists, and the code this was
    copied from attaches a service-token policy only when the application is
    new. A pre-existing application with a permissive policy therefore survived
    untouched, which is the failure mode where a resource looks provisioned and
    is open. So the intended non-identity policy is converged, and an unexpected
    allow policy is reported rather than left in place.
    """
    app, action = access.ensure_application(name=name, domain=domain, app_type=app_type, session_duration="24h")

    policies = access.list_policies(app.id)
    wanted = {tid for tid in token_ids}
    unexpected = [
        policy
        for policy in policies
        if getattr(policy, "decision", "") == "allow" and getattr(policy, "name", "") != policy_name
    ]
    if unexpected:
        raise RuntimeError(
            f"{domain} carries {len(unexpected)} allow policies this does not manage "
            f"({', '.join(getattr(p, 'name', '?') for p in unexpected)}); "
            f"remove them or rename what should stay before provisioning"
        )

    current = next((p for p in policies if getattr(p, "name", "") == policy_name), None)
    if current is None:
        access.create_service_token_policy(app.id, policy_name, sorted(wanted))
        return f"{action}, policy created"

    # A policy whose token set has drifted is replaced rather than edited: the
    # API's update surface for includes is awkward enough that replacing is the
    # honest way to be sure of what is there afterwards.
    held = {
        entry.get("service_token", {}).get("token_id")
        for entry in (getattr(current, "include", None) or [])
        if isinstance(entry, dict)
    }
    if held != wanted:
        access.delete_policy(app.id, current.id)
        access.create_service_token_policy(app.id, policy_name, sorted(wanted))
        return f"{action}, policy replaced"
    return f"{action}, policy unchanged"


def ensure_applications(node: str, tokens: dict[str, str]) -> dict[str, str]:
    """One application per hostname, each gated by its own service token."""
    access = AccessManager(get_client())
    names = hostnames(node)
    return {
        "ssh": reconcile_application(
            access,
            name=f"{node}-ssh",
            domain=names["ssh"],
            app_type="ssh",
            token_ids=[tokens["ssh"]],
            policy_name=f"{node}-ssh-token",
        ),
        "health": reconcile_application(
            access,
            name=f"{node}-health",
            domain=names["health"],
            app_type="self_hosted",
            token_ids=[tokens["monitor"]],
            policy_name=f"{node}-monitor-token",
        ),
        "warp": reconcile_application(
            access,
            name=f"{node}-egress",
            domain=names["warp"],
            app_type="self_hosted",
            token_ids=[tokens["relay"]],
            policy_name=f"{node}-relay-token",
        ),
        "direct": reconcile_application(
            access,
            name=f"{node}-egress-direct",
            domain=names["direct"],
            app_type="self_hosted",
            token_ids=[tokens["relay"]],
            policy_name=f"{node}-relay-token",
        ),
        "search": reconcile_application(
            access,
            name=f"{node}-search",
            domain=names["search"],
            app_type="self_hosted",
            token_ids=[tokens["relay"]],
            policy_name=f"{node}-relay-token",
        ),
    }


def ensure_enrolment_policy(node: str, token_id: str) -> str:
    """Let this node's own token enrol a device, on its own policy.

    Without this the box cannot enrol headlessly, and the way it fails is quiet.
    `warp-cli registration new` reads the service token out of mdm.xml, is
    refused because no enrolment policy names that token, and then falls back to
    the interactive browser flow. On a box with no browser it prints a URL,
    reports "Successfully enrolled team", exits 0, and leaves no registration at
    all. cloud-init runs it with `|| true`, so nothing above it noticed either.

    The node gets a policy of its own rather than being added to whatever
    enrolment policy already exists. The existing one governs every other device
    in the organisation, and converging its token set here would mean this
    command deciding who else may enrol.
    """
    access = AccessManager(get_client())
    app = next((held for held in access.list_applications() if held.type == "warp"), None)
    if app is None:
        raise RuntimeError(
            "no WARP enrolment application in this account, so a headless device "
            "cannot be authorised to enrol; create the device enrolment "
            "application in Zero Trust settings first"
        )

    policy_name = f"{node}-warp-enroll"
    policies = access.list_policies(app.id)
    # Cloudflare rejects a duplicate precedence on the same application, and
    # the enrolment application already carries the organisation's own policy
    # at 1. Ours goes after it, so adding a node never reorders what is there.
    free = max((getattr(held, "precedence", 0) or 0) for held in policies) + 1 if policies else 1

    current = next((held for held in policies if getattr(held, "name", "") == policy_name), None)
    if current is None:
        access.create_service_token_policy(app.id, policy_name, [token_id], precedence=free)
        return "created"

    held_tokens = {
        entry.get("service_token", {}).get("token_id")
        for entry in (getattr(current, "include", None) or [])
        if isinstance(entry, dict)
    }
    if held_tokens != {token_id}:
        # The token is rotated per rebuild but keeps its id, so this only fires
        # when the token was recreated rather than rotated. Its own precedence
        # is reused, because the slot is free once the policy holding it is gone.
        held_precedence = getattr(current, "precedence", 0) or free
        access.delete_policy(app.id, current.id)
        access.create_service_token_policy(app.id, policy_name, [token_id], precedence=held_precedence)
        return "replaced"
    return "unchanged"


def enrolment_match(warp_token_id: str) -> str:
    """The expression that selects this node's device, and only it.

    A device enrolled with a service token has no identity of its own: it
    registers as `non_identity@<team>.cloudflareaccess.com`, the same as every
    other service-token device in the account. So matching on an email, which
    is what this profile first tried, selects nothing at all, and the device
    falls through to the account default profile with no excludes on it. That
    is how the box ended up with full-tunnel WARP over its own management
    address and its own tunnel edge, answering neither.

    The enrolment token is the one thing that is per node, and Cloudflare
    exposes it to device profiles for exactly this. Its id is stable across
    rotations, so this expression outlives the secret it names.
    """
    return f'identity.service_token_uuid == "{warp_token_id}"'


def ensure_split_tunnel(
    node: str,
    management_ip: str,
    bypass_v4: list[str] | None = None,
    *,
    warp_token_id: str | None = None,
    precedence: int = 100,
    dry_run: bool = False,
) -> dict[str, object]:
    """Exclude the management plane from WARP, on this node's own profile.

    The excludes are what stop full-tunnel WARP swallowing its own management
    plane: without them inbound SSH replies get pulled into WARP and hang, and
    cloudflared cannot reach the tunnel edge, so neither path to the box works
    and a reboot does not clear it.

    They go on a profile matched to this node rather than on the account
    default, because putting the operator's address on the default profile
    would route it outside WARP for every enrolled device in the organisation.
    """
    devices = DeviceSettingsManager(get_client())
    profile_name = f"sddc-{node}-egress"
    mgmt = management_ip if "/" in management_ip else f"{management_ip}/32"

    wanted = [
        SplitTunnelEntry(address=mgmt, description="operator management address, direct SSH return path"),
        SplitTunnelEntry(address=ARGOTUNNEL_EDGE_V4, description="Cloudflare Tunnel edge, so cloudflared can dial out"),
        *[
            SplitTunnelEntry(
                address=cidr if "/" in cidr else f"{cidr}/32",
                description=f"{node} egress bypass, exits on the box's own address",
            )
            for cidr in (bypass_v4 or [])
        ],
    ]

    if dry_run:
        existing = devices.get_profile_by_name(profile_name)
        default = devices.default_profile()
        return {
            "profile": profile_name,
            "exists": existing is not None,
            "match": enrolment_match(warp_token_id) if warp_token_id else "unknown until the token is resolved",
            "would_add": [entry.key for entry in wanted],
            # Named so a reader can see which profile is being left alone. The
            # account default has no name of its own, which is why it says so.
            "default_profile_untouched": ((default.name or "the account default") if default else "none found"),
        }

    if not warp_token_id:
        raise RuntimeError(
            "the WARP enrolment token id is required to scope this profile: "
            "a service-token device has no identity of its own, so there is "
            "nothing else about it to match on"
        )

    profile, action = devices.ensure_profile(
        profile_name,
        match=enrolment_match(warp_token_id),
        precedence=precedence,
    )
    added = devices.ensure_excludes(profile.id, wanted)
    return {"profile": profile_name, "action": action, "match": enrolment_match(warp_token_id), "added": added}
