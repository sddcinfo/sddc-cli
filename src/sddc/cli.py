"""Main Click CLI app for sddc."""

import importlib.util

import click

from sddc import __version__

# Re-export the shared context helpers - moved to sddc.context to break
# a circular import between this module and the concrete command
# modules registered at the bottom of this file. All existing callers
# that imported these from sddc.cli keep working via these re-exports.
from sddc.context import (  # noqa: F401
    ClusterContext,
    NodeContext,
    SddcContext,
    pass_context,
    pass_node_context,
    pass_sddc_context,
    run_on_nodes,
    run_on_nodes_ssh,
)


@click.group()
@click.option("--node", "-n", "node_names", multiple=True, help="Node hostname(s) to target.")
@click.option("--nodes", "node_csv", default=None, help="Comma-separated list of node hostnames or IPs.")
@click.option("--all", "all_nodes", is_flag=True, help="Target all nodes from nodes.json.")
@click.option("--json", "json_mode", is_flag=True, help="Output in JSON format.")
@click.option("--verbose", "-v", is_flag=True, help="Verbose output.")
@click.option("--config-dir", default=None, help="Override config directory location.")
@click.version_option(version=__version__, prog_name="sddc")
@click.pass_context
def cli(ctx, node_names, node_csv, all_nodes, json_mode, verbose, config_dir):
    """sddc - SDDC Infrastructure Management CLI"""
    # Set up NodeContext for BMC commands (lazy -- credentials and nodes
    # are only loaded when a BMC command actually accesses them)
    nctx = NodeContext()
    nctx.json_mode = json_mode
    nctx.verbose = verbose
    nctx.config_dir = config_dir
    nctx._node_names = node_names
    nctx._node_csv = node_csv
    nctx._all_nodes = all_nodes

    ctx.obj = nctx

    # Also store an SddcContext for cluster-wide commands
    sctx = SddcContext()
    sctx.node_ctx = nctx
    sctx.cluster_ctx = ClusterContext(config_dir)
    sctx.json_mode = json_mode
    sctx.verbose = verbose
    sctx.config_dir = config_dir
    ctx.meta["sddc_ctx"] = sctx


# ── BMC (node-targeted) ──
from sddc.commands.bios import bios
from sddc.commands.bmc import bmc
from sddc.commands.boot import boot
from sddc.commands.console import console
from sddc.commands.firmware import firmware
from sddc.commands.incusos import incusos
from sddc.commands.inventory import inventory
from sddc.commands.power import power
from sddc.commands.raw import raw
from sddc.commands.rescue import rescue
from sddc.commands.sensors import sensors
from sddc.commands.sol import sol
from sddc.commands.virtual_media import virtual_media

cli.add_command(power)
cli.add_command(boot)
cli.add_command(sensors)
cli.add_command(sol)
cli.add_command(console)
cli.add_command(virtual_media, name="virtual-media")
cli.add_command(inventory)
cli.add_command(firmware)
cli.add_command(raw)
cli.add_command(rescue)
cli.add_command(incusos)
cli.add_command(bios)
cli.add_command(bmc)

# Register ISO provisioning subcommands under incusos
from sddc.commands.incusos_iso import (
    clean_staging,
    discover_disks,
    generate_iso,
    install,
    provision,
    verify_iso_signing,
)

incusos.add_command(generate_iso)
incusos.add_command(install)
incusos.add_command(discover_disks)
incusos.add_command(provision)
incusos.add_command(clean_staging)
incusos.add_command(verify_iso_signing)

# ── Cluster (cluster-wide) ──
from sddc.commands.cluster import cluster
from sddc.commands.k8s import k8s
from sddc.commands.linstor import linstor
from sddc.commands.secrets import secrets
from sddc.commands.talos import talos

cli.add_command(cluster)
cli.add_command(linstor)
cli.add_command(k8s)
cli.add_command(talos)
cli.add_command(secrets)

# ── TrueNAS (SSH-based) ──
from sddc.commands.truenas import truenas

cli.add_command(truenas)

# ── MikroTik (RouterOS API / SSH) ──
from sddc.commands.mikrotik import mikrotik

cli.add_command(mikrotik)

# ── Cloudflare (API) ──
from sddc.commands.cloudflare import cloudflare

cli.add_command(cloudflare)

# Remote support over Cloudflare Zero Trust (sddc remote)
from sddc.commands.remote import remote

cli.add_command(remote)

# ── Credentials (age-encrypted) ──
from sddc.commands.creds import creds

cli.add_command(creds)

# Import and register code-quality commands (ruff/mypy/pytest wrappers)
from sddc.commands.precommit import precommit
from sddc.commands.quality import format_cmd, lint, playwright_install, test, typecheck
from sddc.commands.release import release
from sddc.commands.release_two_repo import (
    branch_align as release_branch_align,
)
from sddc.commands.release_two_repo import (
    finalize as release_finalize,
)
from sddc.commands.release_two_repo import (
    init_private as release_init_private,
)
from sddc.commands.release_two_repo import (
    publish_all as release_publish_all,
)
from sddc.commands.release_two_repo import (
    snapshot_public as release_snapshot_public,
)
from sddc.commands.release_two_repo import (
    status as release_status,
)
from sddc.commands.release_two_repo import (
    wipe_and_publish as release_wipe_and_publish,
)
from sddc.commands.security import security

cli.add_command(lint)
cli.add_command(format_cmd, name="format")
cli.add_command(typecheck)
cli.add_command(test)
cli.add_command(playwright_install)
cli.add_command(precommit)
cli.add_command(security)
release.add_command(release_branch_align, name="branch-align")
release.add_command(release_init_private, name="init-private")
release.add_command(release_wipe_and_publish, name="wipe-and-publish")
release.add_command(release_publish_all, name="publish-all")
release.add_command(release_snapshot_public, name="snapshot-public")
release.add_command(release_status, name="status")
release.add_command(release_finalize, name="finalize")
cli.add_command(release)

# Import and register command groups -- Website (Astro + Cloudflare Workers)
from sddc.commands.website import website

cli.add_command(website)

# ── GB10 (NVIDIA GB10 management) ──
from sddc.commands.gb10 import gb10

cli.add_command(gb10)

# `sddc admin` is a host-neutral alias for the :4443 console (the same Command
# tree as `sddc gb10 admin`). The console is host-aware (host_gate refuses
# appliance-only routes off gb10), so the control plane is reachable by one
# verb on the appliance, a linux-server, or macOS. Importing gb10_admin also
# attaches the group to the gb10 parent via its decorator (side effect).
from sddc.commands.gb10_admin import admin as _admin_console

cli.add_command(_admin_console, name="admin")

# `sddc scribe`: linux-server GPU mode arbitration for meeting-scribe (the box
# flock broker shared with aidp; the GB10 uses `sddc k3s mode` instead).
from sddc.commands.scribe import scribe

cli.add_command(scribe)

# Import and register `sddc trial` (clean-slate clone + venv + CI for
# public-track repos like dapcli; isolates $HOME so the real config
# is never touched).
from sddc.commands.trial import trial as trial_cmd

cli.add_command(trial_cmd)

# Import and register blueprint engine commands (validate / plan / apply / catalog)
from sddc.commands.blueprint import blueprint as blueprint_cmd

cli.add_command(blueprint_cmd, name="blueprint")

# ── ppt (Office.js add-in + Qwen backend) ──
from sddc.commands.ppt import ppt as ppt_cmd

cli.add_command(ppt_cmd, name="ppt")

# Import and register speakerphone shim (forwards to meeting-scribe CLI)
from sddc.commands.speakerphone import speakerphone as speakerphone_cmd

cli.add_command(speakerphone_cmd, name="speakerphone")

# Import and register DAP catalog client (Phase 6 - browser-auth, no MCP)
from sddc.commands.dap import dap as dap_cmd

cli.add_command(dap_cmd, name="dap")

# Import and register on-prem Dell Automation Platform deploy (NEO).
# Separate from `sddc dap` (SaaS catalog) - this is the cluster install.
from sddc.commands.dapo import dapo as dapo_cmd

cli.add_command(dapo_cmd, name="dapo")

# Import and register the community-OKD compact-cluster deploy.
# Standard OpenShift/Kubernetes alternative to the Talos/LINSTOR stack;
# community/free only (OKD + Rook-Ceph + upstream KubeVirt).
from sddc.commands.okd import okd as okd_cmd

cli.add_command(okd_cmd, name="okd")

# Import and register HuggingFace Hub subcommands (model download, cache ops)
from sddc.commands.hf import hf

cli.add_command(hf)

# Import and register imagegen (SwarmUI/ComfyUI GPU-exclusive image-gen mode)
from sddc.commands.imagegen import imagegen

cli.add_command(imagegen)

# Import and register comic (build + publish a webcomic Cloudflare Pages site)
from sddc.commands.comic import comic

cli.add_command(comic)

# Import and register photo (thin front over the photo-forge still-photo engine)
from sddc.commands.photo import photo

cli.add_command(photo)

# Import and register aigw (LiteLLM AI gateway in front of the coding vLLM engine)
from sddc.commands.aigw import aigw

cli.add_command(aigw)

# Import and register vultr (instances behind the Japanese egress node)
from sddc.commands.vultr import vultr

cli.add_command(vultr)

# Import and register egress (the Japanese egress node's lifecycle)
from sddc.commands.egress import egress

cli.add_command(egress)

# ── gpu (topology + utilization snapshot) ──
from sddc.commands.gpu import gpu

cli.add_command(gpu)

# Import and register full-stack observability (Prometheus/Grafana +
# every SDDC-layer exporter across both clusters). This is the single
# canonical path - it superseded and replaced `sddc k8s
# deploy-monitoring`, which has been removed.
from sddc.commands.monitoring import monitoring

cli.add_command(monitoring)

# ── gb10 monitor ──
from sddc.commands.monitor import monitor

gb10.add_command(monitor)

# Note: ``sddc gb10 hotspot`` was removed in the Phase 4 dead-code
# pass. It was the legacy rotating-SSID "meeting mode" surface,
# deprecation-warning-only since 2026-05, replaced end-to-end by
# ``meeting-scribe wifi up/down/status``. The package
# ``sddc.commands.hotspot`` + ``tests/test_hotspot_reconcile.py``
# are deleted; the NM connection ``meeting-scribe-meeting`` is no
# longer generated anywhere.

# ── gb10 iphone-wan (independent surface) ──
from sddc.commands.iphone_wan import iphone_wan

gb10.add_command(iphone_wan)

# ── gb10 warp (Cloudflare WARP WireGuard) ──
from sddc.commands.warp import warp

gb10.add_command(warp)

# ── gb10 ap (always-on AP survivability service) ──
from sddc.commands.gb10_ap import ap as gb10_ap

gb10.add_command(gb10_ap, name="ap")

# ── gb10 net (connectivity status/test/menu) ──
from sddc.commands.gb10_net import net as gb10_net

gb10.add_command(gb10_net, name="net")

# ── gb10 evacuate (handback: audit/bundle/rescue/verify/clear state machine) ──
# Private-clone-only (the public release tree drops the package via .gitignore),
# so only wire it up when it is actually present.
if importlib.util.find_spec("sddc.commands.gb10_evacuate") is not None:
    from sddc.commands.gb10_evacuate import evacuate as gb10_evacuate

    gb10.add_command(gb10_evacuate, name="evacuate")

# Register gb10 onboard - zero-touch fresh GB10 setup via k3s
# Register gb10 ensure-delladmin - create the delladmin operator account (new user)
import sddc.commands.gb10_admin
import sddc.commands.gb10_adopt

# Register gb10 apt - keep Debian packages at (or above) a committed baseline
import sddc.commands.gb10_apt

# Register gb10 compliance - aggregate firmware + apt baseline verdict (meeting-scribe contract)
import sddc.commands.gb10_compliance

# Register gb10 dev - sync the local dev tree onto this box's live services (pre-publish preview)
import sddc.commands.gb10_dev

# Register gb10 firmware - host firmware/driver updates via fwupd + LVFS (EC, UEFI, dbx, TBT)
import sddc.commands.gb10_firmware

# Register gb10 ensure-lifeline - stand up :4443 console + remote support before heavy onboard steps
import sddc.commands.gb10_lifeline
import sddc.commands.gb10_onboard

# ── gb10 serve (PXE provisioning for bare GB10 imaging) ──
import sddc.commands.gb10_serve

# ── gb10 travel-router (local AP+STA orchestration) ──
import sddc.commands.gb10_travel_router
import sddc.commands.gb10_upgrade

# Register gb10 versions/remediate - minimum-version posture + one-click fixes (delegates to meeting-scribe)
import sddc.commands.gb10_versions  # noqa: F401 - registers @gb10.command("versions"/"remediate") as side-effect

# ── k3s (single-node cluster) ──
from sddc.commands.k3s import k3s as k3s_cmd

cli.add_command(k3s_cmd, name="k3s")

# Import and register the splatfarm pipeline-pod commands (self-contained k3s-pod
# splat pipeline for GB10 / amd-gaming / cloud).
from sddc.commands.splatfarm import splatfarm as splatfarm_cmd

cli.add_command(splatfarm_cmd, name="splatfarm")

# Import and register the AI Data Platform lifecycle (amd-gaming x86 production
# box; the GB10 runs the same chart dormant via `sddc k3s mode aidp`).
from sddc.commands.aidp import aidp as aidp_cmd

cli.add_command(aidp_cmd, name="aidp")

# ── GL.iNet travel-router (GL-BE10000) ──
from sddc.commands.gl import gl

cli.add_command(gl)

# Import and register local Claude Code / multi-agent usage analytics
# (`claude usage` wraps ccusage for cross-agent daily token+cost; `claude
# sessions` parses ~/.claude/projects JSONL for per-session detail). Local-only.
from sddc.commands.claude_usage import claude as claude_cmd

cli.add_command(claude_cmd, name="claude")

# Import and register repository nerd-stats (`repo stats`): local git +
# line-count analytics across repos/* and the sddc-cli subtree. Local-only.
# `repo rename-check`: detect GitHub repo renames and realign stale local
# remote URLs (run after repos are renamed on GitHub elsewhere).
from sddc.commands.repo_audit.cli import audit as repo_audit
from sddc.commands.repo_dependabot import dependabot as repo_dependabot
from sddc.commands.repo_preflight import preflight as repo_preflight
from sddc.commands.repo_push import push_cmd as repo_push_cmd
from sddc.commands.repo_rename import rename_check as repo_rename_check
from sddc.commands.repo_stats import repo as repo_cmd
from sddc.commands.repo_wiki.cli import wiki as repo_wiki

repo_cmd.add_command(repo_rename_check, name="rename-check")
repo_cmd.add_command(repo_preflight, name="preflight")
repo_cmd.add_command(repo_audit, name="audit")
repo_cmd.add_command(repo_push_cmd, name="push")
repo_cmd.add_command(repo_wiki, name="wiki")
repo_cmd.add_command(repo_dependabot, name="dependabot")

cli.add_command(repo_cmd, name="repo")
