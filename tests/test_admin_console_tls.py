"""Tests for the admin-console TLS cert (multi-IP SAN coverage)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from sddc.admin_console import tls

_HAS_OPENSSL = shutil.which("openssl") is not None


@pytest.fixture(autouse=True)
def _console_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    # Point the shared-cert lookup at a non-existent root by default so the
    # fallback path is exercised deterministically (a real cert under
    # /data/repos/meetingscribe/certs on a live box must not leak into these
    # hermetic tests). Tests that want the shared path override this themselves.
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "no-shared-repo"))


def test_host_ips_includes_stable_excludes_transient(monkeypatch):
    # `ip -o -4 addr show` style output: stable LAN/AP/WAN + transient CNI/WARP.
    class _R:
        returncode = 0
        stdout = (
            "1: lo    inet 127.0.0.1/8 scope host lo\n"
            "2: enP7s7    inet 192.168.1.168/24 brd 192.168.1.255 scope global enP7s7\n"
            "3: wlP9s9    inet 10.42.0.1/24 brd 10.42.0.255 scope global wlP9s9\n"
            "4: cni0    inet 10.244.0.1/24 brd 10.244.0.255 scope global cni0\n"
            "5: wgcf-profile    inet 172.16.0.2/32 scope global wgcf-profile\n"
            "6: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\n"
        )
        stderr = ""

    monkeypatch.setattr(tls.subprocess, "run", lambda *a, **k: _R())
    ips = tls.host_ips()
    assert "192.168.1.168" in ips  # the wired LAN IP (stable)
    assert "10.42.0.1" in ips  # the AP IP
    assert "127.0.0.1" in ips  # loopback always added
    # transient interfaces must be EXCLUDED so the cert SANs don't churn
    assert "10.244.0.1" not in ips  # k3s CNI pod gateway
    assert "172.16.0.2" not in ips  # wgcf WARP tunnel
    assert "172.17.0.1" not in ips  # docker
    assert len(ips) == len(set(ips))  # de-duplicated


def _san_text(cert) -> str:
    out = subprocess.run(
        ["openssl", "x509", "-in", str(cert), "-noout", "-text"],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_cert_covers_host_ips_at_generation(monkeypatch):
    monkeypatch.setattr(tls, "host_ips", lambda: ["192.168.1.168", "10.42.0.1", "127.0.0.1"])
    cert, key = tls.ensure_certs()
    assert cert.exists() and key.exists()
    text = _san_text(cert)
    # The leaf names BOTH the LAN IP and the AP IP at generation time, so it
    # presents as one system on either address.
    assert "192.168.1.168" in text
    assert "10.42.0.1" in text


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_cert_reused_not_regenerated_on_ip_change(monkeypatch):
    # Generate once, then change the IP set: the cert must be REUSED, not
    # re-minted. Churning a self-signed cert on every interface blip is exactly
    # what spammed the operator with new-cert warnings.
    monkeypatch.setattr(tls, "host_ips", lambda: ["10.42.0.1", "127.0.0.1"])
    cert, _ = tls.ensure_certs()
    first = cert.read_bytes()
    monkeypatch.setattr(tls, "host_ips", lambda: ["192.168.1.50", "10.42.0.1", "127.0.0.1"])
    tls.ensure_certs()
    assert cert.read_bytes() == first  # unchanged: same cert reused


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_cert_regenerates_when_missing(monkeypatch):
    monkeypatch.setattr(tls, "host_ips", lambda: ["10.42.0.1", "127.0.0.1"])
    cert, key = tls.ensure_certs()
    cert.unlink()
    key.unlink()
    cert2, _ = tls.ensure_certs()
    assert cert2.exists()  # missing cert is regenerated


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_fallback_san_includes_loopback(monkeypatch):
    # No shared cert present, so a fallback is minted; it must cover 127.0.0.1 so
    # loopback probes / the watchdog never hit a name mismatch.
    monkeypatch.setattr(tls, "host_ips", lambda: ["10.42.0.1", "127.0.0.1"])
    cert, _ = tls.ensure_certs()
    assert "127.0.0.1" in _san_text(cert)


def _mint(cert: Path, key: Path, cn: str) -> None:
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "30",
            "-subj",
            f"/CN={cn}",
            "-addext",
            "subjectAltName=IP:10.42.0.1,IP:127.0.0.1",
        ],
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_ensure_certs_prefers_valid_shared_cert(monkeypatch, tmp_path):
    # When meeting-scribe's shared leaf is present + valid, :4443 LOADS it (same
    # fingerprint on :443 and :4443), instead of minting its own fallback.
    repo_root = tmp_path / "repos"
    shared_dir = repo_root / "meetingscribe" / "certs"
    shared_dir.mkdir(parents=True)
    scert, skey = shared_dir / "cert.pem", shared_dir / "key.pem"
    _mint(scert, skey, "meeting-scribe-9416.local")
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(repo_root))

    cert, key = tls.ensure_certs()
    assert cert == scert and key == skey  # loaded the shared leaf, did not mint
    fallback, _ = tls.cert_paths()
    assert not fallback.exists()  # no fallback minted while the shared cert is good


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_ensure_certs_falls_back_when_shared_absent(monkeypatch, tmp_path):
    # No shared cert on disk -> mint the fast fallback so :4443 is never blocked.
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "nope"))
    monkeypatch.setattr(tls, "host_ips", lambda: ["10.42.0.1", "127.0.0.1"])
    cert, key = tls.ensure_certs()
    fallback, _ = tls.cert_paths()
    assert cert == fallback and cert.exists()


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_ensure_certs_falls_back_when_shared_key_unreadable(monkeypatch, tmp_path):
    """Regression (2026-07-10): meeting-scribe minted key.pem 0600 as another
    user; the console preferred the shared leaf on exists() alone and uvicorn
    died at load_cert_chain with PermissionError, leaving :4443 down. An
    unreadable key must read as "no shared leaf": ensure_certs falls back to
    the self-minted leaf and shared_cert_available (the watchdog's adopt
    signal) reports False so the watchdog does not flap-restart to adopt it.
    """
    repo_root = tmp_path / "repos"
    shared_dir = repo_root / "meetingscribe" / "certs"
    shared_dir.mkdir(parents=True)
    scert, skey = shared_dir / "cert.pem", shared_dir / "key.pem"
    _mint(scert, skey, "meeting-scribe-9416.local")
    skey.chmod(0o000)
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(repo_root))
    monkeypatch.setattr(tls, "host_ips", lambda: ["10.42.0.1", "127.0.0.1"])
    try:
        assert tls.shared_cert_available() is False
        cert, key = tls.ensure_certs()
        fallback_cert, fallback_key = tls.cert_paths()
        assert cert == fallback_cert and key == fallback_key
        assert cert.exists()
    finally:
        skey.chmod(0o600)


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_shared_cert_available_and_fingerprint(monkeypatch, tmp_path):
    repo_root = tmp_path / "repos"
    shared_dir = repo_root / "meetingscribe" / "certs"
    shared_dir.mkdir(parents=True)
    scert, skey = shared_dir / "cert.pem", shared_dir / "key.pem"
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(repo_root))
    assert tls.shared_cert_available() is False  # nothing minted yet
    _mint(scert, skey, "meeting-scribe-9416.local")
    assert tls.shared_cert_available() is True
    fp = tls.cert_fingerprint(scert)
    assert fp and ":" in fp  # openssl SHA256 fingerprint form
    assert tls.cert_fingerprint(tmp_path / "missing.pem") is None


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_ensure_certs_drops_stale_fallback_on_adoption(monkeypatch, tmp_path):
    # Regression for the ~70s console flap: a self-minted fallback exists on disk,
    # then the shared leaf appears. ensure_certs must adopt the shared leaf AND
    # remove the stale fallback so the watchdog stops seeing a mismatch.
    monkeypatch.setattr(tls, "host_ips", lambda: ["10.42.0.1", "127.0.0.1"])
    fallback, fkey = tls.ensure_certs()  # no shared repo yet -> mints fallback
    assert fallback.exists() and fkey.exists()

    repo_root = tmp_path / "repos"
    shared_dir = repo_root / "meetingscribe" / "certs"
    shared_dir.mkdir(parents=True)
    scert, skey = shared_dir / "cert.pem", shared_dir / "key.pem"
    _mint(scert, skey, "meeting-scribe-9416.local")
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(repo_root))

    cert, key = tls.ensure_certs()
    assert cert == scert and key == skey  # adopted the shared leaf
    assert not fallback.exists() and not fkey.exists()  # stale fallback dropped


@pytest.mark.skipif(not _HAS_OPENSSL, reason="openssl required")
def test_served_fingerprint_format_matches_cert_fingerprint(monkeypatch, tmp_path):
    # served_cert_fingerprint (from the live socket's DER) must produce the SAME
    # string as cert_fingerprint (openssl on the file) so the watchdog can compare
    # them directly. Verify the DER-formatting seam against openssl on one cert.
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    _mint(cert, key, "probe.local")
    der = subprocess.run(
        ["openssl", "x509", "-in", str(cert), "-outform", "DER"],
        capture_output=True,
        check=True,
    ).stdout
    assert tls._fingerprint_from_der(der) == tls.cert_fingerprint(cert)


def test_served_cert_fingerprint_none_when_unreachable():
    # No listener on this port -> connection refused -> None (fail safe, so the
    # watchdog does nothing rather than flapping).
    assert tls.served_cert_fingerprint(host="127.0.0.1", port=1) is None
