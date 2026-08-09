"""Host posture for sddc-cli: which target host is this, fail-closed.

Reads the SAME machine-level source meeting-scribe reads
(``/etc/sddc/host-profile``), so the two services never disagree about the box
they run on. Detection is identity-authoritative: the gb10 profile unlocks
appliance mutations (GPU-mode switches, provisioning, radio ops, BMC), so it is
selectable ONLY when the immutable hardware identity says GB10. Configuration
can preserve or reduce a host's posture, never elevate an unrelated host to
gb10. ``SDDC_HOST_PROFILE`` is an explicit override honored only when it agrees
with the machine file (and, for gb10, with the immutable identity); any
disagreement or unknown value is a hard error so a misconfigured box refuses
host-gated commands rather than run the wrong one.

The detection primitives (``_identity_profile``, ``_read_machine_profile``) are
the monkeypatch seam tests use to fake hardware, matching meeting-scribe's
``host_profile`` module byte-for-byte in behavior so a shared-contract test can
assert the two stay in step.
"""

from __future__ import annotations

import os
import platform
from functools import lru_cache
from pathlib import Path

import click

_PRODUCT_NAME_PATH = Path("/sys/class/dmi/id/product_name")
_BOARD_NAME_PATH = Path("/sys/class/dmi/id/board_name")
_MACHINE_PROFILE_PATH = Path("/etc/sddc/host-profile")

GB10 = "gb10"
LINUX_SERVER = "linux-server"
MACOS = "macos"
_VALID = frozenset({GB10, LINUX_SERVER, MACOS})


class HostProfileError(RuntimeError):
    """Configuration disagrees with immutable identity, or is unknown. Raised
    at resolution time so a misconfigured host refuses a host-gated command
    rather than run with the wrong (possibly appliance-elevated) posture."""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _identity_profile() -> str:
    """Immutable hardware identity. The monkeypatch seam tests use to fake
    hardware; deployed CLIs cannot influence this via env."""
    if platform.system() == "Darwin":
        return MACOS
    machine = platform.machine().lower()
    product = _read(_PRODUCT_NAME_PATH).lower()
    board = _read(_BOARD_NAME_PATH).lower()
    # Arch guard: a stray "GB10" string must not elevate a non-aarch64 box.
    if ("gb10" in product or "gb10" in board) and machine in ("aarch64", "arm64"):
        return GB10
    return LINUX_SERVER


def _read_machine_profile() -> str | None:
    """Parse ``/etc/sddc/host-profile`` (``profile=<name>`` lines, or a bare
    name). Returns the declared name, or None if the file is absent/blank."""
    text = _read(_MACHINE_PROFILE_PATH)
    if not text:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("profile="):
            return line.split("=", 1)[1].strip()
        if line in _VALID:  # bare-name form
            return line
    return None


def _resolve_name() -> str:
    """Reconcile immutable identity with the machine file and env override,
    fail-closed. Returns the effective profile name or raises HostProfileError.

    Mirrors meeting-scribe's ``host_profile._resolve_name`` exactly (only the
    env var name differs) so the two services classify the same box identically.
    """
    identity = _identity_profile()

    file_name = _read_machine_profile()
    env_name = (os.environ.get("SDDC_HOST_PROFILE") or "").strip() or None
    for source, value in (("machine file", file_name), ("SDDC_HOST_PROFILE", env_name)):
        if value is not None and value not in _VALID:
            raise HostProfileError(f"unknown host profile {value!r} from {source}")

    if file_name is not None and env_name is not None and file_name != env_name:
        raise HostProfileError(
            f"host profile disagreement: SDDC_HOST_PROFILE={env_name} vs "
            f"/etc/sddc/host-profile={file_name}. Reconcile before running."
        )
    requested = env_name or file_name
    if requested is None:
        return identity

    if requested == GB10 and identity != GB10:
        raise HostProfileError(
            f"refusing to select gb10: immutable identity is {identity!r}. "
            "Configuration cannot elevate an unrelated host to the appliance "
            "profile (its commands mutate the GPU lease, radio, and BMC)."
        )
    # A request may preserve the identity, or REDUCE gb10 hardware to
    # linux-server (a sanctioned downgrade). Any other lateral move is refused.
    if requested == identity:
        return requested
    if requested == LINUX_SERVER and identity == GB10:
        return requested
    raise HostProfileError(
        f"host profile {requested!r} is not permitted on {identity!r} hardware "
        "(only preserve, or reduce gb10->linux-server, is allowed)."
    )


@lru_cache(maxsize=1)
def host_profile_name() -> str:
    """The effective profile name for this host. Cached; raises
    HostProfileError on a fail-closed misconfiguration."""
    return _resolve_name()


def reset_host_profile_cache() -> None:
    """Test seam: re-resolve on the next call."""
    host_profile_name.cache_clear()


def is_gb10() -> bool:
    """True only on genuine GB10 appliance hardware (identity-gated)."""
    return host_profile_name() == GB10


def require_host(*allowed: str, feature: str = "this command") -> str:
    """Return the resolved profile name, or exit the CLI cleanly when the host
    is not in ``allowed``. Use at a command/group callback to fence appliance-
    only ops; a fail-closed misconfiguration surfaces as a clean CLI error
    rather than a traceback.

    Example::

        @gb10.callback()
        @click.pass_context
        def _gate(ctx):
            if ctx.invoked_subcommand in _HOST_NEUTRAL:
                return
            require_host(GB10, feature=f"sddc gb10 {ctx.invoked_subcommand}")
    """
    try:
        name = host_profile_name()
    except HostProfileError as exc:
        raise click.ClickException(str(exc)) from exc
    if name not in allowed:
        want = " or ".join(allowed)
        raise click.ClickException(f"{feature} requires host profile {want}, but this host is {name!r}.")
    return name
