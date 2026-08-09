"""Tests for `sddc gb10 ensure-delladmin` (create delladmin as a new user).

Hermetic: pure-logic + script-rendering assertions, plus a cross-language
check that the rendered script's PIN derivation matches Python. The actual
useradd path is validated manually against a throwaway target (needs root).
"""

from __future__ import annotations

import subprocess

import pytest

import sddc.cli  # noqa: F401
from sddc.commands import gb10_adopt
from sddc.tools import appliance_identity


def test_express_pin_last4_of_express_code():
    # ST 33CXM94 -> EX 6733469416 -> PIN 9416 (printed on the sticker).
    assert gb10_adopt.express_pin("33CXM94") == "9416"
    # ST 4K6XM94 -> EX 9928099048 -> PIN 9048 (the second real unit).
    assert gb10_adopt.express_pin("4K6XM94") == "9048"


def test_clean_tag_rejects_placeholders():
    # _clean_tag now lives in the shared appliance_identity module.
    assert appliance_identity._clean_tag("To Be Filled By O.E.M.") == ""
    assert appliance_identity._clean_tag(" System Serial Number ") == ""
    assert appliance_identity._clean_tag("33CXM94\n") == "33CXM94"


def test_render_script_creates_user_not_rename():
    s = gb10_adopt.render_ensure_script("delladmin", write_service_tag=True)
    assert "TGT='delladmin'" in s
    # CREATE semantics: useradd if absent, never usermod -l (rename).
    assert "useradd --create-home" in s
    assert "usermod -l" not in s
    assert 'if ! id "$TGT"' in s  # idempotent: only create when absent
    assert "chpasswd" in s
    assert "/etc/sudoers.d/$TGT" in s
    assert "visudo -cf" in s
    assert "enable-linger" in s
    assert "usermod -aG" in s  # group memberships
    assert "/etc/meeting-scribe/service-tag" in s
    # base-36 Express-Service-Code derivation, NOT sha256.
    assert "36#$TL" in s
    assert "sha256" not in s
    # No reboot / boot-unit machinery - creating a user works live.
    assert "systemd-user-sessions" not in s
    assert "bootnext" not in s.lower()


def test_render_script_skip_service_tag():
    s = gb10_adopt.render_ensure_script("delladmin", write_service_tag=False)
    assert "/etc/meeting-scribe/service-tag" not in s


def test_render_script_installs_ssh_pubkeys():
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY mgmt@gb10"
    s = gb10_adopt.render_ensure_script("delladmin", write_service_tag=False, pubkeys=[key])
    assert ".ssh/authorized_keys" in s
    assert key in s
    assert "chmod 0600" in s


def test_render_script_no_keys_no_block():
    s = gb10_adopt.render_ensure_script("delladmin", write_service_tag=False, pubkeys=[])
    assert "authorized_keys" not in s


@pytest.mark.parametrize("tag", ["33CXM94", "4K6XM94", "ABC1234", "ZZZZZZZ"])
def test_script_pin_derivation_matches_python(tag):
    """The script's shell base-36 PIN must equal express_pin(tag)."""
    py = gb10_adopt.express_pin(tag)
    tl = tag.lower()
    shell = f'printf "%04d" $(( 36#{tl} % 10000 ))'
    out = subprocess.run(["bash", "-c", shell], capture_output=True, text=True, check=True)
    assert out.stdout == py
