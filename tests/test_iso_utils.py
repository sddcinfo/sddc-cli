"""Tests for sddc.iso_utils -- ISO GPT parsing with 2048-byte sectors."""

import pytest

from sddc.iso_utils import EFI_SYSTEM_GUID, parse_iso_gpt


def test_parse_iso_gpt_returns_5_partitions(iso_gpt_fixture):
    """Synthetic ISO fixture has exactly 5 partitions."""
    partitions = parse_iso_gpt(iso_gpt_fixture)
    assert len(partitions) == 5


def test_parse_iso_gpt_esp_is_first(iso_gpt_fixture):
    """First partition is EFI System Partition."""
    partitions = parse_iso_gpt(iso_gpt_fixture)
    assert partitions[0]["is_esp"] is True
    assert partitions[0]["type_guid"] == EFI_SYSTEM_GUID


def test_parse_iso_gpt_partition_names(iso_gpt_fixture):
    """Partitions have expected names."""
    partitions = parse_iso_gpt(iso_gpt_fixture)
    names = [p["name"] for p in partitions]
    assert names == ["esp", "seed-data", "verity_sig", "verity", "rootfs"]


def test_parse_iso_gpt_start_bytes(iso_gpt_fixture):
    """Start bytes are correct (LBA * 2048)."""
    partitions = parse_iso_gpt(iso_gpt_fixture)
    esp = partitions[0]
    assert esp["start_byte"] == 512 * 2048  # 1,048,576


def test_parse_iso_gpt_size_bytes(iso_gpt_fixture):
    """Size bytes are computed correctly."""
    partitions = parse_iso_gpt(iso_gpt_fixture)
    esp = partitions[0]
    expected_size = (1535 - 512 + 1) * 2048
    assert esp["size_bytes"] == expected_size


def test_parse_iso_gpt_numbering(iso_gpt_fixture):
    """Partitions are numbered 1-5."""
    partitions = parse_iso_gpt(iso_gpt_fixture)
    numbers = [p["number"] for p in partitions]
    assert numbers == [1, 2, 3, 4, 5]


def test_parse_iso_gpt_bad_signature(tmp_path):
    """Raises ValueError for file without GPT signature at byte 2048."""
    bad_iso = tmp_path / "bad.iso"
    bad_iso.write_bytes(b"\x00" * 8192)
    with pytest.raises(ValueError, match="Invalid GPT signature"):
        parse_iso_gpt(str(bad_iso))


def test_parse_iso_gpt_truncated_file(tmp_path):
    """Raises ValueError for file too short to contain GPT header."""
    short_iso = tmp_path / "short.iso"
    short_iso.write_bytes(b"\x00" * 2048)  # No room for header
    with pytest.raises(ValueError):
        parse_iso_gpt(str(short_iso))
