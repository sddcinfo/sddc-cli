"""Tests for sddc.tools.appliance_identity (service tag + Express PIN).

The hardened contract for the GB10 admin console: a real tag derives a stable
PIN, placeholders/empties are rejected, and an unreadable tag is a HARD ERROR
(never a guessable 0000).
"""

from __future__ import annotations

import pytest

from sddc.tools import appliance_identity as ident


def test_express_pin_known_tags():
    assert ident.express_pin("33CXM94") == "9416"
    assert ident.express_pin("4K6XM94") == "9048"
    # Always zero-padded to 4 digits.
    assert len(ident.express_pin("33CXM94")) == 4


def test_express_pin_rejects_empty_no_0000():
    with pytest.raises(RuntimeError):
        ident.express_pin("")


def test_clean_tag_rejects_placeholders():
    assert ident._clean_tag("To Be Filled By O.E.M.") == ""
    assert ident._clean_tag(" System Serial Number ") == ""
    assert ident._clean_tag("none") == ""
    assert ident._clean_tag("33CXM94\n") == "33CXM94"


def test_clean_tag_rejects_ci_runner_dmi_serial():
    # A generic VM / GitHub runner DMI serial is a dashed UUID; treat it as
    # unreadable, never as a real tag (int(tag, 36) would otherwise crash).
    assert ident._clean_tag("0000-0005-5181-6438-5435-6341-24") == ""
    assert ident._clean_tag("ec2f1c3a-1234-5678") == ""


def test_off_box_path_is_graceful_not_a_crash(monkeypatch):
    # Off a Dell box (CI), detect_service_tag returns "" and callers must take the
    # graceful no-tag path: express_pin raises RuntimeError (caught upstream), NOT
    # a ValueError from int(garbage, 36). This is the exact admin-console CI crash.
    monkeypatch.setattr(ident, "detect_service_tag", lambda: ident._clean_tag("0000-0005-5181-6438-5435-6341-24"))
    with pytest.raises(RuntimeError):
        ident.express_pin()


def test_service_tag_or_raise_when_unreadable(monkeypatch):
    monkeypatch.setattr(ident, "detect_service_tag", lambda: "")
    with pytest.raises(RuntimeError):
        ident.service_tag_or_raise()


def test_recovery_password_format():
    assert ident.recovery_admin_password("33CXM94") == "DellMeetingAdmin9416"


def test_express_pin_reads_live_tag(monkeypatch):
    monkeypatch.setattr(ident, "detect_service_tag", lambda: "33CXM94")
    assert ident.express_pin() == "9416"


def test_detect_service_tag_reads_sysfs(monkeypatch, tmp_path):
    fake = tmp_path / "product_serial"
    fake.write_text("33CXM94\n")
    monkeypatch.setattr(ident, "_SYSFS_SERIAL", fake)
    assert ident.detect_service_tag() == "33CXM94"


def test_detect_service_tag_placeholder_is_empty(monkeypatch, tmp_path):
    fake = tmp_path / "product_serial"
    fake.write_text("To Be Filled By O.E.M.")
    monkeypatch.setattr(ident, "_SYSFS_SERIAL", fake)
    # Falls through to sudo probes (which fail in tests) -> empty.
    monkeypatch.setattr(
        ident.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(OSError("no sudo")),
    )
    assert ident.detect_service_tag() == ""


def test_tag_from_board_serial_extracts_dell_field():
    # Dell encodes the tag as /<servicetag>/<mfg>/ in the baseboard serial.
    assert ident._tag_from_board_serial("/2WJVCD4/TWCMT005AF0038/") == "2WJVCD4"
    assert ident._tag_from_board_serial("  /2WJVCD4/TWCMT005AF0038/  ") == "2WJVCD4"
    # No slash-encoding: do not guess.
    assert ident._tag_from_board_serial("2WJVCD4") == ""
    assert ident._tag_from_board_serial("") == ""


def test_express_pin_from_board_tag_matches_sticker():
    # tag 2WJVCD4 -> Express Service Code 6321857368 -> PIN 7368.
    assert ident.express_pin("2WJVCD4") == "7368"


def test_detect_service_tag_falls_back_to_board_serial(monkeypatch, tmp_path):
    blank = tmp_path / "product_serial"
    blank.write_text("\n")  # system serial empty (field-seen GB10)
    board = tmp_path / "board_serial"
    board.write_text("/2WJVCD4/TWCMT005AF0038/\n")
    monkeypatch.setattr(ident, "_SYSFS_SERIAL", blank)
    monkeypatch.setattr(ident, "_SYSFS_BOARD_SERIAL", board)
    # sudo probes unavailable under test: only the direct sysfs reads count.
    monkeypatch.setattr(
        ident.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(OSError("no sudo")),
    )
    assert ident.detect_service_tag() == "2WJVCD4"
    assert ident.express_pin() == "7368"
