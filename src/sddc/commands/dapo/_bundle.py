"""Bundle handling - sha256, Dell-signature verify, zip extraction.

Mechanically extracted from _core.py to keep that module under the
1000-line hard limit. Behaviour unchanged.
"""

from __future__ import annotations

import hashlib
import subprocess
import zipfile
from pathlib import Path

from sddc.output import SddcError

# Dell signs the inner zip with RSA-3072 PKCS#1 v1.5 over a SHA-384
# digest (determined empirically: openssl pkeyutl -verifyrecover on the
# .signed.bin recovers a DigestInfo whose OID is 2.16.840.1.101.3.4.2.2
# = SHA-384, and `openssl dgst -sha384 -verify` returns "Verified OK"
# while the plain-SHA256 / PSS variants all fail). install-upgrade.sh
# itself does NOT verify this signature - it is the outer Dell-delivery
# wrapper's integrity gate, which we must enforce before trusting the
# bundle. Do not "simplify" this to -sha256.
DELL_SIG_DIGEST = "sha384"


def sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    """Streaming sha256 of a file (handles the 20 GB eoBundle)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def parse_checksum_file(text: str) -> list[tuple[str, str]]:
    """Parse Dell's .resources/checksum.txt into [(sha256, relpath), ...].

    Each line is ``<sha256>  ./<relpath>``. Mirror install-upgrade.sh's
    validate_checksum(): strip a trailing CR, then strip the leading
    ``./`` so the path is relative to the extract root (SCRIPT_DIR).
    """
    entries: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise SddcError(f"Malformed checksum.txt line: {raw!r}")
        sha, name = parts
        name = name.replace("\r", "")
        if name.startswith("./"):
            name = name[2:]
        entries.append((sha.lower(), name))
    return entries


def verify_dell_signature(inner_zip: Path, sig: Path, pubkey: Path) -> tuple[bool, str]:
    """Verify the inner zip's Dell signature.

    Returns (ok, detail). ok is True only when openssl exits 0 AND prints
    the literal "Verified OK" - a defensive belt-and-suspenders so a
    future openssl that changes exit semantics can't silently pass.
    """
    for f in (inner_zip, sig, pubkey):
        if not f.exists():
            return False, f"missing input for signature verify: {f}"
    try:
        result = subprocess.run(
            [
                "openssl",
                "dgst",
                f"-{DELL_SIG_DIGEST}",
                "-verify",
                str(pubkey),
                "-signature",
                str(sig),
                str(inner_zip),
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
    except FileNotFoundError:
        return False, "openssl not found on PATH"
    except subprocess.TimeoutExpired:
        return False, "openssl dgst timed out"
    out = (result.stdout or "").strip()
    ok = result.returncode == 0 and out == "Verified OK"
    detail = out if out else (result.stderr or "").strip()
    return ok, f"{DELL_SIG_DIGEST} PKCS#1v1.5: {detail}"


def _outer_entries(zip_path: Path) -> tuple[str, str, str]:
    """Return (inner_zip_name, sig_name, pubkey_name) from the outer zip.

    The outer zip carries exactly three members: ``<name>.zip``,
    ``<name>.zip.signed.bin`` and ``dell_public.key``.
    """
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
    inner = next(
        (n for n in names if n.endswith(".zip") and not n.endswith(".signed.bin")),
        None,
    )
    sig = next((n for n in names if n.endswith(".signed.bin")), None)
    key = next((n for n in names if n.endswith(".key")), None)
    if not (inner and sig and key):
        raise SddcError(f"Outer bundle {zip_path} does not look like a Dell delivery (entries: {names})")
    return inner, sig, key


def _zip_member_size(zip_path: Path, member: str) -> int:
    with zipfile.ZipFile(zip_path) as zf:
        return zf.getinfo(member).file_size


def _unzip_to(zip_path: Path, dest: Path, members: list[str] | None = None) -> None:
    """Extract via the system `unzip` (fast + ZIP64-safe for 20 GB members)."""
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["unzip", "-o", str(zip_path)]
    if members:
        cmd += members
    cmd += ["-d", str(dest)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if result.returncode != 0:
        raise SddcError(f"unzip {zip_path} → {dest} failed: {result.stderr.strip()[:400]}")
