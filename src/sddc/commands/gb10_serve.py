"""sddc gb10 serve - PXE provisioning server for bare GB10 onboarding.

Deploys a k3s-native provisioning stack (dnsmasq + nginx + provision-api)
that boots a fresh GB10 from PXE, runs Ubuntu autoinstall, and delivers
all artifacts (the DGX OS boot chain, repos, wheels, sddc-cli) over the
local LAN - no outbound internet required on the target machine.

Usage:
  sddc gb10 serve up [--iface <eth>] [--base-iso <path>] [--data-path <path>]
  sddc gb10 serve down
  sddc gb10 serve status [--json]
  sddc gb10 serve clients [--json]
  sddc gb10 serve logs [dnsmasq|nginx|provision-api] [--follow]
  sddc gb10 serve build-images [--push]
  sddc gb10 serve build-cli-wheelhouse
  sddc gb10 serve stage-iso [--base-iso <path>]

The provisioning server binds on 10.88.0.1/24 (LAN port). This does NOT
conflict with the WiFi AP (10.42.0.0/24) or k3s pod/service CIDRs. All
provisioning traffic is plain HTTP over the isolated LAN - the initrd has
no trust anchor for a self-signed cert, and the LAN is dedicated to one
client at a time.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import click

from sddc.commands.gb10 import gb10
from sddc.commands.gb10_git import public_repo_url
from sddc.commands.gb10_serve_cache import (
    _stage_hf_models,
    _stage_mise_python,
)
from sddc.commands.gb10_serve_common import (
    _DEFAULT_BASE_ISO,
    _DEFAULT_DATA_PATH,
    _DEFAULT_HOSTNAME,
    _DHCP_RANGE,
    _IMAGES,
    _LAN_IP,
    _NGINX_HTTP_PORT,
    _PROVISION_NAMESPACE,
    _PROVISION_PORT,
    _PROVISION_RELEASE,
    _helm,
    _helm_chart_path,
    _kubectl,
    _run,
    _write_sha_sidecar,
)
from sddc.commands.gb10_serve_iso import (
    _build_customized_iso,
    _stage_iso_boot,
    _stage_signed_efi,
)
from sddc.commands.gb10_serve_manifest import (
    assert_manifest_complete,
    read_manifest,
    write_manifest_fields,
)
from sddc.commands.gb10_serve_net import (
    _clear_direct_lan_profile,
    _detect_lan_iface,
    _ensure_direct_lan_profile,
    _iface_ipv4,
    _install_lan_dispatcher,
    _preflight_iface,
    _remove_lan_dispatcher,
    _resolve_mode,
    _subnet_address,
)
from sddc.commands.gb10_serve_wheels import (
    _stage_repo_wheels,
    build_cli_wheelhouse,
)
from sddc.output import SddcError

# A0 LAN isolation preflight + mode/NM-profile helpers live in gb10_serve_net
# (imported above). The rest of this module is staging + the serve commands.
#
# A5: container image build + offline wheelhouse staging
# ─────────────────────────────────────────────────────────────────────────────


def _provisioning_repo() -> Path:
    """The provisioning tree root (parent of helm/gb10-provision).

    It's part of the monorepo (no own .git / pyproject.toml), so derive it from
    the resolved Helm chart path rather than _find_repo's package markers.
    """
    return _helm_chart_path().parent.parent


def _build_image(name: str, tag: str, push: bool) -> None:
    import os
    import tempfile

    context = _provisioning_repo() / "containers" / name
    if not (context / "Dockerfile").exists():
        raise SddcError(f"Dockerfile not found for {name} at {context}")
    if shutil.which("buildah") is None:
        raise SddcError("buildah not found on PATH (the build path is daemonless rootless buildah)")
    click.echo(f"  Building {tag} ...")
    build = subprocess.run(["buildah", "bud", "--isolation", "chroot", "-t", tag, str(context)], check=False)
    if build.returncode != 0:
        raise SddcError(f"buildah build failed for {name}")
    # Export to a docker-archive and import into k3s containerd so the Helm pods
    # can pull locally. A roomy dir + finally-cleanup so a failed import never
    # leaves the tar behind. No docker daemon involved.
    archive_root = Path("/data/tmp") if os.access("/data", os.W_OK) else Path(tempfile.gettempdir())
    archive_root.mkdir(parents=True, exist_ok=True)
    tar = archive_root / f"{name}.tar"
    try:
        save = subprocess.run(["buildah", "push", tag, f"docker-archive:{tar}:{tag}"], check=False)
        if save.returncode != 0:
            raise SddcError(f"buildah push to archive failed for {tag}")
        imp = subprocess.run(["sudo", "k3s", "ctr", "images", "import", str(tar)], check=False)
        if imp.returncode != 0:
            raise SddcError(f"k3s ctr images import failed for {tag}")
    finally:
        tar.unlink(missing_ok=True)
    if push:
        ref = f"ghcr.io/{tag}"
        subprocess.run(["buildah", "tag", tag, ref], check=False)
        subprocess.run(["buildah", "push", ref], check=False)
    click.secho(f"  {tag}: built + imported into containerd.", fg="green")


def _images_present_in_containerd() -> bool:
    result = _run(["sudo", "k3s", "ctr", "images", "list", "-q"], check=False)
    return all(tag in result.stdout for tag in _IMAGES.values())


# ─────────────────────────────────────────────────────────────────────────────
# Artifact staging (repos bundles + cloud-init templates)
# ─────────────────────────────────────────────────────────────────────────────


def _stage_repo_bundles(data_path: Path) -> None:
    """Stage PUBLIC-only bundles (fresh public clone, --branches --tags) for onboard."""
    import tempfile

    repos_dir = data_path / "repos"
    repos_dir.mkdir(parents=True, exist_ok=True)
    for name in ("meetingscribe", "autosre"):
        url = public_repo_url(name)
        bundle = repos_dir / f"{name}.bundle"
        click.echo(f"  Bundling {name} from public release ({url}) ...")
        with tempfile.TemporaryDirectory(prefix=f"sddc-pub-{name}-") as tmp:
            clone = Path(tmp) / name
            r = _run(["git", "clone", url, str(clone)], timeout=300, check=False)
            if r.returncode != 0:
                raise SddcError(f"git clone of public {name} ({url}) failed - published yet? {r.stderr.strip()[:160]}")
            r = _run(
                ["git", "-C", str(clone), "bundle", "create", str(bundle), "--branches", "--tags"],
                timeout=180,
                check=False,
            )
            if r.returncode != 0:
                raise SddcError(f"git bundle failed for {name}: {r.stderr[:160]}")
        click.secho(f"  {name}.bundle staged (public-only)", fg="green")


# The complete meeting-scribe + autosre appliance image set, derived from the
# Helm charts' image refs (meeting-scribe diarize/tts/asr + autosre vllm/browser/
# dropbox/proxies). This is the single source of truth: `_stage_images` exports
# exactly these and records them in the manifest, and `sddc gb10 onboard` feeds
# that manifest list to `k3s import-images` - so staging and import never drift.
# autoswe-journey-server is intentionally absent (a different product, not part
# of this appliance).
# Refs are FULLY-NORMALIZED on purpose. The kubelet/CRI looks images up by their
# canonical ref (e.g. "docker.io/library/scribe-tts:latest"), so with
# imagePullPolicy=Never a target that only has the bare "scribe-tts:latest" tag
# gets ErrImageNeverPull. Exporting (and thus importing) the canonical ref makes
# the lookup succeed; the charts' short pod refs still resolve to it. (The dev
# host happens to carry both tags, which is why its own pods work either way.)
_APPLIANCE_IMAGES = (
    "docker.io/library/pyannote-diarize:latest",
    "docker.io/library/scribe-tts:latest",
    "docker.io/library/scribe-vllm-asr:latest",
    "docker.io/vllm/vllm-openai:latest",
    "ghcr.io/browserless/chromium:latest",
    "docker.io/filebrowser/filebrowser:v2.32.0",
    "docker.io/willfarrell/autoheal:latest",
    "docker.io/library/autosre-codex-proxy:latest",
    "docker.io/library/autosre-proxy:latest",
)


def _stage_helm(data_path: Path) -> str:
    """Stage the helm binary for offline install on the target.

    helm drives the k3s deploys but is bundled by neither k3s nor the DGX OS
    image. It's a single statically-linked binary (matching the target's arch),
    so copy this host's helm into the provisioning tree; onboard installs it to
    /usr/local/bin before deploying. Returns the staged relative path.
    """
    helm = shutil.which("helm")
    if not helm:
        raise SddcError("helm not found on the provisioning host - install it first so it can be staged for the target")
    bin_dir = data_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    dst = bin_dir / "helm"
    shutil.copy2(helm, dst)
    dst.chmod(0o755)
    _write_sha_sidecar(dst)
    write_manifest_fields(data_path, {"helm": {"path": "bin/helm"}})
    click.secho(f"  helm staged ({helm} → {dst})", fg="green")
    return "bin/helm"


def _stage_images(data_path: Path) -> None:
    """Export the meeting-scribe + autosre appliance OCI images for offline import."""
    images_dir = data_path / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []
    for image in _APPLIANCE_IMAGES:
        safe = image.replace("/", "_").replace(":", "_")
        tar = images_dir / f"{safe}.tar"
        # Re-export when the tar is missing OR empty - a prior export that failed
        # (e.g. a ref typo) leaves a 0-byte file; skipping on mere existence
        # would ship a corrupt image the target can't import.
        if tar.exists() and tar.stat().st_size > 0:
            staged.append(image)
            continue
        result = subprocess.run(
            ["sudo", "k3s", "ctr", "images", "export", str(tar), image],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        if result.returncode != 0 or not tar.exists() or tar.stat().st_size == 0:
            click.secho(f"  WARNING: could not export {image}: {result.stderr[:120]}", fg="yellow")
            tar.unlink(missing_ok=True)  # never leave a poison 0-byte tar behind
            continue
        _write_sha_sidecar(tar)
        staged.append(image)
        click.secho(f"  {image}: staged", fg="green")
    # Record the staged set so onboard imports exactly what serve produced.
    write_manifest_fields(data_path, {"images": staged})


def _collect_mgmt_pubkeys(extra: tuple[str, ...] = ()) -> list[str]:
    """Management SSH public keys to install on provisioned delladmin accounts.

    Sources (deduped): the operator's ``~/.ssh/*.pub`` + ``~/.ssh/authorized_keys``
    (so the same keys that reach THIS box reach the targets) plus any explicit
    --ssh-pubkey paths. This is what lets us later ``ssh delladmin@<target>``
    over the admin WiFi for maintenance - no cabling.
    """
    keys: list[str] = []
    ssh_dir = Path.home() / ".ssh"
    sources = list(ssh_dir.glob("*.pub")) + [ssh_dir / "authorized_keys"] + [Path(p) for p in extra]
    for src in sources:
        if not src.exists():
            continue
        for line in src.read_text().splitlines():
            line = line.strip()
            if line.startswith(("ssh-", "ecdsa-", "sk-")) and line not in keys:
                keys.append(line)
    return keys


def _stage_ssh_keys(data_path: Path, keys: list[str]) -> None:
    """Write management pubkeys to {data_path}/ssh_authorized_keys (provision-api reads it)."""
    dest = data_path / "ssh_authorized_keys"
    if not keys:
        click.secho(
            "  WARNING: no management SSH pubkeys found (~/.ssh/*.pub) - provisioned "
            "delladmin will be password-only. Add a key or pass --ssh-pubkey.",
            fg="yellow",
        )
        dest.write_text("")
        return
    dest.write_text("\n".join(keys) + "\n")
    click.secho(f"  staged {len(keys)} management SSH pubkey(s) for delladmin.", fg="green")


def _ensure_data_dirs(data_path: Path) -> None:
    for sub in ("images", "wheels", "repos", "www", "tftp", "state", "hf", "mise", "apt", "fwupd"):
        (data_path / sub).mkdir(parents=True, exist_ok=True)


def _assert_boot_chain_staged(data_path: Path) -> None:
    """Lighter check for --boot-chain-only: the PXE boot artifacts + lan/python."""
    doc = read_manifest(data_path)
    missing = []
    if not doc.get("target_python"):
        missing.append("manifest.target_python")
    if not (doc.get("lan") or {}).get("ip"):
        missing.append("manifest.lan.ip")
    # Signed shim+grubnet chain → grub.cfg → HTTP kernel/initrd; casper netboots dgx.iso.
    for rel in (
        "tftp/bootaa64.efi",
        "tftp/grubaa64.efi",
        "tftp/grub/grub.cfg",
        "www/casper/vmlinuz",
        "www/casper/initrd",
        "www/dgx.iso",
    ):
        if not (data_path / rel).exists():
            missing.append(rel)
    if missing:
        raise SddcError("boot chain incomplete - missing: " + ", ".join(missing) + "\n  Re-run stage-iso.")


# ─────────────────────────────────────────────────────────────────────────────
# CLI group
# ─────────────────────────────────────────────────────────────────────────────


@gb10.group("serve")
def serve() -> None:
    """PXE provisioning server for zero-touch GB10 imaging."""


@serve.command("up")
@click.option("--iface", default=None, help="LAN interface to bind (e.g. eth1). Auto-detected if omitted.")
@click.option(
    "--base-iso",
    "base_iso",
    type=click.Path(path_type=Path),
    default=_DEFAULT_BASE_ISO,
    show_default=True,
    help="Dell DGX OS recovery ISO to serve.",
)
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
    help="Directory to stage provisioning artifacts.",
)
@click.option(
    "--mode",
    type=click.Choice(["auto", "direct", "proxy"]),
    default="auto",
    show_default=True,
    help="direct: full DHCP on an isolated 10.88.0.1/24 LAN (two GB10s back-to-back); the LAN IP is "
    "pinned via a persistent NetworkManager profile so it survives reboot. "
    "proxy: proxy-DHCP on a shared L2 switch - coexists with the existing DHCP, no "
    "address handout, binds PXE on this box's existing IP (which MUST be a stable DHCP reservation "
    "or static lease - it is baked into both the pods and the staged ISO). auto picks proxy when an "
    "existing DHCP server is detected.",
)
@click.option("--skip-staging", is_flag=True, help="Skip artifact staging (use when already populated).")
@click.option(
    "--ssh-pubkey",
    "ssh_pubkey",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Extra SSH public-key file to install on provisioned delladmin accounts "
    "(in addition to the operator's ~/.ssh/*.pub). Repeatable.",
)
@click.option(
    "--boot-chain-only",
    is_flag=True,
    help="Stage only the PXE boot chain (ISO + grub + cloud-init + images), skipping the "
    "onboard wheelhouses/bundles. Use to bring up + test the iPXE path on its own; the "
    "post-install onboard staging is added later by a full `serve up`.",
)
def serve_up(
    iface: str | None,
    base_iso: Path,
    data_path: Path,
    mode: str,
    skip_staging: bool,
    ssh_pubkey: tuple[str, ...],
    boot_chain_only: bool,
) -> None:
    """Preflight, stage artifacts, deploy the k3s provisioning stack (direct or proxy).

    \b
    Steps:
      1. Detect iface + mode (direct=isolated full DHCP / proxy=shared-switch DHCP)
      2. direct → assign 10.88.0.1/24; proxy → use the iface's existing IP
      3. Stage artifacts (ISO boot chain, wheelhouses, bundles, manifest)
      4. Assert manifest is complete
      5. helm install gb10-provision

    A fresh GB10 then PXE-boots, runs Ubuntu autoinstall, and onboards itself
    from the boot server - no outbound internet required.
    """
    click.secho("\n=== sddc gb10 serve up ===", bold=True)

    click.echo("\n[1/5] Interface + mode ...")
    if iface is None:
        iface = _detect_lan_iface()
    mode = _resolve_mode(iface, mode)
    click.echo(f"  Interface: {iface}   Mode: {mode}")
    if mode != "direct":
        # Drop any persistent direct-mode profile BEFORE preflight/iface read so a
        # leftover static 10.88.0.1 can't be mistaken for the proxy bind address.
        _clear_direct_lan_profile(iface)
    _preflight_iface(iface, mode)

    if mode == "direct":
        _ensure_direct_lan_profile(iface)
        lan_ip, dhcp_subnet = _LAN_IP, ""
        lan_meta = {"iface": iface, "ip": lan_ip, "mode": mode, "range": _DHCP_RANGE}
    else:  # proxy
        ip, prefix = _iface_ipv4(iface)
        lan_ip = ip  # bind PXE/TFTP/HTTP on the box's existing address
        dhcp_subnet = _subnet_address(ip, prefix)
        click.echo(f"  proxy-DHCP on {lan_ip} (subnet {dhcp_subnet}) - coexists with the existing DHCP")
        # Nothing hardcodes this IP: pods bind the live iface address (published
        # by lan-setup), the boot chain uses grub's ${net_default_server}, and
        # the NM dispatcher rolls the pods on a lease change. No reservation.
        click.secho(
            f"  proxy binds the live lease ({lan_ip} now) - no DHCP reservation required. Pods + the "
            "boot chain resolve the address dynamically, and a lease change auto-rolls the pods to "
            "rebind (convergence between sessions).",
            fg="green",
        )
        lan_meta = {"iface": iface, "ip": lan_ip, "mode": mode, "proxy_subnet": dhcp_subnet}
    write_manifest_fields(data_path, {"lan": lan_meta})

    # From here on, a direct-mode failure must roll back the persistent LAN
    # profile so a half-finished run can't leave a dangling static 10.88.0.1
    # that a later proxy/auto run would misread as the bind address.
    try:
        if skip_staging:
            click.echo("\n[2/5] Artifact staging skipped (--skip-staging).")
        else:
            click.echo("\n[2/5] Staging provisioning artifacts ...")
            _ensure_data_dirs(data_path)
            ssh_keys = _collect_mgmt_pubkeys(ssh_pubkey)
            target_py = _stage_iso_boot(data_path, base_iso)
            _stage_signed_efi(data_path)  # Secure-Boot netboot: shim+grubnet+grub.cfg (IP-agnostic)
            # Customized dgx.iso: OEM cloud-init seed (delladmin + keys + OOBE skip
            # + onboarding). IP-agnostic - the seed resolves the server at install
            # from the boot cmdline (grub ${net_default_server}).
            _build_customized_iso(base_iso, data_path, ssh_keys=ssh_keys, hostname=_DEFAULT_HOSTNAME)
            _stage_ssh_keys(data_path, ssh_keys)
            _stage_images(data_path)
            _stage_helm(data_path)
            if boot_chain_only:
                click.secho("  boot-chain-only: skipping onboard wheelhouses/bundles.", fg="yellow")
            else:
                _stage_repo_bundles(data_path)
                _stage_repo_wheels(data_path, target_py)
                build_cli_wheelhouse(data_path, target_py)
                # 100%-offline caches (target only has the slow GL uplink): the
                # full HF model set + a prepared mise/python runtime, served on the
                # LAN. (signed apt repo + fwupd cabs land here next.)
                _stage_mise_python(data_path)
                _stage_hf_models(data_path)

        click.echo("\n[3/5] Verifying manifest completeness ...")
        if boot_chain_only:
            _assert_boot_chain_staged(data_path)
            click.secho("  boot chain staged (iso + target_python + lan).", fg="green")
        else:
            assert_manifest_complete(data_path)
            click.secho("  manifest.yaml complete.", fg="green")

        click.echo("\n[4/5] Ensuring container images present ...")
        if not _images_present_in_containerd():
            click.secho("  gb10-* images missing from containerd - building.", fg="yellow")
            for name, tag in _IMAGES.items():
                _build_image(name, tag, push=False)

        click.echo("\n[5/5] Deploying provisioning stack via Helm ...")
        _helm_deploy(iface, data_path, mode=mode, lan_ip=lan_ip, dhcp_subnet=dhcp_subnet)
        _install_lan_dispatcher(iface)  # roll pods to rebind on a later iface-IP change
    except BaseException:
        if mode == "direct":
            click.secho("  serve up failed - rolling back the direct-mode LAN profile.", fg="yellow")
            _clear_direct_lan_profile(iface)
        raise

    click.secho(f"\n✓ Provisioning server ready at http://{lan_ip}  (mode: {mode})", fg="green", bold=True)
    click.echo(
        "  Set the fresh GB10 to PXE-boot (`sddc gb10 serve pxe-boot --host <ip>` or efibootmgr).\n"
        "  Monitor: sddc gb10 serve status / sddc gb10 serve clients"
    )


def _helm_deploy(iface: str, data_path: Path, *, mode: str, lan_ip: str, dhcp_subnet: str) -> None:
    chart = _helm_chart_path()
    node = _kubectl(["get", "nodes", "--no-headers", "-o", "custom-columns=NAME:.metadata.name"])
    node_name = node.stdout.strip().splitlines()[0] if node.returncode == 0 and node.stdout.strip() else ""
    args = [
        "upgrade",
        "--install",
        _PROVISION_RELEASE,
        str(chart),
        "--namespace",
        _PROVISION_NAMESPACE,
        "--create-namespace",
        "--set",
        f"lanIface={iface}",
        "--set",
        f"lanIp={lan_ip}",
        "--set",
        f"dataPath={data_path}",
        "--set",
        f"provisionPort={_PROVISION_PORT}",
        "--set",
        f"nginxHttpPort={_NGINX_HTTP_PORT}",
        "--set",
        f"dnsmasq.mode={mode}",
    ]
    if mode == "proxy":
        args += ["--set", f"dnsmasq.proxySubnet={dhcp_subnet}"]
    if node_name:
        args += ["--set", f"nodeName={node_name}"]
    result = _helm(args, timeout=300)
    if result.returncode != 0:
        raise SddcError(f"helm install failed:\n{result.stderr[:500]}")
    click.secho("  Provisioning stack deployed.", fg="green")


@serve.command("down")
def serve_down() -> None:
    """Uninstall the provisioning stack (artifacts remain on disk)."""
    result = _helm(["uninstall", _PROVISION_RELEASE, "-n", _PROVISION_NAMESPACE], timeout=120)
    if result.returncode != 0:
        click.secho(f"WARNING: helm uninstall: {result.stderr[:200]}", fg="yellow")
    else:
        click.secho("Provisioning stack removed.", fg="green")
    # Tear down the host state too, so `down` fully reverts what `up` set up
    # (no stale 10.88.0.1, no orphan dispatcher firing on later lease changes).
    lan_iface = (read_manifest(_DEFAULT_DATA_PATH).get("lan") or {}).get("iface")
    _clear_direct_lan_profile(lan_iface)
    _remove_lan_dispatcher()
    click.echo("Artifacts remain at /data/provision - run `serve up --skip-staging` to redeploy.")


@serve.command("status")
@click.option("--json", "json_mode", is_flag=True, help="Emit machine-readable JSON.")
def serve_status(json_mode: bool) -> None:
    """Show pod status and serving summary for the provisioning stack."""
    pods = _kubectl(["get", "pods", "-n", _PROVISION_NAMESPACE, "-o", "json"])
    pod_phases: list[dict[str, str]] = []
    if pods.returncode == 0 and pods.stdout.strip():
        try:
            for item in json.loads(pods.stdout).get("items", []):
                pod_phases.append(
                    {"name": item["metadata"]["name"], "phase": item.get("status", {}).get("phase", "Unknown")}
                )
        except json.JSONDecodeError, KeyError:
            pass

    data_path = _DEFAULT_DATA_PATH
    artifacts = _artifact_summary(data_path)
    up = bool(pod_phases) and all(p["phase"] == "Running" for p in pod_phases)
    manifest = read_manifest(data_path)
    state = {
        "up": up,
        "lan": manifest.get("lan", {}),
        "target_python": manifest.get("target_python"),
        "pods": pod_phases,
        "artifacts": artifacts,
    }
    if json_mode:
        click.echo(json.dumps(state))
        return
    click.secho(f"Provisioning server: {'UP' if up else 'DOWN'}", fg="green" if up else "yellow", bold=True)
    for p in pod_phases:
        click.echo(f"  {p['name']}: {p['phase']}")
    click.echo(
        f"\nArtifacts at {data_path}:\n"
        f"  images:  {artifacts['images']} tarballs\n"
        f"  wheels:  {artifacts['wheels']} packages\n"
        f"  repos:   {artifacts['repos']} bundles\n"
        f"  iso:     {'staged' if artifacts['iso_staged'] else 'MISSING'}"
    )


def _artifact_summary(data_path: Path) -> dict[str, object]:
    def count(sub: str, pattern: str) -> int:
        d = data_path / sub
        return len(list(d.glob(pattern))) if d.exists() else 0

    return {
        "images": count("images", "*.tar"),
        "wheels": count("wheels", "*.whl"),
        "repos": count("repos", "*.bundle"),
        "iso_staged": (data_path / "www" / "casper" / "vmlinuz").exists(),
    }


@serve.command("clients")
@click.option("--json", "json_mode", is_flag=True, help="Emit machine-readable JSON.")
def serve_clients(json_mode: bool) -> None:
    """List GB10s currently being provisioned (from the provision-api)."""
    import urllib.error
    import urllib.request

    # Resolve the LIVE serving IP: the manifest records the stable iface name;
    # read its current IPv4 so this works in proxy mode and survives a lease
    # change (the manifest's recorded ip is only a fallback / can be stale).
    # Hit nginx on :80 (which proxies /clients) so we don't depend on the
    # internal provision-api port either.
    lan = read_manifest(_DEFAULT_DATA_PATH).get("lan") or {}
    ip = None
    if lan.get("iface"):
        ip, _prefix = _iface_ipv4(lan["iface"])
    ip = ip or lan.get("ip") or _LAN_IP
    try:
        with urllib.request.urlopen(f"http://{ip}/clients", timeout=5) as r:  # noqa: S310
            data = json.loads(r.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        if json_mode:
            click.echo(json.dumps({"clients": [], "error": str(exc)}))
            return
        click.secho(f"Could not reach provision-api: {exc}", fg="yellow")
        return
    if json_mode:
        click.echo(json.dumps(data))
        return
    clients = data.get("clients", [])
    if not clients:
        click.echo("No clients currently provisioning.")
        return
    for c in clients:
        click.echo(f"  {c.get('mac')}  {c.get('ip', '?')}  stage={c.get('current_stage', '?')}")


@serve.command("logs")
@click.argument("component", type=click.Choice(["dnsmasq", "nginx", "provision-api"]), default="dnsmasq")
@click.option("--follow", "-f", is_flag=True, help="Stream logs.")
def serve_logs(component: str, follow: bool) -> None:
    """Tail logs for a provisioning component."""
    from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

    args = ["kubectl", "logs", "-n", _PROVISION_NAMESPACE, "-l", f"app.kubernetes.io/component={component}"]
    if follow:
        args.append("-f")
    # Stream (no capture); thread the kubeconfig env + sudo like the other calls.
    subprocess.run(_sudo_if_needed(args), check=False, env=_env_for_kubeconfig())


@serve.command("build-images")
@click.option("--push", is_flag=True, help="Also push to ghcr.io/sddcinfo/*.")
def serve_build_images(push: bool) -> None:
    """Build the gb10-dnsmasq + gb10-provision-api images and import into containerd."""
    for name, tag in _IMAGES.items():
        _build_image(name, tag, push=push)
    click.secho("Images built.", fg="green")


@serve.command("build-cli-wheelhouse")
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
)
@click.option(
    "--target-python", "target_py", default=None, help="Target python minor (e.g. 3.14). From manifest if omitted."
)
def serve_build_cli_wheelhouse(data_path: Path, target_py: str | None) -> None:
    """Stage the sddc-cli offline wheelhouse for first-boot bootstrap."""
    if target_py is None:
        target_py = read_manifest(data_path).get("target_python")
    if not target_py:
        raise SddcError("--target-python required (manifest has no target_python yet; run stage-iso first)")
    build_cli_wheelhouse(data_path, target_py)


@serve.command("build-repo-wheelhouse")
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
)
@click.option(
    "--target-python", "target_py", default=None, help="Target python minor (e.g. 3.14). From manifest if omitted."
)
def serve_build_repo_wheelhouse(data_path: Path, target_py: str | None) -> None:
    """(Re)stage the meeting-scribe + autosre offline wheelhouse.

    Lighter than a full `serve up` (no ISO/image/HF re-staging) - use it after a
    repo's deps change. Builds each repo's wheel + its full runtime closure
    (lockfile if present, else the pyproject closure) into ``{data_path}/wheels``.
    """
    if target_py is None:
        target_py = read_manifest(data_path).get("target_python")
    if not target_py:
        raise SddcError("--target-python required (manifest has no target_python yet; run stage-iso first)")
    _stage_repo_wheels(data_path, target_py)
    click.secho("Repo wheelhouse staged.", fg="green")


@serve.command("stage-images")
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
)
def serve_stage_images(data_path: Path) -> None:
    """(Re)export the appliance OCI images from containerd + record them in the manifest.

    Lighter than a full `serve up`. The recorded image list is what `sddc gb10
    onboard` feeds to `k3s import-images`, so staging and import stay in lockstep.
    """
    _stage_images(data_path)
    click.secho("Appliance images staged.", fg="green")


@serve.command("stage-helm")
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
)
def serve_stage_helm(data_path: Path) -> None:
    """Stage the helm binary for offline install on the target (served at /bin/helm)."""
    _stage_helm(data_path)


@serve.command("stage-bundles")
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
)
def serve_stage_bundles(data_path: Path) -> None:
    """(Re)generate the meeting-scribe + autosre git bundles the onboard clones from.

    Always overwrites, so the target picks up repo changes (e.g. a Helm chart
    fix) on its next onboard - which now refreshes existing clones too.
    """
    _stage_repo_bundles(data_path)
    click.secho("Repo bundles staged.", fg="green")


@serve.command("stage-iso")
@click.option(
    "--base-iso",
    "base_iso",
    type=click.Path(path_type=Path),
    default=_DEFAULT_BASE_ISO,
    show_default=True,
)
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
)
def serve_stage_iso(base_iso: Path, data_path: Path) -> None:
    """Extract the DGX OS ISO boot chain + build the customized dgx.iso (OEM seed)."""
    _ensure_data_dirs(data_path)
    _stage_iso_boot(data_path, base_iso)
    _stage_signed_efi(data_path)  # IP-agnostic: grub uses ${net_default_server}
    _build_customized_iso(base_iso, data_path, ssh_keys=_collect_mgmt_pubkeys(), hostname=_DEFAULT_HOSTNAME)


@serve.command("stage-caches")
@click.option(
    "--data-path",
    "data_path",
    type=click.Path(path_type=Path),
    default=_DEFAULT_DATA_PATH,
    show_default=True,
)
def serve_stage_caches(data_path: Path) -> None:
    """Stage the 100%-offline caches (HF models + mise/python) for the target.

    Standalone re-stage of the offline artifacts `serve up` produces, so they
    can be (re)built without the full provisioning deploy. Reads source trees
    from this dev box (HF cache + mise python) and writes per-artifact tars
    under the provisioning data path; records each in manifest.yaml.
    """
    _ensure_data_dirs(data_path)
    _stage_mise_python(data_path)
    _stage_hf_models(data_path)


@serve.command("pxe-boot")
@click.option("--host", required=True, help="Target GB10 IP/hostname to PXE-boot.")
@click.option("--user", default="root", show_default=True, help="SSH user on the target.")
@click.option("--password", default=None, help="SSH password (omit to use key auth).")
@click.option(
    "--entry-match",
    default="PXE IPv4",
    show_default=True,
    help="Substring identifying the target's EFI network-boot entry.",
)
@click.option(
    "--permanent",
    is_flag=True,
    help="Reorder BootOrder permanently. Default sets one-shot BootNext (reverts to "
    "the installed OS on the NEXT boot if PXE fails - safer).",
)
@click.option("--reboot/--no-reboot", default=True, show_default=True, help="Reboot the target after arming PXE.")
def serve_pxe_boot(host: str, user: str, password: str | None, entry_match: str, permanent: bool, reboot: bool) -> None:
    """Arm a target GB10 to PXE-boot from this server (efibootmgr) and reboot it.

    \b
    Default is SAFE: one-shot ``efibootmgr --bootnext`` - the box PXE-boots
    ONCE, and if it can't reach the boot server it falls back to the installed
    OS on the next boot. Use --permanent to reorder BootOrder.
    """
    ssh_base = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "LogLevel=ERROR",
        f"{user}@{host}",
    ]
    if password:
        if not shutil.which("sshpass"):
            raise SddcError("--password given but sshpass is not installed (apt install sshpass), or use key auth.")
        ssh_base = ["sshpass", "-p", password, *ssh_base]

    def _ssh(cmd: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*ssh_base, cmd], capture_output=True, text=True, timeout=timeout, check=False)

    click.secho(f"\n=== sddc gb10 serve pxe-boot → {user}@{host} ===", bold=True)

    listing = _ssh("efibootmgr")
    if listing.returncode != 0:
        raise SddcError(f"could not run efibootmgr on {host}: {listing.stderr.strip()[:200]}")

    # Find the network-boot entry: "BootNNNN* UEFI: PXE IPv4 ...".
    import re

    boot_num = None
    for line in listing.stdout.splitlines():
        m = re.match(r"Boot([0-9A-Fa-f]{4})\*?\s+(.*)", line)
        if m and entry_match.lower() in m.group(2).lower():
            boot_num = m.group(1)
            click.echo(f"  matched boot entry Boot{boot_num}: {m.group(2).strip()}")
            break
    if not boot_num:
        raise SddcError(
            f"no EFI boot entry matching {entry_match!r} on {host}.\n  Entries:\n"
            + "\n".join(f"    {ln}" for ln in listing.stdout.splitlines() if ln.startswith("Boot"))
        )

    if permanent:
        order = ""
        for line in listing.stdout.splitlines():
            if line.startswith("BootOrder:"):
                order = line.split(":", 1)[1].strip()
                break
        new_order = ",".join([boot_num] + [o for o in order.split(",") if o and o != boot_num])
        r = _ssh(f"efibootmgr -o {new_order}")
        if r.returncode != 0:
            raise SddcError(f"efibootmgr -o failed: {r.stderr.strip()[:200]}")
        click.secho(f"  BootOrder set to {new_order} (permanent).", fg="green")
    else:
        r = _ssh(f"efibootmgr -n {boot_num}")
        if r.returncode != 0:
            raise SddcError(f"efibootmgr -n failed: {r.stderr.strip()[:200]}")
        click.secho(f"  BootNext set to Boot{boot_num} (one-shot - reverts to installed OS if PXE fails).", fg="green")

    if reboot:
        click.echo("  Rebooting target into PXE ...")
        _ssh("nohup reboot >/dev/null 2>&1 &", timeout=15)
        click.secho(f"\n✓ {host} rebooting to PXE-boot. Watch: sddc gb10 serve logs dnsmasq -f", fg="green", bold=True)
    else:
        click.secho(f"\n✓ Armed. Reboot {host} to PXE-boot.", fg="green", bold=True)
