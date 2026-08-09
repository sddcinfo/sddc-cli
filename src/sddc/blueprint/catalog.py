"""Catalog packing + signing.

Canonical signed artifact = a deterministic ZIP archive (CSAR-shaped):
- Layout: TOSCA-Metadata/TOSCA.meta + Definitions/ + Files/ + manifest.json
- Determinism: entries sorted lexicographically; timestamps zeroed
  (1980-01-01); permissions normalized (0o644 files, 0o755 dirs); no
  extra metadata fields. Same inputs → byte-identical CSAR.
- Signature: cosign sign-blob over the CSAR's SHA-256 digest, stored as
  `<basename>.sig` next to the archive.
- manifest.json (inside the zip) lists per-file SHA-256s with normalized
  POSIX paths and sorted order, so partial-extraction tooling can verify
  individual files without rebuilding the whole archive.

Verification: `verify_csar(path)` recomputes the digest and re-walks the
manifest. Mismatch → CatalogError. cosign signature check is delegated
to a subprocess call with the embedded public key.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from sddc.output import SddcError

CSAR_EPOCH = (1980, 1, 1, 0, 0, 0)  # ZIP minimum
TOSCA_META = "TOSCA-Metadata/TOSCA.meta"


class CatalogError(SddcError):
    """Catalog packing / signing / verification failure."""


def pack_csar(
    blueprint_dir: Path | str, out_path: Path | str, *, entry_definitions: str = "service-template.yaml"
) -> Path:
    """Pack `blueprint_dir` into a deterministic CSAR at `out_path`.

    The blueprint dir must contain `<entry_definitions>` (default
    service-template.yaml) and may contain Definitions/, Files/.
    Returns the absolute path to the written CSAR.
    """
    src = Path(blueprint_dir).resolve()
    out = Path(out_path).resolve()
    if not src.exists() or not src.is_dir():
        raise CatalogError(f"not a directory: {src}")
    entry_path = src / entry_definitions
    if not entry_path.exists():
        raise CatalogError(f"entry definitions not found: {entry_path}")

    # Walk, hash, sort.
    files: list[tuple[str, Path]] = []
    for p in sorted(src.rglob("*")):
        if p.is_dir() or p.name.endswith(".sig") or p.name.endswith(".csar"):
            continue
        rel = p.relative_to(src).as_posix()
        files.append((rel, p))

    manifest = {
        "schema_version": "1",
        "entry_definitions": entry_definitions,
        "files": [{"path": rel, "sha256": _sha256(fp), "size": fp.stat().st_size} for rel, fp in files],
    }
    tosca_meta = (
        "TOSCA-Meta-File-Version: 1.0\n"
        "CSAR-Version: 1.1\n"
        f"Created-By: sddc-blueprint v0.1\n"
        f"Entry-Definitions: {entry_definitions}\n"
    )

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        # 1. TOSCA metadata
        _zip_write_str(zf, TOSCA_META, tosca_meta)
        # 2. manifest.json
        _zip_write_str(zf, "manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        # 3. content files (sorted)
        for rel, fp in files:
            _zip_write_path(zf, rel, fp)
    return out


def csar_digest(path: Path | str) -> str:
    """SHA-256 of the CSAR file."""
    return _sha256(Path(path))


def sign_csar(csar_path: Path | str, *, key_ref: str, sig_path: Path | str | None = None) -> Path:
    """cosign sign-blob the CSAR. Returns sig path. Requires cosign in PATH.

    `key_ref` is anything cosign accepts (file path, kms uri, env-encoded
    PEM); the `--key` value is passed through verbatim.
    """
    csar = Path(csar_path).resolve()
    sig = Path(sig_path) if sig_path else csar.with_name(csar.name + ".sig")
    if shutil.which("cosign") is None:
        raise CatalogError("cosign not found in PATH; install cosign or skip signing with --allow-unsigned")
    cmd = ["cosign", "sign-blob", "--key", key_ref, "--output-signature", str(sig), str(csar)]
    # Inherit the full environment (PATH, HOME, ...) and only override the
    # cosign flag. A bare env={...} drops PATH, so cosign (found by which above)
    # fails to exec when it lives anywhere outside the default exec path.
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env={**os.environ, "COSIGN_EXPERIMENTAL": "0"})
    if r.returncode != 0:
        raise CatalogError(f"cosign sign-blob failed: {r.stderr.strip()}")
    return sig


def verify_csar(csar_path: Path | str, *, public_key: str | None = None, sig_path: Path | str | None = None) -> None:
    """Verify the CSAR is well-formed and (optionally) signature-valid.

    - Recomputes per-file SHA-256s and compares against manifest.json.
    - If `public_key` is given, runs `cosign verify-blob` against
      `<csar>.sig` (or `sig_path`).

    Raises CatalogError on any mismatch.
    """
    csar = Path(csar_path).resolve()
    if not csar.exists():
        raise CatalogError(f"CSAR not found: {csar}")
    with zipfile.ZipFile(csar, "r") as zf:
        names = set(zf.namelist())
        if TOSCA_META not in names:
            raise CatalogError(f"missing {TOSCA_META} entry")
        if "manifest.json" not in names:
            raise CatalogError("missing manifest.json entry")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        for entry in manifest["files"]:
            data = zf.read(entry["path"])
            actual = hashlib.sha256(data).hexdigest()
            if actual != entry["sha256"]:
                raise CatalogError(
                    f"file digest mismatch for {entry['path']}: manifest={entry['sha256']} actual={actual}"
                )

    if public_key:
        sig = Path(sig_path) if sig_path else csar.with_name(csar.name + ".sig")
        if not sig.exists():
            raise CatalogError(f"signature file not found: {sig}")
        if shutil.which("cosign") is None:
            raise CatalogError("cosign not found in PATH; cannot verify signature")
        cmd = ["cosign", "verify-blob", "--key", public_key, "--signature", str(sig), str(csar)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise CatalogError(f"cosign verify-blob failed: {r.stderr.strip()}")


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _zip_write_str(zf: zipfile.ZipFile, arcname: str, content: str) -> None:
    info = zipfile.ZipInfo(filename=arcname, date_time=CSAR_EPOCH)
    info.external_attr = 0o644 << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    zf.writestr(info, content.encode("utf-8"))


def _zip_write_path(zf: zipfile.ZipFile, arcname: str, src: Path) -> None:
    info = zipfile.ZipInfo(filename=arcname, date_time=CSAR_EPOCH)
    info.external_attr = 0o644 << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    with src.open("rb") as f:
        zf.writestr(info, f.read())
