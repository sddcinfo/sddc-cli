"""Appliance identity: Dell Service Tag + derived Express PIN.

The Service Tag (DMI ``product_serial``) is the appliance's stable identity. The
4-digit Express PIN derived from it labels the recovery / SSH credential
(``DellMeetingAdmin<pin>``). NOTE: the PIN is a recovery/label aid only. It is
deliberately NOT a web-login secret for the GB10 admin console (4 digits is
brute-forceable on a network-facing surface), and there is no ``0000`` fallback:
an unreadable tag raises rather than minting a guessable value.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# DMI fields are frequently unset / templated on fresh boards; treat these as
# "no tag" so we never derive a credential from a placeholder.
_PLACEHOLDER_TAGS = {
    "",
    "notspecified",
    "systemserialnumber",
    "tobefilledbyo.e.m.",
    "defaultstring",
    "0123456789",
    "none",
    "0",
}

_SYSFS_SERIAL = Path("/sys/class/dmi/id/product_serial")
_SYSFS_BOARD_SERIAL = Path("/sys/class/dmi/id/board_serial")


def _clean_tag(raw: str) -> str:
    tag = "".join(raw.split())
    # Reject known placeholders AND any serial that is not a valid base-36 Service
    # Tag. A real Dell tag is short and alphanumeric; a generic VM / CI runner DMI
    # serial is a dashed UUID like "0000-0005-...-24", which would crash
    # int(tag, 36) in express_pin. Treat it as unreadable so callers take the
    # graceful no-tag path (appliance_password -> None) instead of a ValueError.
    if tag.lower() in _PLACEHOLDER_TAGS or not tag.isalnum():
        return ""
    return tag


def _tag_from_board_serial(raw: str) -> str:
    """Recover the Service Tag from the baseboard serial.

    Some GB10 units (field-seen 2026-06-17) ship with the SYSTEM serial (DMI
    type 1) blank while the real tag lives in the BASEBOARD serial (DMI type 2),
    Dell-encoded as ``/<servicetag>/<mfg-data>/`` (e.g.
    ``/2WJVCD4/TWCMT005AF0038/``). Pull the first slash-delimited field and clean
    it; a serial with no leading-slash encoding yields no tag (we do not guess).
    Without this the PIN silently diverges from the chassis sticker and breaks
    every credential derived from it.
    """
    s = raw.strip()
    if "/" not in s:
        return ""
    fields = [f for f in s.split("/") if f.strip()]
    return _clean_tag(fields[0]) if fields else ""


def detect_service_tag() -> str:
    """Read the Dell Service Tag; system serial first, then the baseboard serial.

    Returns the empty string when no real tag is readable (placeholders are
    treated as empty). Callers that need a guaranteed tag use
    :func:`service_tag_or_raise`.
    """
    try:
        tag = _clean_tag(_SYSFS_SERIAL.read_text(encoding="utf-8"))
        if tag:
            return tag
    except OSError:
        pass
    for argv in (
        ["sudo", "-n", "cat", str(_SYSFS_SERIAL)],
        ["sudo", "-n", "dmidecode", "-s", "system-serial-number"],
    ):
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
        except OSError, subprocess.SubprocessError:
            continue
        if out.returncode == 0:
            tag = _clean_tag(out.stdout)
            if tag:
                return tag
    # Fallback: the system serial is blank on some units, but the tag is still
    # present in the baseboard serial. Try sysfs (root only) then sudo dmidecode.
    try:
        tag = _tag_from_board_serial(_SYSFS_BOARD_SERIAL.read_text(encoding="utf-8"))
        if tag:
            return tag
    except OSError:
        pass
    for argv in (
        ["sudo", "-n", "cat", str(_SYSFS_BOARD_SERIAL)],
        ["sudo", "-n", "dmidecode", "-s", "baseboard-serial-number"],
    ):
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
        except OSError, subprocess.SubprocessError:
            continue
        if out.returncode == 0:
            tag = _tag_from_board_serial(out.stdout)
            if tag:
                return tag
    return ""


def service_tag_or_raise() -> str:
    """Return the Service Tag or raise if it cannot be read.

    Used by the PIN derivation so an unreadable tag is a hard error, never a
    silent ``0000``.
    """
    tag = detect_service_tag()
    if not tag:
        raise RuntimeError(
            "Dell Service Tag is unreadable (DMI product_serial empty or placeholder); cannot derive the appliance PIN."
        )
    return tag


def express_pin(service_tag: str | None = None) -> str:
    """PIN = last 4 digits of the Express Service Code (Service Tag in base-36).

    With no argument, reads the live tag (hard-fails if unreadable). A blank or
    invalid tag raises rather than returning a guessable default.
    """
    tag = service_tag if service_tag is not None else service_tag_or_raise()
    if not tag:
        raise RuntimeError("empty service tag; refusing to derive a 0000 PIN")
    return f"{int(tag, 36) % 10000:04d}"


def recovery_admin_password(service_tag: str | None = None) -> str:
    """The unified recovery credential ``DellMeetingAdmin<pin>`` (SSH + label).

    NOT the GB10 admin console web credential. See the module docstring.
    """
    return f"DellMeetingAdmin{express_pin(service_tag)}"
