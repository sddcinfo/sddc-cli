"""Shared test fixtures for sddc-cli tests."""

import hashlib
import hmac
import os
import struct
import uuid
from typing import TypedDict

import pytest

# The unified appliance admin password the shared-realm fixture seeds.
SHARED_ADMIN_PASSWORD = "DellMeetingAdmin9416"


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    """The admin console's status probes share a process-global TTL cache
    (probe_async). Clear it around every test so a cached result from one test
    never leaks into the next (the cache is a live-system optimization, not
    test state)."""
    from sddc.admin_console import probe_async

    probe_async.clear_cache()
    yield
    probe_async.clear_cache()


# --- host-profile pinning: the console's appliance gate ------------------------
# The :4443 console refuses every gb10-only route with 403 BEFORE auth on a
# non-gb10 host (admin_console.host_gate). On the appliance the gate passes and
# the route answers, so a console test that never pins the profile passes on-box
# and 403s on a generic runner, and any "expect 403" assertion in such a test
# passes there for the WRONG reason. Route tests pin the profile explicitly.


def pin_host_profile(monkeypatch, name: str) -> None:
    """Force the resolved host profile to ``name`` for the duration of one test.

    Patches the immutable-identity seam rather than setting ``SDDC_HOST_PROFILE``:
    the env override may only preserve or REDUCE a host's posture, never elevate
    an unrelated box to gb10 (host_profile refuses that fail-closed), so env alone
    can never fake the appliance on a runner. Clears the ``lru_cache`` so the pin
    takes effect even if something already resolved the profile.
    """
    from sddc import host_profile

    monkeypatch.setattr(host_profile, "_identity_profile", lambda: name)
    monkeypatch.setattr(host_profile, "_read_machine_profile", lambda: None)
    monkeypatch.delenv("SDDC_HOST_PROFILE", raising=False)
    host_profile.reset_host_profile_cache()


@pytest.fixture(autouse=True)
def _host_profile_cache():
    """``host_profile_name()`` is ``lru_cache``d process-wide, so one test's
    resolution would otherwise survive into the next (and a later pin would be
    ignored). Clear it on both edges; teardown runs after monkeypatch undo, so
    the next test re-resolves against the real box."""
    from sddc import host_profile

    host_profile.reset_host_profile_cache()
    yield
    host_profile.reset_host_profile_cache()


@pytest.fixture
def gb10_host(monkeypatch):
    """Pin this test to the GB10 appliance profile.

    Use it for anything that exercises appliance-only behavior (the console's
    gb10-gated routes, the MFU denominator, radio ownership) so the assertions
    are about the contract rather than about the box the suite happens to run on.
    """
    from sddc import host_profile

    pin_host_profile(monkeypatch, host_profile.GB10)
    return host_profile.GB10


@pytest.fixture
def linux_server_host(monkeypatch):
    """Pin this test to the linux-server profile (the non-appliance side of a
    host-dependent contract)."""
    from sddc import host_profile

    pin_host_profile(monkeypatch, host_profile.LINUX_SERVER)
    return host_profile.LINUX_SERVER


class _OpsAccepted:
    """Stand-in for the net daemon's grant/revoke HTTP answer."""

    status_code = 200


@pytest.fixture(autouse=True)
def _no_live_network_admin(monkeypatch):
    """Keep the console's best-effort network-admin grant off the real network.

    Signing in (or out) POSTs to the meeting-scribe net daemon's loopback ops
    endpoint. On the appliance that daemon is LIVE on 127.0.0.1:4480, so every
    test sign-in really mutated the ``ms-allowed-admins`` ipset; on a runner it
    burned the connect budget and filled the log with refusals. Stub the HTTP
    boundary, not ``grant``/``revoke`` themselves, which
    test_admin_console_network_admin drives directly (it re-patches this seam).
    """
    from sddc.admin_console import network_admin

    monkeypatch.setattr(network_admin.httpx, "post", lambda *a, **k: _OpsAccepted())


@pytest.fixture
def admin_realm(monkeypatch, tmp_path):
    """Seed a tmp meeting-scribe shared-auth realm so the :4443 console can sign in
    and mint/validate the shared ``scribe_admin`` cookie. Sets the exact env
    overrides the console honors (``SCRIBE_ADMIN_SECRET_FILE``,
    ``MEETING_SCRIBE_SESSION_SALT_PATH``, ``SCRIBE_STATE_DIR``) and writes the four
    credential files (admin-secret, session-salt, auth-version, admin-password-hmac).
    Returns the admin password."""
    cfg = tmp_path / "ms-config"
    state = tmp_path / "ms-state"
    cfg.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    secret_path = cfg / "admin-secret"
    secret_path.write_text("a" * 64, encoding="utf-8")
    (cfg / "session-salt").write_bytes(b"S" * 32)
    monkeypatch.setenv("SCRIBE_ADMIN_SECRET_FILE", str(secret_path))
    monkeypatch.setenv("MEETING_SCRIBE_SESSION_SALT_PATH", str(cfg / "session-salt"))
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(state))
    (state / "auth-version").write_text("1", encoding="utf-8")
    digest = hmac.new(
        secret_path.read_bytes().strip(), SHARED_ADMIN_PASSWORD.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    (state / "admin-password-hmac").write_text(digest, encoding="utf-8")
    return SHARED_ADMIN_PASSWORD


# --- GB10-hardware test gating -------------------------------------------------
# Recurring failure class: a test that needs the real appliance (Dell Service Tag,
# GPU, BMC, IncusOS nodes) runs on a generic GitHub runner and fails. Prevent it
# centrally: mark such tests `@pytest.mark.gb10` (or staging_hardware), and this
# hook auto-skips them whenever we're NOT on the appliance, so they can never fail
# in CI - no per-test self-skip to remember. Genuinely portable tests stay
# unmarked and keep running everywhere (the right answer for code that merely
# READS hardware is to degrade gracefully, e.g. appliance_identity returns "" off
# a Dell box, not to mark the test gb10).
_HARDWARE_MARKERS = {"gb10", "staging_hardware"}


def _on_gb10() -> bool:
    """True only on the actual appliance. CI / generic boxes are False, so
    hardware-marked tests auto-skip there. Signal: not in CI AND a real Dell
    Service Tag is readable (a generic VM has none)."""
    if os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI"):
        return False
    try:
        from sddc.tools.appliance_identity import detect_service_tag

        return bool(detect_service_tag())
    except Exception:
        return False


def pytest_collection_modifyitems(config, items):
    if _on_gb10():
        return
    skip = pytest.mark.skip(reason="needs GB10 appliance hardware; auto-skipped off-box / in CI")
    for item in items:
        if _HARDWARE_MARKERS & set(item.keywords):
            item.add_marker(skip)


class _PartitionInfo(TypedDict):
    name: str
    type_guid: uuid.UUID
    start_lba: int
    end_lba: int


# Known partition metadata matching real IncusOS ISO structure
ISO_PARTITIONS: list[_PartitionInfo] = [
    {
        "name": "esp",
        "type_guid": uuid.UUID("C12A7328-F81F-11D2-BA4B-00A0C93EC93B"),
        "start_lba": 512,  # 512 * 2048 = 1,048,576 bytes
        "end_lba": 1535,  # size = 1024 * 2048 = 2,097,152 bytes (~2 MB)
    },
    {
        "name": "seed-data",
        "type_guid": uuid.UUID("0FC63DAF-8483-4772-8E79-3D69D8477DE4"),  # Linux FS
        "start_lba": 1048832,  # 1048832 * 2048 = 2,148,019,200 (approximate)
        "end_lba": 1097727,  # ~100 MB
    },
    {
        "name": "verity_sig",
        "type_guid": uuid.UUID("6A7CEAFB-1234-5678-9ABC-DEF012345678"),  # Custom
        "start_lba": 1100000,
        "end_lba": 1100007,  # ~16 KB
    },
    {
        "name": "verity",
        "type_guid": uuid.UUID("7A7CEAFB-1234-5678-9ABC-DEF012345678"),  # Custom
        "start_lba": 1100800,
        "end_lba": 1149695,  # ~100 MB
    },
    {
        "name": "rootfs",
        "type_guid": uuid.UUID("8A7CEAFB-1234-5678-9ABC-DEF012345678"),  # Custom
        "start_lba": 1152000,
        "end_lba": 1675263,  # ~1 GB
    },
]


def _encode_guid(guid: uuid.UUID) -> bytes:
    """Encode UUID to GPT mixed-endian format."""
    # GPT stores GUIDs in mixed endian:
    # first 3 components (time_low, time_mid, time_hi_version) as LE
    # last 2 components (clock_seq, node) as BE
    fields = guid.fields  # (time_low, time_mid, time_hi_version, clock_seq_hi, clock_seq_lo, node)
    result = struct.pack("<IHH", fields[0], fields[1], fields[2])
    result += struct.pack(">BB", fields[3], fields[4])
    node_bytes = fields[5].to_bytes(6, byteorder="big")
    result += node_bytes
    return result


def build_iso_gpt_fixture() -> bytes:
    """Build a synthetic ISO binary with valid GPT header and partition entries.

    The fixture is ~70KB -- just enough to contain:
    - Protective MBR (bytes 0-511) -- zeroed
    - GPT header at byte 2048 (LBA 1 in 2048-byte sectors)
    - Partition entries at byte 4096 (LBA 2)
    """
    # Total size: enough to hold header + entries
    # LBA 0: bytes 0-2047 (protective MBR area, zeroed)
    # LBA 1: bytes 2048-4095 (GPT header)
    # LBA 2+: bytes 4096+ (partition entries)
    data = bytearray(70 * 1024)  # 70 KB

    # GPT Header at byte 2048
    header_offset = 2048
    num_entries = 128
    entry_size = 128

    header = bytearray(512)
    # Signature
    header[0:8] = b"EFI PART"
    # Revision 1.0
    struct.pack_into("<I", header, 8, 0x00010000)
    # Header size
    struct.pack_into("<I", header, 12, 92)
    # Header CRC32 (placeholder)
    struct.pack_into("<I", header, 16, 0)
    # Reserved
    struct.pack_into("<I", header, 20, 0)
    # My LBA
    struct.pack_into("<Q", header, 24, 1)
    # Alternate LBA
    struct.pack_into("<Q", header, 32, 0xFFFFFFFF)
    # First usable LBA
    struct.pack_into("<Q", header, 40, 34)
    # Last usable LBA
    struct.pack_into("<Q", header, 48, 0xFFFFFFFF)
    # Disk GUID
    disk_guid = uuid.uuid4()
    header[56:72] = _encode_guid(disk_guid)
    # Partition entry start LBA
    struct.pack_into("<Q", header, 72, 2)
    # Number of partition entries
    struct.pack_into("<I", header, 80, num_entries)
    # Size of partition entry
    struct.pack_into("<I", header, 84, entry_size)
    # Partition entry array CRC32 (placeholder)
    struct.pack_into("<I", header, 88, 0)

    data[header_offset : header_offset + 512] = header

    # Partition entries starting at byte 4096 (LBA 2 * 2048)
    entry_offset = 4096
    for i, pinfo in enumerate(ISO_PARTITIONS):
        offset = entry_offset + i * entry_size
        entry = bytearray(entry_size)

        # Partition type GUID
        entry[0:16] = _encode_guid(pinfo["type_guid"])
        # Unique partition GUID
        entry[16:32] = _encode_guid(uuid.uuid4())
        # Start LBA
        struct.pack_into("<Q", entry, 32, pinfo["start_lba"])
        # End LBA
        struct.pack_into("<Q", entry, 40, pinfo["end_lba"])
        # Attributes
        struct.pack_into("<Q", entry, 48, 0)
        # Name (UTF-16LE, up to 36 chars = 72 bytes)
        name_encoded = pinfo["name"].encode("utf-16-le")[:72]
        entry[56 : 56 + len(name_encoded)] = name_encoded

        data[offset : offset + entry_size] = entry

    return bytes(data)


@pytest.fixture
def iso_gpt_fixture(tmp_path):
    """Write a synthetic ISO GPT binary to a temp file and return its path."""
    iso_data = build_iso_gpt_fixture()
    iso_path = tmp_path / "test-incusos.iso"
    iso_path.write_bytes(iso_data)
    return str(iso_path)


# Sample efibootmgr -v output from real SuperMicro E200-8D hardware
SAMPLE_EFIBOOTMGR_OUTPUT = """\
BootCurrent: 000E
Timeout: 1 seconds
BootOrder: 000E,0010
Boot0000* IncusOS SDA\tHD(1,GPT,abcd-1234)/File(\\EFI\\systemd\\systemd-bootx64.efi)
Boot0003* EFI Internal Shell\tFvFile(7c04a583-9957-4aa7-8b43-1a1a839be5bc)
Boot000E* UEFI: IP4 Intel(R) I350 Gigabit Network Connection\tPciRoot(0x0)/Pci(0x1f,0x6)/MAC(ac1f6b6c5a76,1)/IPv4(0.0.0.0)
Boot000F  UEFI: IP4 Intel(R) I350 Gigabit Network Connection\tPciRoot(0x0)/Pci(0x1f,0x6)/MAC(ac1f6b6c5a6c,1)/IPv4(0.0.0.0)
Boot0010* Linux Boot Manager\tHD(1,GPT,efgh-5678)/File(\\EFI\\BOOT\\BOOTX64.EFI)
Boot0011  UEFI: IP4 Intel(R) X550 10GbE SFP+\tPciRoot(0x0)/Pci(0x3,0x0)/MAC(ac1f6b6c5d5c,1)/IPv4(0.0.0.0)
"""

SAMPLE_EFIBOOTMGR_WITH_INSTALLER = """\
BootCurrent: 000E
Timeout: 1 seconds
BootOrder: 000E
Boot0000* IncusOS Installer\tHD(1,GPT,xxxx-yyyy)/File(\\EFI\\BOOT\\BOOTX64.EFI)
Boot000E* UEFI: IP4 Intel(R) I350 Gigabit Network Connection\tPciRoot(0x0)/Pci(0x1f,0x6)/MAC(ac1f6b6c5a76,1)/IPv4(0.0.0.0)
Boot0010* Linux Boot Manager\tHD(1,GPT,efgh-5678)/File(\\EFI\\BOOT\\BOOTX64.EFI)
"""


@pytest.fixture
def efibootmgr_output():
    """Sample efibootmgr -v output from real hardware."""
    return SAMPLE_EFIBOOTMGR_OUTPUT


@pytest.fixture
def efibootmgr_with_installer():
    """Sample efibootmgr -v output with an installer entry present."""
    return SAMPLE_EFIBOOTMGR_WITH_INSTALLER
