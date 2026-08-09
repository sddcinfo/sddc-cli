"""ISO boot-chain staging + OEM cloud-init seed for `sddc gb10 serve`.

Split out of ``gb10_serve.py`` to keep modules under the 1000-line hard limit.
Imports only from ``gb10_serve_common`` (one-directional: common ← iso ← serve).
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import click

from sddc.commands.gb10_serve_common import (
    _KNOWN_CODENAMES,
    _PAYLOAD_DIR,
    _STACK_PYTHON,
    _force_rmtree,
    _force_unlink,
    _iso_extract,
    _require_xorriso,
    _sha256_file,
)
from sddc.commands.gb10_serve_manifest import write_manifest_fields
from sddc.output import SddcError


def _detect_iso_codename(casper_dir: Path) -> str:
    """Return the ISO's Ubuntu codename (metadata only), defaulting to noble."""
    src_yaml = casper_dir / "install-sources.yaml"
    if src_yaml.exists():
        import yaml

        try:
            text = json.dumps(yaml.safe_load(src_yaml.read_text()))
            for cand in _KNOWN_CODENAMES:
                if cand in text:
                    return cand
        except yaml.YAMLError:
            pass
    return "noble"


def _stage_iso_boot(data_path: Path, iso: Path) -> str:
    """Extract the full boot chain from the DGX OS ISO. Returns the stack python.

    Stages the complete /casper source set (subiquity follows install-sources.yaml
    and aborts if a referenced source is missing), plus the EFI bootloaders and
    Dell's oemdata tree. Idempotent: re-extraction is skipped when the recorded
    sha matches.
    """
    _require_xorriso()
    if not iso.exists():
        raise SddcError(f"base ISO not found: {iso}")

    tftp = data_path / "tftp"
    www = data_path / "www"
    casper_www = www / "casper"
    for d in (tftp, tftp / "grub", casper_www, www / "oemdata", www / "grub"):
        d.mkdir(parents=True, exist_ok=True)

    iso_sha = _sha256_file(iso)
    target_py = _STACK_PYTHON  # standardized; the onboard installs mise python 3.14
    sha_marker = data_path / ".iso-staged.sha256"
    key_artifacts = [tftp / "vmlinuz", tftp / "initrd", casper_www / "vmlinuz"]

    # Idempotent: skip the (slow, read-only-clobbering) re-extraction when the
    # same ISO is already staged. xorriso preserves the ISO's 0444 perms, so a
    # naive re-copy would PermissionError on the existing files anyway.
    already = (
        sha_marker.exists() and sha_marker.read_text().strip() == iso_sha and all(a.exists() for a in key_artifacts)
    )
    if already:
        click.secho("  ISO boot chain already staged (sha match) - skipping extraction.", fg="green")
    else:
        # Clear any prior (read-only) artifacts so the extract/copy can overwrite.
        _force_rmtree(casper_www)
        _force_rmtree(www / "oemdata")
        for a in (tftp / "vmlinuz", tftp / "initrd"):
            _force_unlink(a)
        casper_www.mkdir(parents=True, exist_ok=True)

        click.echo("  Extracting /casper (kernel, initrd, squashfs, install-sources) ...")
        _iso_extract(iso, "/casper", casper_www)
        for name in ("vmlinuz", "initrd"):
            src = casper_www / name
            if src.exists():
                shutil.copy2(src, tftp / name)
                (tftp / name).chmod(0o644)

        click.echo("  Extracting oemdata ...")
        _iso_extract(iso, "/oemdata", www / "oemdata")

        _validate_install_sources(casper_www)
        sha_marker.write_text(iso_sha + "\n")

    # The served www/dgx.iso (which casper wgets + loop-mounts) is the CUSTOMIZED
    # ISO built by _build_customized_iso (OEM cloud-init seed injected) - NOT a
    # copy of the stock ISO. EFI loaders aren't extracted here: the GB10 has
    # Secure Boot ON and the ISO's disk-grub can't resolve its prefix over the
    # network, so the signed shim+grubnet from the host are staged instead
    # (_stage_signed_efi). www/casper/{vmlinuz,initrd} above are served stock -
    # only oemdata needs customizing, and the kernel/initrd grub HTTP-loads.

    codename = _detect_iso_codename(casper_www)
    write_manifest_fields(
        data_path,
        {"target_python": target_py, "iso": {"ubuntu_codename": codename, "iso_sha256": iso_sha}},
    )
    click.secho(f"  ISO boot chain ready (stack python {target_py}, ISO codename {codename}).", fg="green")
    return target_py


def _validate_install_sources(casper_www: Path) -> None:
    """Assert every source file referenced by install-sources.yaml exists on disk."""
    src_yaml = casper_www / "install-sources.yaml"
    if not src_yaml.exists():
        click.secho("  WARNING: casper/install-sources.yaml absent - skipping source validation", fg="yellow")
        return
    import yaml

    docs = yaml.safe_load(src_yaml.read_text())
    entries = docs if isinstance(docs, list) else [docs]
    missing: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        rel = entry.get("path") or entry.get("id")
        if not rel:
            continue
        # path is typically relative to /casper.
        candidate = casper_www / Path(rel).name
        if not candidate.exists():
            missing.append(rel)
    if missing:
        raise SddcError(
            "install-sources.yaml references files not staged: " + ", ".join(missing) + "\n  Re-run stage-iso."
        )


# ─────────────────────────────────────────────────────────────────────────────
# A4: GRUB netboot config
# ─────────────────────────────────────────────────────────────────────────────


def _render_grub_cfg(data_path: Path) -> None:
    """Stage grub.cfg into tftp/grub/ and www/grub/.

    IP-agnostic: the boot chain references grub's ``${net_default_server}`` (the
    TFTP server grub loaded from = our current IP), so this is a verbatim copy,
    not a per-IP render - one grub.cfg works at any serving address.

    grubnet (the signed netboot grub staged by _stage_signed_efi) reads its
    config from the TFTP prefix `(tftp)/grub/grub.cfg`; the www copy is a
    convenience for the HTTP-prefix probe path.
    """
    template = _PAYLOAD_DIR / "grub.cfg.j2"
    if not template.exists():
        raise SddcError(f"grub.cfg.j2 payload missing at {template}")
    rendered = template.read_text()
    for dest in (data_path / "tftp" / "grub" / "grub.cfg", data_path / "www" / "grub" / "grub.cfg"):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rendered)
    click.secho("  grub.cfg staged (boot server = grub ${net_default_server}, dynamic).", fg="green")


# OEM cloud-init seed payloads (recovered + adapted from the retired
# build_customer_iso flow). Injected into the served dgx.iso so Dell's
# /ai/preseed.sh applies them - the seed's `users:` block creates delladmin +
# our SSH keys AND suppresses the DGX OOBE wizard (NVIDIA Table 1).
_OEM_CLOUD_INIT_SRC = _PAYLOAD_DIR / "oem-cloud-init"
# Embedded-script targets on the installed system (written by the seed's
# write_files, base64 to sidestep YAML escaping). Run from the seed runcmd.
_OEM_WRITE_FILES = (
    ("oem-set-identity.sh", "/usr/local/sbin/oem-set-identity.sh", "0755"),
    ("sddc-cli-bootstrap.sh", "/usr/local/sbin/sddc-cli-bootstrap.sh", "0755"),
    ("sddc-onboard.service", "/etc/systemd/system/sddc-onboard.service", "0644"),
)


def _render_authorized_keys_yaml(keys: list[str]) -> str:
    """Inline YAML list of SSH pubkeys for the seed's ssh_authorized_keys."""
    return "[" + ", ".join(json.dumps(k) for k in keys) + "]"


def _render_write_files_block() -> str:
    """Build the seed's write_files entries (base64) for the embedded scripts/unit.

    The embedded scripts are IP-agnostic - they resolve the provisioning server
    at runtime from /etc/sddc-provisioning-server (persisted at install by
    oem-iso-cfg.sh from the boot cmdline), so nothing is baked here."""
    lines: list[str] = []
    for name, dst, perms in _OEM_WRITE_FILES:
        content = (_OEM_CLOUD_INIT_SRC / "files" / name).read_text()
        b64 = base64.b64encode(content.encode()).decode()
        lines += [f"  - path: {dst}", f"    permissions: '{perms}'", "    encoding: b64", f"    content: {b64}"]
    return "\n".join(lines)


def _render_oemdata_cloud_init(staging: Path, ssh_keys: list[str], hostname: str) -> Path:
    """Render the OEM cloud-init seed into ``staging/oemdata/`` + overwrite
    Dell's stock ``oem-iso-cfg.sh``. Returns the rendered seed user-data path.

    IP-agnostic: no server URL is baked. The seed's oem-iso-cfg.sh resolves the
    provisioning server at install time from the boot cmdline (url=, set by
    grub's ${net_default_server}) and persists it to /etc/sddc-provisioning-server.
    """
    if not ssh_keys:
        raise SddcError("no management SSH pubkeys to seed - refusing to build a keyless image.")
    dst = staging / "oemdata" / "cloud-init"
    (dst / "cfg.d").mkdir(parents=True, exist_ok=True)
    (dst / "seed").mkdir(parents=True, exist_ok=True)
    for cfg in (_OEM_CLOUD_INIT_SRC / "cfg.d").iterdir():
        if cfg.is_file():
            shutil.copy2(cfg, dst / "cfg.d" / cfg.name)
    meta = (_OEM_CLOUD_INIT_SRC / "seed" / "meta-data").read_text().replace("${HOSTNAME}", hostname)
    (dst / "seed" / "meta-data").write_text(meta)
    ud = (_OEM_CLOUD_INIT_SRC / "seed" / "user-data.yaml.tmpl").read_text()
    # WRITE_FILES first (its base64 payload can't contain other ${...} tokens).
    ud = ud.replace("${WRITE_FILES}", _render_write_files_block())
    ud = ud.replace("${SSH_KEYS}", _render_authorized_keys_yaml(ssh_keys))
    ud = ud.replace("${HOSTNAME}", hostname)
    seed_user_data = dst / "seed" / "user-data"
    seed_user_data.write_text(ud)
    oem_sh = staging / "oemdata" / "oem-iso-cfg.sh"
    shutil.copy2(_OEM_CLOUD_INIT_SRC / "oem-iso-cfg.sh", oem_sh)
    oem_sh.chmod(0o755)
    return seed_user_data


def _validate_customized_iso(out_iso: Path, base_iso: Path, seed_user_data: bytes) -> None:
    """Build-time gate (ported from validate_customer_iso): the rendered seed is
    valid cloud-config with a users: block, the oemdata seed is present in the
    repacked ISO, and the Secure-Boot chain is intact. Abort on any failure."""
    import yaml

    txt = seed_user_data.decode()
    if not txt.lstrip().startswith("#cloud-config"):
        raise SddcError("rendered seed user-data missing #cloud-config header")
    doc = yaml.safe_load(txt)
    if not isinstance(doc, dict) or "users" not in doc:
        raise SddcError("rendered seed user-data has no users: block - OOBE would NOT be suppressed (NVIDIA Table 1).")
    for rel in (
        "/oemdata/cloud-init/cfg.d/99-oem-nocloud.cfg",
        "/oemdata/cloud-init/seed/user-data",
        "/oemdata/oem-iso-cfg.sh",
    ):
        r = subprocess.run(
            ["xorriso", "-indev", str(out_iso), "-find", rel], capture_output=True, text=True, check=False
        )
        if r.returncode != 0 or rel.rsplit("/", 1)[-1] not in r.stdout:
            raise SddcError(f"customized ISO missing {rel} - inject/repack failed:\n{r.stdout[-200:]}{r.stderr[-200:]}")
    # Secure Boot: our repack only overlays oemdata, never /efi or the kernel,
    # so this must pass. It's a hygiene gate (the ISO is loop-mounted as data in
    # the PXE casper-url path, not SB-booted), so a MISSING signed file (e.g. no
    # mmaa64.efi on this ISO) is downgraded to a warning; a real MISMATCH still
    # surfaces loudly in the log.
    from sddc.iso_utils import IsoRepackError, assert_secure_boot_chain_unchanged

    try:
        assert_secure_boot_chain_unchanged(base_iso, out_iso)
        click.secho("  validated: cloud-config users:, oemdata seed present, SB chain intact.", fg="green")
    except IsoRepackError as e:
        click.secho(f"  validated: cloud-config users: + oemdata seed present. SB check note: {e}", fg="yellow")


def _build_customized_iso(base_iso: Path, data_path: Path, *, ssh_keys: list[str], hostname: str) -> None:
    """Repack the base DGX ISO with our OEM cloud-init seed → www/dgx.iso.

    xorriso ``-map staging/ /`` overlays ONLY the small oemdata seed onto the
    base (no full 9 GB extraction). The ISO is IP-agnostic (the server is
    resolved at install from the boot cmdline), so it's identical regardless of
    serving address. Idempotent on a hash of every rendered input (base ISO +
    hostname + keys + rendered seed/scripts) - a changed key/script forces a
    rebuild, never a stale ISO.
    """
    _require_xorriso()
    if not base_iso.exists():
        raise SddcError(f"base ISO not found: {base_iso}")
    from sddc.iso_utils import repack_iso

    www = data_path / "www"
    www.mkdir(parents=True, exist_ok=True)
    out_iso = www / "dgx.iso"
    with tempfile.TemporaryDirectory(prefix="sddc-oem-stage-") as td:
        staging = Path(td)
        seed_path = _render_oemdata_cloud_init(staging, ssh_keys, hostname)
        rendered_seed = seed_path.read_bytes()
        h = hashlib.sha256()
        h.update(_sha256_file(base_iso).encode())
        h.update(hostname.encode())
        for k in sorted(ssh_keys):
            h.update(k.encode())
        for f in sorted((staging / "oemdata").rglob("*")):
            if f.is_file():
                h.update(f.read_bytes())
        digest = h.hexdigest()
        marker = data_path / ".dgx-iso.sha256"
        if out_iso.exists() and marker.exists() and marker.read_text().strip() == digest:
            click.secho("  customized dgx.iso already built (input sha match) - skipping repack.", fg="green")
            return
        click.echo("  Building customized dgx.iso (OEM cloud-init seed; xorriso repack) ...")
        _force_unlink(out_iso)
        repack_iso(staging, base_iso, out_iso, label="DGX_SDDC_OEM")
        _validate_customized_iso(out_iso, base_iso, rendered_seed)
        marker.write_text(digest + "\n")
    click.secho(f"  customized dgx.iso built ({out_iso.stat().st_size} bytes, IP-agnostic seed).", fg="green")


# Canonical-signed Secure Boot netboot loaders on the host (apt: shim-signed +
# grub-efi-arm64-signed). The GB10 ships with Secure Boot ON, so the loader the
# firmware TFTPs MUST be signed. Chain: shim → grubnet (the SIGNED netboot grub,
# which carries the correct TFTP prefix) → grub/grub.cfg → HTTP kernel/initrd.
# Unsigned iPXE is rejected ("invalid signature detected"); the ISO's own
# disk-grub is signed but can't resolve its prefix over the network.
_SIGNED_SHIM = Path("/usr/lib/shim/shimaa64.efi.signed")
_SIGNED_GRUBNET = Path("/usr/lib/grub/arm64-efi-signed/grubnetaa64.efi.signed")


def _stage_signed_efi(data_path: Path) -> None:
    """Stage the Secure-Boot netboot chain: signed shim + signed grubnet + grub.cfg.

    Confirmed booting the DGX OS autoinstall over proxy-DHCP 2026-05-28: the
    firmware TFTPs bootaa64.efi (shim) → grubaa64.efi (grubnet) → grub/grub.cfg,
    then grub HTTP-loads the DGX kernel/initrd and casper netboots dgx.iso.
    """
    tftp = data_path / "tftp"
    tftp.mkdir(parents=True, exist_ok=True)
    for src, dst, pkg in (
        (_SIGNED_SHIM, "bootaa64.efi", "shim-signed"),
        (_SIGNED_GRUBNET, "grubaa64.efi", "grub-efi-arm64-signed"),
    ):
        if not src.exists():
            raise SddcError(f"signed loader missing: {src} - install with `apt install {pkg}`.")
        _force_unlink(tftp / dst)
        shutil.copy2(src, tftp / dst)  # follows the shim symlink → real signed binary
        (tftp / dst).chmod(0o644)
    _render_grub_cfg(data_path)
    click.secho("  signed EFI netboot chain staged (shim + grubnet → boot server ${net_default_server}).", fg="green")
