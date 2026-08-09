"""sddc dapo dns-zone / ingress-body-size - codified post-install cluster fixes.

These exist because the stock DAP install leaves two gaps that bite anyone
trying to use the orchestrator beyond Dell's reference workflow:

1. **CoreDNS knows only the cluster.local domain + whatever the node's
   /etc/resolv.conf forwards to** (mgmt's dnsmasq, which answers *.sddc.info).
   Anything outside that - e.g. an ESXi host under a customer's private
   example.com domain - gets NXDOMAIN inside the mgmtworker pod, even though
   the LAN router knows about it.

2. **The nginx-gw ingress for dap-orchestrator defaults to a 1 MB body
   limit**. Dell's own plugins are 60+ MB and the portal UI uploads must
   bypass this somehow (maybe a different ingress), but the REST API
   endpoint sits behind this ingress and 413s on every wagon upload.

Both are simple kubectl one-liners but easy to lose track of after a
cluster rebuild. Codified here so they're idempotent and re-runnable.

Commands:

    sddc dapo dns-zone add <zone> --upstream <ip>
        Append a CoreDNS forward block (or update its upstream).

    sddc dapo dns-zone remove <zone>
    sddc dapo dns-zone list

    sddc dapo ingress-body-size set --size 200m
        Annotate the dapo/nginx-gw Ingress so wagons up to <size> upload.

Authoritative comment trail: ESXi-plugin smoke deploy 2026-05-21 surfaced
both issues live; this module is the post-incident codification.
"""

from __future__ import annotations

import re
from pathlib import Path

import click

from sddc.output import SddcError
from sddc.tools.kubectl import kubectl_cmd

COREDNS_NAMESPACE = "kube-system"
COREDNS_CONFIGMAP = "coredns"
COREDNS_DEPLOYMENT = "coredns"

ORCH_INGRESS_NAMESPACE = "dapo"
ORCH_INGRESS_NAME = "nginx-gw"
BODY_SIZE_ANNOTATION = "nginx.ingress.kubernetes.io/proxy-body-size"

# Deployments whose backends are pinned to upstream Kubernetes-DNS names
# without a refresh resolver. After a CoreDNS rollover (e.g. a forward-zone
# config change) these deployments hold stale pod IPs and front-end 502.
# A rolling restart re-resolves DNS at pod startup and recovers the chain.
PORTAL_RECOVERY_TARGETS = (
    ("dapp", "dap-portal-haproxy"),
    ("dapp", "dsp-portal-nginx"),
    ("dapp", "dsp-iam-mgmt-svc"),
    ("dapp", "dsp-iam-session-svc"),
    ("dapo", "nginx-gw"),
    ("dapo", "fusion-nginx"),
)

# Header line of each appended forward block. Used as the marker for
# idempotent add/remove. Must match exactly to be detected on re-run.
_ZONE_HEADER_RE = re.compile(r"^(?P<zone>[\w.-]+):53 \{\s*$", re.MULTILINE)


def _get_corefile(kubeconfig: str | None) -> str:
    ok, out, err = kubectl_cmd(
        ["-n", COREDNS_NAMESPACE, "get", "cm", COREDNS_CONFIGMAP, "-o", "jsonpath={.data.Corefile}"],
        kubeconfig=kubeconfig,
    )
    if not ok:
        raise SddcError(f"could not read CoreDNS configmap: {err.strip() or '<no stderr>'}")
    return out


def _set_corefile(corefile: str, kubeconfig: str | None) -> None:
    # Write the Corefile to a temp file then create-from-file --dry-run|apply.
    # We can't use `kubectl patch` cleanly because the value contains many
    # special chars; --from-file is the safe path.
    tmp = Path("/tmp") / "sddc-dapo-coredns-corefile.txt"
    tmp.write_text(corefile)
    ok, out, err = kubectl_cmd(
        [
            "-n",
            COREDNS_NAMESPACE,
            "create",
            "cm",
            COREDNS_CONFIGMAP,
            f"--from-file=Corefile={tmp}",
            "--dry-run=client",
            "-o",
            "yaml",
        ],
        kubeconfig=kubeconfig,
    )
    if not ok:
        raise SddcError(f"dry-run failed: {err.strip()}")
    ok2, _, err2 = kubectl_cmd(["apply", "-f", "-"], input_data=out, kubeconfig=kubeconfig)
    if not ok2:
        raise SddcError(f"configmap apply failed: {err2.strip()}")


def _restart_coredns(kubeconfig: str | None) -> None:
    ok, _, err = kubectl_cmd(
        ["-n", COREDNS_NAMESPACE, "rollout", "restart", "deployment", COREDNS_DEPLOYMENT],
        kubeconfig=kubeconfig,
    )
    if not ok:
        raise SddcError(f"coredns rollout restart failed: {err.strip()}")


def _zone_block(zone: str, upstream: str) -> str:
    return f"\n{zone}:53 {{\n    errors\n    cache 30\n    forward . {upstream}\n    reload\n}}\n"


def _find_zone_in_corefile(corefile: str, zone: str) -> tuple[int, int] | None:
    """Return (start, end) byte offsets of an existing ``<zone>:53 {...}``
    block in the Corefile, or None if absent. Brace-counted parse since
    plain regex can't handle nested blocks (which CoreDNS does support).
    """
    header = f"{zone}:53 {{"
    start = corefile.find(header)
    if start == -1:
        return None
    depth = 0
    i = start
    while i < len(corefile):
        c = corefile[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                # Consume one trailing newline if present so removal is clean.
                end = i + 1
                if end < len(corefile) and corefile[end] == "\n":
                    end += 1
                return start, end
        i += 1
    raise SddcError(f"Corefile is malformed: unterminated block for {zone}")


def register(dapo_group: click.Group) -> None:
    @dapo_group.group("dns-zone")
    def dns_zone() -> None:
        """Manage CoreDNS forward zones on the DAP cluster."""

    @dns_zone.command("add")
    @click.argument("zone")
    @click.option(
        "--upstream",
        required=True,
        help="IP of a DNS server that resolves the zone "
        "(e.g. the LAN router that knows your customer's "
        "private domain).",
    )
    @click.option(
        "--kubeconfig",
        default=None,
        envvar="KUBECONFIG",
        help="Path to kubeconfig (default: $KUBECONFIG or ~/.kube/config).",
    )
    @click.option(
        "--restart/--no-restart",
        default=True,
        help="Roll out a CoreDNS restart so the change is "
        "picked up immediately (CoreDNS's `reload` plugin "
        "also picks it up within ~30s without a restart).",
    )
    def add(zone: str, upstream: str, kubeconfig: str | None, restart: bool) -> None:
        """Add (or update) a forward zone."""
        corefile = _get_corefile(kubeconfig)
        if not corefile.strip():
            raise SddcError("CoreDNS Corefile is empty; refusing to patch. Restore from backup first.")
        block = _zone_block(zone, upstream)
        existing = _find_zone_in_corefile(corefile, zone)
        if existing is not None:
            start, end = existing
            current_block = corefile[start:end]
            if current_block.strip() == block.strip():
                click.echo(f"zone {zone} already present with upstream {upstream}; no-op.")
                return
            click.echo(f"zone {zone} present with different config; updating.")
            new_corefile = corefile[:start] + block.lstrip("\n") + corefile[end:]
        else:
            new_corefile = corefile.rstrip("\n") + "\n" + block
        _set_corefile(new_corefile, kubeconfig)
        click.echo(f"added forward zone {zone} -> {upstream}")
        if restart:
            _restart_coredns(kubeconfig)
            click.echo("CoreDNS rollout restart triggered.")

    @dns_zone.command("remove")
    @click.argument("zone")
    @click.option("--kubeconfig", default=None, envvar="KUBECONFIG")
    @click.option("--restart/--no-restart", default=True)
    def remove(zone: str, kubeconfig: str | None, restart: bool) -> None:
        """Remove a forward zone."""
        corefile = _get_corefile(kubeconfig)
        existing = _find_zone_in_corefile(corefile, zone)
        if existing is None:
            click.echo(f"zone {zone} not present; no-op.")
            return
        start, end = existing
        new_corefile = (corefile[:start].rstrip("\n") + "\n" + corefile[end:]).lstrip("\n")
        _set_corefile(new_corefile, kubeconfig)
        click.echo(f"removed forward zone {zone}")
        if restart:
            _restart_coredns(kubeconfig)

    @dns_zone.command("list")
    @click.option("--kubeconfig", default=None, envvar="KUBECONFIG")
    def list_(kubeconfig: str | None) -> None:
        """List configured forward zones (excluding the default .: block)."""
        corefile = _get_corefile(kubeconfig)
        zones = [m.group("zone") for m in _ZONE_HEADER_RE.finditer(corefile) if m.group("zone") != "."]
        if not zones:
            click.echo("(no custom forward zones - only the default . zone)")
            return
        for z in zones:
            block_range = _find_zone_in_corefile(corefile, z)
            upstream = "?"
            if block_range:
                block = corefile[slice(*block_range)]
                m = re.search(r"forward \. ([^\s]+)", block)
                if m:
                    upstream = m.group(1)
            click.echo(f"  {z}  ->  {upstream}")

    @dapo_group.group("ingress-body-size")
    def ingress() -> None:
        """Manage nginx-ingress proxy-body-size for the dap-orchestrator ingress."""

    @ingress.command("set")
    @click.option(
        "--size",
        default="200m",
        show_default=True,
        help="Body size with unit (e.g. 200m, 1g). nginx-ingress accepts "
        "the same suffix syntax as nginx's client_max_body_size.",
    )
    @click.option("--namespace", default=ORCH_INGRESS_NAMESPACE, show_default=True)
    @click.option("--ingress-name", default=ORCH_INGRESS_NAME, show_default=True)
    @click.option("--kubeconfig", default=None, envvar="KUBECONFIG")
    def set_(size: str, namespace: str, ingress_name: str, kubeconfig: str | None) -> None:
        """Annotate the ingress so plugin/blueprint uploads don't 413."""
        if not re.match(r"^\d+[kmgKMG]?$", size):
            raise SddcError(f"--size {size!r} is not a valid nginx body-size value (examples: 1m, 200m, 1g)")
        # kubectl annotate is naturally idempotent w/ --overwrite. Read first
        # to short-circuit the apply when the value already matches.
        ok, current, err = kubectl_cmd(
            [
                "-n",
                namespace,
                "get",
                "ingress",
                ingress_name,
                "-o",
                f"jsonpath={{.metadata.annotations['{BODY_SIZE_ANNOTATION}']}}",
            ],
            kubeconfig=kubeconfig,
        )
        if not ok:
            raise SddcError(f"could not read ingress {namespace}/{ingress_name}: {err.strip()}")
        if current.strip() == size:
            click.echo(f"ingress {namespace}/{ingress_name} already has {BODY_SIZE_ANNOTATION}={size}; no-op.")
            return
        ok, _, err = kubectl_cmd(
            ["annotate", "ingress", "-n", namespace, ingress_name, f"{BODY_SIZE_ANNOTATION}={size}", "--overwrite"],
            kubeconfig=kubeconfig,
        )
        if not ok:
            raise SddcError(f"annotate failed: {err.strip()}")
        click.echo(f"annotated ingress {namespace}/{ingress_name}: {BODY_SIZE_ANNOTATION}={size}")

    @ingress.command("show")
    @click.option("--namespace", default=ORCH_INGRESS_NAMESPACE, show_default=True)
    @click.option("--ingress-name", default=ORCH_INGRESS_NAME, show_default=True)
    @click.option("--kubeconfig", default=None, envvar="KUBECONFIG")
    def show(namespace: str, ingress_name: str, kubeconfig: str | None) -> None:
        """Report the current body-size annotation."""
        ok, current, err = kubectl_cmd(
            [
                "-n",
                namespace,
                "get",
                "ingress",
                ingress_name,
                "-o",
                f"jsonpath={{.metadata.annotations['{BODY_SIZE_ANNOTATION}']}}",
            ],
            kubeconfig=kubeconfig,
        )
        if not ok:
            raise SddcError(f"could not read ingress: {err.strip()}")
        click.echo(f"{namespace}/{ingress_name} {BODY_SIZE_ANNOTATION}={current or '<unset>'}")

    @dapo_group.command("recover-portal")
    @click.option("--kubeconfig", default=None, envvar="KUBECONFIG")
    @click.option("--timeout", default=180, show_default=True, help="Rollout-status timeout (seconds) per deployment.")
    @click.option("--dry-run", is_flag=True, help="Print the deployments that would be restarted without acting.")
    def recover_portal(kubeconfig: str | None, timeout: int, dry_run: bool) -> None:
        """Roll-restart the DAP front-ends that hold stale CoreDNS-cached pod IPs.

        Targets the deployments whose backends are pinned to in-cluster DNS
        names without a refresh resolver. Order matches the dependency chain:
        portal-haproxy first, then portal-nginx, IAM services, and the
        orchestrator nginx gateway.

        Run after ``sddc dapo dns-zone add`` or any CoreDNS configmap change
        that triggers a coredns pod rollover.
        """
        for ns, name in PORTAL_RECOVERY_TARGETS:
            if dry_run:
                click.echo(f"would restart: -n {ns} deployment/{name}")
                continue
            click.echo(f"restarting -n {ns} deployment/{name} ...")
            ok, _, err = kubectl_cmd(
                ["-n", ns, "rollout", "restart", "deployment", name],
                kubeconfig=kubeconfig,
            )
            if not ok:
                raise SddcError(f"rollout restart failed for {ns}/{name}: {err.strip()}")
            ok, _, err = kubectl_cmd(
                ["-n", ns, "rollout", "status", "deployment", name, f"--timeout={timeout}s"],
                kubeconfig=kubeconfig,
                timeout=timeout + 30,
            )
            if not ok:
                raise SddcError(f"rollout status failed for {ns}/{name}: {err.strip()}")
        if not dry_run:
            click.echo("portal stack rolling-restart complete.")
