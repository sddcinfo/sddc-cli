"""ISO utilities - GPT parsing for IncusOS, plus repack helpers for the
unattended customer-install ISO build pipeline.

The GPT block (``parse_iso_gpt`` and friends) reads 2048-byte-sector
ISOs the way IncusOS lays them out - standard tools see an empty
table because they assume 512-byte sectors. The repack block
(``mount_iso_readonly``, ``rsync_iso_to_staging``, ``repack_iso``,
``extract_kernel_initrd``, ``verify_pool_packages``,
``discover_grub_configs``, ``patch_kernel_cmdline_in_grub``) drives
``xorriso`` to produce a customized ISO from a Dell DGX OS base
without disturbing the El Torito / EFI boot record.
"""

from __future__ import annotations

import re
import shutil
import struct
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# GPT signature
GPT_SIGNATURE = b"EFI PART"

# Well-known partition type GUIDs
EFI_SYSTEM_GUID = uuid.UUID("C12A7328-F81F-11D2-BA4B-00A0C93EC93B")


def _read_guid(data: bytes, offset: int) -> uuid.UUID:
    """Read a mixed-endian GUID from bytes (GPT format)."""
    # GPT stores GUIDs in mixed endian:
    # first 3 components little-endian, last 2 big-endian
    parts = struct.unpack_from("<IHH", data, offset)
    rest = data[offset + 8 : offset + 16]
    guid_str = (
        f"{parts[0]:08x}-{parts[1]:04x}-{parts[2]:04x}-"
        f"{rest[0]:02x}{rest[1]:02x}-"
        f"{rest[2]:02x}{rest[3]:02x}{rest[4]:02x}"
        f"{rest[5]:02x}{rest[6]:02x}{rest[7]:02x}"
    )
    return uuid.UUID(guid_str)


def _decode_name(data: bytes, offset: int, length: int) -> str:
    """Decode UTF-16LE partition name from GPT entry."""
    raw = data[offset : offset + length]
    return raw.decode("utf-16-le").rstrip("\x00")


def parse_iso_gpt(iso_path: str) -> list[dict]:
    """Parse GPT partition table from an ISO with 2048-byte sectors.

    Args:
        iso_path: Path to the ISO file.

    Returns:
        List of partition dicts with keys:
            number: 1-based partition number
            type_guid: UUID of partition type
            unique_guid: UUID of partition
            start_lba: Start LBA (in ISO sector units)
            end_lba: End LBA (in ISO sector units)
            start_byte: Start byte offset in ISO
            size_bytes: Partition size in bytes
            name: UTF-16LE partition name
            is_esp: True if EFI System Partition

    Raises:
        ValueError: If GPT signature not found or header is invalid.
    """
    with open(iso_path, "rb") as f:
        # GPT header is at LBA 1. For ISO, sector size = 2048 bytes.
        # So header is at byte offset 2048.
        f.seek(2048)
        header = f.read(512)

        if len(header) < 92:
            raise ValueError(f"GPT header too short: {len(header)} bytes")

        signature = header[0:8]
        if signature != GPT_SIGNATURE:
            raise ValueError(f"Invalid GPT signature at byte 2048: {signature!r} (expected {GPT_SIGNATURE!r})")

        header_size = struct.unpack_from("<I", header, 12)[0]
        partition_entry_lba = struct.unpack_from("<Q", header, 72)[0]
        num_partition_entries = struct.unpack_from("<I", header, 80)[0]
        partition_entry_size = struct.unpack_from("<I", header, 84)[0]

        if header_size < 92:
            raise ValueError(f"GPT header size too small: {header_size}")

        # Partition entries start at partition_entry_lba * 2048 bytes
        entry_start_byte = partition_entry_lba * 2048
        f.seek(entry_start_byte)

        total_entry_bytes = num_partition_entries * partition_entry_size
        entry_data = f.read(total_entry_bytes)

        if len(entry_data) < total_entry_bytes:
            raise ValueError(
                f"Could not read all partition entries: got {len(entry_data)}, expected {total_entry_bytes}"
            )

    partitions: list[dict[str, Any]] = []
    null_guid = uuid.UUID(int=0)

    for i in range(num_partition_entries):
        offset = i * partition_entry_size
        entry = entry_data[offset : offset + partition_entry_size]

        type_guid = _read_guid(entry, 0)
        if type_guid == null_guid:
            continue  # Empty entry

        unique_guid = _read_guid(entry, 16)
        start_lba = struct.unpack_from("<Q", entry, 32)[0]
        end_lba = struct.unpack_from("<Q", entry, 40)[0]

        # Name field starts at offset 56, up to 72 bytes (36 UTF-16LE chars)
        name_length = min(72, partition_entry_size - 56)
        name = _decode_name(entry, 56, name_length)

        start_byte = start_lba * 2048
        size_bytes = (end_lba - start_lba + 1) * 2048

        partitions.append(
            {
                "number": len(partitions) + 1,
                "type_guid": type_guid,
                "unique_guid": unique_guid,
                "start_lba": start_lba,
                "end_lba": end_lba,
                "start_byte": start_byte,
                "size_bytes": size_bytes,
                "name": name,
                "is_esp": type_guid == EFI_SYSTEM_GUID,
            }
        )

    return partitions


# ── Repack helpers (customer-install ISO build) ────────────────


class IsoRepackError(RuntimeError):
    """Raised when ISO repack pipeline hits a structural problem we can't recover from."""


@contextmanager
def mount_iso_readonly(iso_path: Path) -> Iterator[Path]:
    """Mount ``iso_path`` read-only via ``xorriso -mount-cmd`` not available cross-platform -
    we use a simpler approach: ``xorriso -indev <iso> -extract / <staging>`` only walks
    contents and doesn't need a kernel mount, so this helper actually exposes a temp
    directory containing the ISO contents extracted via xorriso. Caller treats it as
    read-only by convention.
    """
    if shutil.which("xorriso") is None:
        raise IsoRepackError("xorriso not installed (apt install xorriso)")
    if not iso_path.exists():
        raise IsoRepackError(f"base ISO not found: {iso_path}")
    with tempfile.TemporaryDirectory(prefix="sddc-iso-mount-") as td:
        out = Path(td)
        # `xorriso -indev <iso> -extract / <out>` reads the ISO and dumps it to out.
        # This is logically a "mount" for our pipeline: we never write back through
        # this path. Repack is done by xorriso -indev/-outdev directly against the
        # base ISO with -map operations later.
        proc = subprocess.run(
            ["xorriso", "-indev", str(iso_path), "-osirrox", "on", "-extract", "/", str(out)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise IsoRepackError(f"xorriso -extract failed (rc={proc.returncode}): {proc.stderr.strip()}")
        yield out


def rsync_iso_to_staging(mounted_root: Path, staging: Path) -> None:
    """Copy the mounted ISO tree into a writable staging directory.

    Uses rsync if available (fast for large trees); otherwise falls back to a
    Python-side recursive copy. Either way the result is the same: a writable
    mirror of the ISO that we can edit before repack.

    xorriso preserves the original ISO file permissions on extract - which
    are read-only for ISO 9660. We chmod the tree after copy so subsequent
    edits (GRUB cfg patches, payload writes) don't hit EACCES.
    """
    staging.mkdir(parents=True, exist_ok=True)
    if shutil.which("rsync"):
        proc = subprocess.run(
            # --chmod=Du+w,Fu+w forces user-writable mode on every dir/file
            # in the destination - overrides the read-only ISO perms.
            ["rsync", "-a", "--chmod=Du+w,Fu+w", "--delete", f"{mounted_root}/", f"{staging}/"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise IsoRepackError(f"rsync to staging failed (rc={proc.returncode}): {proc.stderr.strip()}")
        return
    # Python fallback (slow but portable for tests)
    for src in mounted_root.rglob("*"):
        rel = src.relative_to(mounted_root)
        dst = staging / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            dst.chmod(dst.stat().st_mode | 0o200)


def repack_iso(staging: Path, base_iso: Path, out_iso: Path, label: str | None = None) -> None:
    """Repack ``staging/`` into ``out_iso``, preserving the El Torito / EFI boot
    metadata from ``base_iso``.

    The strategy is ``xorriso -indev <base> -outdev <out>`` then ``-map / /``
    to overwrite the contents with our staging tree. This preserves the
    boot image record from the base - we don't have to rebuild MBR/EFI.
    """
    if shutil.which("xorriso") is None:
        raise IsoRepackError("xorriso not installed (apt install xorriso)")
    out_iso.parent.mkdir(parents=True, exist_ok=True)
    if out_iso.exists():
        out_iso.unlink()
    args = [
        "xorriso",
        "-indev",
        str(base_iso),
        "-outdev",
        str(out_iso),
        "-boot_image",
        "any",
        "replay",  # preserve boot record from base
        "-map",
        str(staging) + "/",
        "/",
        "-commit",
    ]
    if label:
        args[args.index("-commit") : args.index("-commit")] = ["-volid", label]
    proc = subprocess.run(args, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise IsoRepackError(f"xorriso repack failed (rc={proc.returncode}): {proc.stderr.strip()}")


# Search order for kernel + initrd inside an extracted ISO. First match wins.
# DGX OS / Ubuntu live-server uses casper/, Debian-style installers use install/.
KERNEL_SEARCH_PATHS: tuple[tuple[str, str], ...] = (
    ("casper/vmlinuz", "casper/initrd"),
    ("casper/vmlinuz.efi", "casper/initrd"),
    ("install/vmlinuz", "install/initrd.gz"),
    ("install/vmlinuz", "install/initrd.lz"),
    ("install/vmlinuz", "install/initrd"),
    ("boot/vmlinuz", "boot/initrd"),
    ("boot/vmlinuz.efi", "boot/initrd.img"),
)


@dataclass(frozen=True)
class KernelAssets:
    vmlinuz: Path
    initrd: Path
    relative_vmlinuz: str
    relative_initrd: str


def extract_kernel_initrd(staging: Path, out_dir: Path) -> KernelAssets:
    """Locate kernel + initrd in ``staging`` and copy them into ``out_dir``.

    Walks ``KERNEL_SEARCH_PATHS`` in order. **Fails loudly** if no match -
    the PXE bundle contract requires both files. The error lists every
    path searched plus the actual top-level directories present in
    ``staging`` to make discovery quick.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    for rel_vmlinuz, rel_initrd in KERNEL_SEARCH_PATHS:
        v = staging / rel_vmlinuz
        i = staging / rel_initrd
        if v.is_file() and i.is_file():
            dst_v = out_dir / "vmlinuz"
            dst_i = out_dir / "initrd"
            shutil.copy2(v, dst_v)
            shutil.copy2(i, dst_i)
            return KernelAssets(
                vmlinuz=dst_v,
                initrd=dst_i,
                relative_vmlinuz=rel_vmlinuz,
                relative_initrd=rel_initrd,
            )
    searched = "\n  ".join(f"{v}, {i}" for v, i in KERNEL_SEARCH_PATHS)
    top_dirs = ", ".join(sorted(p.name for p in staging.iterdir() if p.is_dir())) or "(none)"
    raise IsoRepackError(
        "could not locate kernel + initrd in ISO. searched (relative to staging root):\n  "
        f"{searched}\nactual top-level directories: {top_dirs}"
    )


def verify_pool_packages(staging: Path, packages: list[str]) -> None:
    """Confirm each package in ``packages`` has at least one .deb under ``staging/pool/``.

    The autoinstall payload installs ``git curl ca-certificates`` from the ISO's pool
    rather than fetching them over the network during install. If any are missing
    from the base ISO, the install would silently require internet earlier than
    we promise - fail the build now instead.
    """
    pool = staging / "pool"
    if not pool.is_dir():
        raise IsoRepackError(
            f"no pool/ directory in staging - base ISO does not look like a Debian-derived live installer (path: {pool})"
        )
    missing = []
    for pkg in packages:
        # Debian pool layout: pool/{component}/{first-letter or libX}/{pkg}/{pkg}_*.deb
        # We don't constrain component, just look for a deb whose name starts with pkg + _
        found = False
        for cand in pool.rglob(f"{pkg}_*.deb"):
            if cand.is_file():
                found = True
                break
        if not found:
            missing.append(pkg)
    if missing:
        raise IsoRepackError(
            f"required packages missing from base ISO /pool: {', '.join(missing)}. "
            "Install would require internet during apt phase, contradicting the offline-pool design."
        )


# Patterns that identify a "kernel cmdline line" inside a GRUB config - both
# `linux ...` (modern GRUB) and `kernel ...` (older). We only patch entries
# that already reference the installer kernel (vmlinuz / casper / install).
_GRUB_KERNEL_LINE_RE = re.compile(
    r"^(?P<lead>\s*(?:linux|linuxefi|kernel)\s+)(?P<args>.+?)(?P<trail>\s*)$",
    re.MULTILINE,
)


# Files that MUST be byte-identical between the base ISO and the repacked
# output for Secure Boot to keep validating. The shim is Microsoft-signed,
# grub + the kernel are Canonical-signed, and MOK Manager is signed via
# the same chain. grub.cfg and our nocloud/ payload are NOT signed (Ubuntu
# doesn't sign config files), so we're free to edit those.
SECURE_BOOT_PROTECTED_PATHS: tuple[str, ...] = (
    "/efi/boot/bootaa64.efi",
    "/efi/boot/grubaa64.efi",
    "/efi/boot/mmaa64.efi",
    "/casper/vmlinuz",
)


def assert_secure_boot_chain_unchanged(base_iso: Path, out_iso: Path) -> list[tuple[str, str]]:
    """Hash each Secure-Boot-protected path in both ISOs and assert byte identity.

    Returns the list of (relpath, sha256) for the output ISO so the caller
    can record them in the build manifest. Raises ``IsoRepackError`` on any
    mismatch - the build must fail rather than silently break Secure Boot.

    File extraction is done via ``xorriso -osirrox on -extract``. We use a
    fresh temp dir for each ISO so the output paths don't collide.
    """
    if shutil.which("xorriso") is None:
        raise IsoRepackError("xorriso not available - cannot verify Secure Boot chain")
    digests: dict[Path, dict[str, str]] = {base_iso: {}, out_iso: {}}
    for iso_path in (base_iso, out_iso):
        with tempfile.TemporaryDirectory(prefix="sddc-sb-check-") as td:
            extract_args = ["xorriso", "-osirrox", "on", "-indev", str(iso_path)]
            for rel in SECURE_BOOT_PROTECTED_PATHS:
                extract_args += ["-extract", rel, str(Path(td) / rel.lstrip("/"))]
            proc = subprocess.run(extract_args, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise IsoRepackError(
                    f"xorriso extract for SB check failed on {iso_path} (rc={proc.returncode}): {proc.stderr.strip()}"
                )
            for rel in SECURE_BOOT_PROTECTED_PATHS:
                p = Path(td) / rel.lstrip("/")
                if not p.exists():
                    raise IsoRepackError(f"Secure-Boot-protected file missing from {iso_path}: {rel}")
                import hashlib as _hashlib  # local import keeps top-level imports tidy

                h = _hashlib.sha256()
                with open(p, "rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                digests[iso_path][rel] = h.hexdigest()
    mismatches: list[tuple[str, str, str]] = []
    out_digests: list[tuple[str, str]] = []
    for rel in SECURE_BOOT_PROTECTED_PATHS:
        b = digests[base_iso][rel]
        o = digests[out_iso][rel]
        out_digests.append((rel, o))
        if b != o:
            mismatches.append((rel, b, o))
    if mismatches:
        lines = "\n  ".join(f"{r}: base={b[:16]}… out={o[:16]}…" for r, b, o in mismatches)
        raise IsoRepackError(
            "Secure Boot chain BROKEN - these signed files changed during repack:\n  "
            + lines
            + "\nBuild aborted to avoid producing an ISO that requires Secure Boot off."
        )
    return out_digests


def discover_grub_configs(staging: Path) -> list[Path]:
    """Return every GRUB-style config in ``staging`` that could route to the installer.

    Walks paths in case-insensitive order, deduplicates, and includes:
      * ``boot/grub/grub.cfg``, ``boot/grub/loopback.cfg``
      * ``EFI/BOOT/grub.cfg`` (any case)
      * ``isolinux/*.cfg``
      * any other ``*.cfg`` containing a ``linux``/``kernel`` directive that
        references ``vmlinuz`` (catches DGX-specific layouts we haven't seen).
    """
    seen: set[Path] = set()
    out: list[Path] = []

    def _add(p: Path) -> None:
        if p in seen or not p.is_file():
            return
        seen.add(p)
        out.append(p)

    candidates: list[Path] = []
    for rel in (
        "boot/grub/grub.cfg",
        "boot/grub/loopback.cfg",
    ):
        candidates.append(staging / rel)
    # case-insensitive EFI/BOOT/grub.cfg
    for top in staging.iterdir() if staging.is_dir() else []:
        if top.is_dir() and top.name.lower() == "efi":
            for sub in top.rglob("*"):
                if sub.is_file() and sub.name.lower() == "grub.cfg":
                    candidates.append(sub)
    # isolinux configs
    iso_dir = staging / "isolinux"
    if iso_dir.is_dir():
        candidates.extend(iso_dir.glob("*.cfg"))

    for c in candidates:
        _add(c)

    # Catchall: any .cfg under boot/ or isolinux/ with a kernel line that
    # references vmlinuz/casper/install - broader sweep for DGX-specific layouts.
    for sweep_root in (staging / "boot", staging / "isolinux", staging):
        if not sweep_root.is_dir():
            continue
        for cfg in sweep_root.rglob("*.cfg"):
            if cfg in seen:
                continue
            try:
                text = cfg.read_text(errors="replace")
            except OSError:
                continue
            if _GRUB_KERNEL_LINE_RE.search(text) and ("vmlinuz" in text or "casper" in text or "install" in text):
                _add(cfg)
    return out


def patch_kernel_cmdline_in_grub(cfg_path: Path, autoinstall_arg: str) -> bool:
    """Append ``autoinstall_arg`` to every kernel cmdline in ``cfg_path``.

    Returns True if any line was modified.

    ``autoinstall_arg`` should be passed pre-escaped for GRUB syntax - callers
    must supply ``ds=nocloud\\;s=/cdrom/nocloud/`` (semicolon escaped) because
    GRUB treats unescaped ``;`` as a command separator.
    """
    text = cfg_path.read_text(errors="replace")
    modified = False

    def _patch(match: re.Match[str]) -> str:
        nonlocal modified
        args = match.group("args")
        # Don't double-append if we've already patched this entry.
        if autoinstall_arg in args:
            return match.group(0)
        modified = True
        return f"{match.group('lead')}{args} {autoinstall_arg}{match.group('trail')}"

    new_text = _GRUB_KERNEL_LINE_RE.sub(_patch, text)
    if modified:
        cfg_path.write_text(new_text)
    return modified


# Tokens stripped from GRUB kernel cmdlines in RESCUE mode only. Dell's stock
# DGX OS ISO bakes `autoinstall` + `cloud-init=disabled` + `rebuild-raid` etc.
# into every install entry; in rescue mode we want a live shell, not an
# install, so these tokens are stripped to make Dell's existing menu entries
# behave as "Try without installing" boots.
_GRUB_RESCUE_STRIP_TOKENS = (
    # cloud-init=disabled blocks our NoCloud datasource from being read on
    # the LIVE casper system; without that, our rescue user-data's
    # users/ssh_authorized_keys/runcmd never apply, sshd never starts.
    "cloud-init=disabled",
    # `autoinstall` keyword: with our rescue user-data (no autoinstall block),
    # Subiquity sees the keyword + a NoCloud datasource and stalls at
    # "Continue with autoinstall? (yes|no)". Stripping the keyword forces
    # interactive TUI, while cloud-init still applies our user-data on the
    # live system.
    "autoinstall",
    # DGX overlay flags that pull in Dell's installer hooks even when we
    # don't want them - we're booting the live system, not installing.
    "rebuild-raid",
    "ai-encrypt-root",
    "run-subiquity",
)


def strip_autoinstall_from_grub(cfg_path: Path) -> bool:
    """Strip rescue-mode tokens from every kernel cmdline in ``cfg_path``.

    Returns True if any line was modified. Only used in rescue mode.
    Install mode does NOT strip these tokens - Dell's autoinstall flow
    needs `autoinstall` + `cloud-init=disabled` etc. to function as designed.
    """
    text = cfg_path.read_text(errors="replace")
    modified = False

    def _strip(match: re.Match[str]) -> str:
        nonlocal modified
        args = match.group("args")
        tokens = args.split()
        kept = [t for t in tokens if t not in _GRUB_RESCUE_STRIP_TOKENS]
        if kept != tokens:
            modified = True
            return f"{match.group('lead')}{' '.join(kept)}{match.group('trail')}"
        return match.group(0)

    new_text = _GRUB_KERNEL_LINE_RE.sub(_strip, text)
    if modified:
        cfg_path.write_text(new_text)
    return modified


# Pattern for matching a single grub `menuentry "<title>" {` line. We match
# the title in either single or double quotes (grub accepts both) and capture
# the title contents for callers that want to test against a regex. This
# does NOT match nested submenus - those use `submenu` not `menuentry`.
_GRUB_MENUENTRY_RE = re.compile(
    r"""^(?P<lead>\s*menuentry\s+)
        (?:"(?P<title_d>[^"]*)"|'(?P<title_s>[^']*)')
        (?P<rest>.*)$""",
    re.MULTILINE | re.VERBOSE,
)

# Pattern for matching a `submenu "title" {` line. Submenus contain nested
# menuentries - we need to track these so `set default` can navigate into
# them via the `parent>child` syntax that GRUB requires.
_GRUB_SUBMENU_RE = re.compile(
    r"""^(?P<lead>\s*submenu\s+)
        (?:"(?P<title_d>[^"]*)"|'(?P<title_s>[^']*)')
        (?P<rest>.*)$""",
    re.MULTILINE | re.VERBOSE,
)

# Pattern for `set default=<value>` lines. value may be quoted or bare.
_GRUB_SET_DEFAULT_RE = re.compile(
    r"^(?P<lead>\s*set\s+default\s*=\s*)(?P<value>(?:\"[^\"]*\"|'[^']*'|\S+))(?P<trail>.*)$",
    re.MULTILINE,
)


def _find_submenu_for_offset(text: str, target_offset: int) -> str | None:
    """If ``target_offset`` (a position in ``text``) lies inside a
    ``submenu "..." { ... }`` block, return the submenu's title. Otherwise
    return None. Walks the text linearly tracking brace depth, so it
    correctly handles nesting and stray braces in strings are ignored
    (we use a state machine that skips over single/double-quoted strings).

    GRUB's ``set default`` requires the ``parent>child`` form to navigate
    into a submenu, so this is what tells us whether to emit
    ``"sddc-default"`` or ``"DGX Spark Installation Options>sddc-default"``.
    """
    submenu_stack: list[tuple[str, int]] = []  # (title, brace_depth_at_open)
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        if i >= target_offset:
            return submenu_stack[-1][0] if submenu_stack else None
        c = text[i]
        # Skip over quoted strings so braces inside strings don't confuse us.
        if c in ('"', "'"):
            quote = c
            i += 1
            while i < n and text[i] != quote:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
            i += 1
            continue
        if c == "{":
            depth += 1
            i += 1
            continue
        if c == "}":
            depth -= 1
            # Pop any submenu that closed at this depth.
            while submenu_stack and submenu_stack[-1][1] >= depth:
                submenu_stack.pop()
            i += 1
            continue
        # Look for a `submenu "title" {` opener at the start of this token.
        m = _GRUB_SUBMENU_RE.match(text, i)
        if m and m.start() == i:
            title = m.group("title_d") if m.group("title_d") is not None else m.group("title_s")
            # The opening `{` may be on the same line or the next; either way
            # the brace count goes up when we reach it. We record the title
            # against the depth that will hold this submenu's body.
            submenu_stack.append((title, depth + 1))
            i = m.end()
            continue
        i += 1
    return submenu_stack[-1][0] if submenu_stack else None


def set_grub_default_by_title(cfg_path: Path, title_regex: str) -> bool:
    """Rewrite ``set default=`` to point at the menuentry whose title matches
    ``title_regex`` (case-insensitive, regex search anywhere in the title).

    Strategy: inject ``--id sddc-default`` into the matched menuentry so we
    can reference it by stable id (independent of menu position). Then
    rewrite ``set default=...`` - using GRUB's ``parent>child`` syntax when
    the entry is inside a submenu so the menu actually navigates into it
    on boot. Without that, GRUB silently falls back to the first top-level
    entry (which is what was happening with Dell's grub.cfg - the DGX Spark
    entry lives under ``submenu "DGX Spark Installation Options"`` and a
    bare id reference doesn't traverse).

    This is more robust than blind index arithmetic (`set default="1>0"`)
    because grub's submenu indexing is fragile - a small Dell menu edit or
    locale change can shift indices. Matching by title regex + id-injection
    is stable across Dell ISO versions.

    Returns True if a matching menuentry was found and the cfg was rewritten,
    False otherwise. Raises IsoRepackError if `cfg_path` doesn't exist.
    """
    if not cfg_path.is_file():
        raise IsoRepackError(f"grub.cfg not found at {cfg_path}")
    text = cfg_path.read_text(errors="replace")
    pat = re.compile(title_regex, re.IGNORECASE)

    matched_offset: int | None = None
    matched_title: str | None = None

    def _inject_id(match: re.Match[str]) -> str:
        nonlocal matched_title, matched_offset
        title_d = match.group("title_d")
        title_s = match.group("title_s")
        title = title_d if title_d is not None else title_s
        quote = '"' if title_d is not None else "'"
        # Idempotent re-runs: menuentries that already have --id set are skipped.
        if "--id" in match.group("rest"):
            return match.group(0)
        if matched_title is None and pat.search(title):
            matched_title = title
            matched_offset = match.start()
            return f"{match.group('lead')}--id sddc-default {quote}{title}{quote}{match.group('rest')}"
        return match.group(0)

    new_text = _GRUB_MENUENTRY_RE.sub(_inject_id, text)

    if matched_title is None or matched_offset is None:
        return False

    # If the matched menuentry is inside a `submenu`, we must use GRUB's
    # `parent>child` navigation syntax - a bare id won't traverse.
    submenu_title = _find_submenu_for_offset(text, matched_offset)
    if submenu_title:
        default_value = f"{submenu_title}>sddc-default"
    else:
        default_value = "sddc-default"

    # Rewrite `set default=...` to point at our injected id (with submenu
    # navigation if needed).
    def _rewrite_default(match: re.Match[str]) -> str:
        return f'{match.group("lead")}"{default_value}"{match.group("trail")}'

    new_text2, n_subs = _GRUB_SET_DEFAULT_RE.subn(_rewrite_default, new_text, count=1)
    if n_subs == 0:
        # No `set default=` line - append one at the top scope.
        new_text2 = f'set default="{default_value}"\n' + new_text

    cfg_path.write_text(new_text2)
    return True
