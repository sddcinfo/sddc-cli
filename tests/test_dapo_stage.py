"""Hermetic tests for sddc.commands.dapo Phase 1 helpers.

No network, no real Dell bundle. The signature path is exercised with
an openssl-generated RSA-3072 keypair signed with SHA-384 (the scheme
the real Dell bundle uses), so we test the actual verify command, not a
mock.
"""

from __future__ import annotations

import hashlib
import subprocess
import zipfile
from pathlib import Path

import pytest

import sddc.cli  # noqa: F401  (resolves command registration, repo convention)
from sddc.commands.dapo import (
    _outer_entries,
    parse_checksum_file,
    sha256_file,
    verify_dell_signature,
)
from sddc.output import SddcError


def test_parse_checksum_strips_dotslash_and_cr() -> None:
    text = (
        "abc123  ./install-upgrade.sh\n"
        "def456  ./.resources/checksum.txt\r\n"
        "\n"
        "  0a0a  ./.resources/upload/eoBundle_v2.0.0.0.tar.gz  \n"
    )
    entries = parse_checksum_file(text)
    assert entries == [
        ("abc123", "install-upgrade.sh"),
        ("def456", ".resources/checksum.txt"),
        ("0a0a", ".resources/upload/eoBundle_v2.0.0.0.tar.gz"),
    ]


def test_parse_checksum_rejects_malformed() -> None:
    with pytest.raises(SddcError):
        parse_checksum_file("onlyonefield\n")


def test_sha256_file_matches_hashlib(tmp_path: Path) -> None:
    p = tmp_path / "blob.bin"
    payload = b"dell-automation-platform" * 4096
    p.write_bytes(payload)
    assert sha256_file(p, chunk=1024) == hashlib.sha256(payload).hexdigest()


def test_outer_entries_identifies_three_members(tmp_path: Path) -> None:
    z = tmp_path / "outer.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("DellAutomationPlatform_v2.0.0.0-a45f33e.zip", b"inner")
        zf.writestr("DellAutomationPlatform_v2.0.0.0-a45f33e.zip.signed.bin", b"sig")
        zf.writestr("dell_public.key", b"key")
    inner, sig, key = _outer_entries(z)
    assert inner == "DellAutomationPlatform_v2.0.0.0-a45f33e.zip"
    assert sig == "DellAutomationPlatform_v2.0.0.0-a45f33e.zip.signed.bin"
    assert key == "dell_public.key"


def test_outer_entries_rejects_non_dell_zip(tmp_path: Path) -> None:
    z = tmp_path / "random.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("hello.txt", b"hi")
    with pytest.raises(SddcError):
        _outer_entries(z)


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def test_verify_dell_signature_roundtrip(tmp_path: Path) -> None:
    """Real openssl RSA-3072 / SHA-384 sign+verify, matching Dell's scheme."""
    if subprocess.run(["which", "openssl"], capture_output=True).returncode != 0:
        pytest.skip("openssl not available")

    priv = tmp_path / "priv.pem"
    pub = tmp_path / "dell_public.key"
    inner = tmp_path / "inner.zip"
    sig = tmp_path / "inner.zip.signed.bin"

    inner.write_bytes(b"pretend this is the 20GB inner bundle")
    _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(priv))
    _openssl("pkey", "-in", str(priv), "-pubout", "-out", str(pub))
    _openssl("dgst", "-sha384", "-sign", str(priv), "-out", str(sig), str(inner))

    ok, detail = verify_dell_signature(inner, sig, pub)
    assert ok, detail
    assert "Verified OK" in detail


def test_verify_dell_signature_detects_tamper(tmp_path: Path) -> None:
    if subprocess.run(["which", "openssl"], capture_output=True).returncode != 0:
        pytest.skip("openssl not available")

    priv = tmp_path / "priv.pem"
    pub = tmp_path / "dell_public.key"
    inner = tmp_path / "inner.zip"
    sig = tmp_path / "inner.zip.signed.bin"

    inner.write_bytes(b"original content")
    _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(priv))
    _openssl("pkey", "-in", str(priv), "-pubout", "-out", str(pub))
    _openssl("dgst", "-sha384", "-sign", str(priv), "-out", str(sig), str(inner))

    inner.write_bytes(b"tampered content")  # break the signature
    ok, _ = verify_dell_signature(inner, sig, pub)
    assert ok is False


def test_verify_dell_signature_missing_inputs(tmp_path: Path) -> None:
    ok, detail = verify_dell_signature(tmp_path / "nope.zip", tmp_path / "nope.sig", tmp_path / "nope.key")
    assert ok is False
    assert "missing input" in detail
