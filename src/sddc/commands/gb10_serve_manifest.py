"""Centralized provisioning manifest - single source of truth for `sddc gb10 serve`.

`{data_path}/manifest.yaml` is the one document every fresh-GB10 onboard consumer
reads: `target_python`, the staged wheel filenames, the sddc-cli bundle pointer,
ISO metadata, and the LAN binding. Producers (the isolation preflight, ISO
staging, wheelhouse build, repo-wheel build) each merge their own section via the
flock-protected helper below so concurrent staging steps can't lose updates.

Consumers (``gb10_onboard.py``'s ``_fetch_manifest`` + ``_fetch_target_python``,
the nginx static alias served as ``GET /manifest.yaml``, and the first-boot
``sddc-cli-bootstrap.sh``) read this document. There are no per-artifact
sidecars - this file is authoritative.

Schema v1::

    schema_version: 1
    generated_at: "2026-05-28T14:32:00Z"
    target_python: "3.14"
    sddc_cli_bundle:
      dir: "repos/sddc-cli-bundle"
      manifest_sha256: "<hex>"
    wheels:
      meeting-scribe: "meeting_scribe-1.3.0-py3-none-any.whl"
      autosre: "autosre-0.4.2-py3-none-any.whl"
    iso:
      ubuntu_codename: "noble"
      iso_sha256: "<hex>"
    lan:
      iface: "eth1"
      ip: "10.88.0.1"
      range: "10.88.0.100,10.88.0.200,12h"
"""

from __future__ import annotations

import fcntl
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from sddc.output import SddcError

SCHEMA_VERSION = 1

# Keys every consumer requires before the provisioning server is considered
# ready. `serve up` asserts these exist after staging, before the Helm install.
REQUIRED_FIELDS: tuple[tuple[str, ...], ...] = (
    ("target_python",),
    ("wheels", "meetingscribe"),
    ("wheels", "autosre"),
    ("sddc_cli_bundle", "dir"),
    ("iso", "iso_sha256"),
    ("lan", "iface"),
    ("lan", "ip"),
    # 100%-offline caches - the manifest is the offline-readiness gate.
    ("hf_models", "nvidia/Qwen3.6-35B-A3B-NVFP4"),  # the translation model must be staged
    ("mise", "interpreter"),
    # ("apt_repo", "packages_sha"), # added with _stage_apt_repo (#22)
    # ("fwupd", "cabs"), # added with _stage_fwupd (#23)
)


def _manifest_path(data_path: Path) -> Path:
    return Path(data_path) / "manifest.yaml"


def _lock_path(data_path: Path) -> Path:
    return Path(data_path) / ".manifest.lock"


def _deep_merge(base: dict[str, Any], updates: dict[str, Any]) -> None:
    """Recursively merge ``updates`` into ``base`` in place.

    Nested dicts are merged key-by-key so two producers writing different
    sub-keys of the same top-level section (e.g. ``iso.codename`` and
    ``iso.iso_sha256``) don't clobber each other.
    """
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def write_manifest_fields(data_path: Path, updates: dict[str, Any]) -> None:
    """Flock-protected read-modify-write merge into ``manifest.yaml``.

    Multiple staging steps merge into the same file safely. The lock is held
    across read+merge+rename so a concurrent writer always sees the prior
    writer's changes before applying its own (no lost updates).
    """
    data_path = Path(data_path)
    data_path.mkdir(parents=True, exist_ok=True)
    manifest = _manifest_path(data_path)
    lock = _lock_path(data_path)
    with open(lock, "w") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            doc: dict[str, Any] = {}
            if manifest.exists():
                loaded = yaml.safe_load(manifest.read_text())
                if isinstance(loaded, dict):
                    doc = loaded
            doc.setdefault("schema_version", SCHEMA_VERSION)
            doc["generated_at"] = datetime.now(UTC).isoformat()
            _deep_merge(doc, updates)
            tmp = manifest.with_suffix(manifest.suffix + ".tmp")
            tmp.write_text(yaml.safe_dump(doc, sort_keys=True))
            tmp.replace(manifest)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def read_manifest(data_path: Path) -> dict[str, Any]:
    """Return the parsed manifest, or {} if it doesn't exist yet."""
    manifest = _manifest_path(data_path)
    if not manifest.exists():
        return {}
    loaded = yaml.safe_load(manifest.read_text())
    return loaded if isinstance(loaded, dict) else {}


def _missing_fields(doc: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for path in REQUIRED_FIELDS:
        cur: Any = doc
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                missing.append(".".join(path))
                break
            cur = cur[key]
    return missing


def assert_manifest_complete(data_path: Path) -> None:
    """Raise SddcError listing any required field absent from the manifest.

    Called by `serve up` after all staging steps, before the Helm install -
    an incomplete manifest means the fresh GB10 would fail to onboard.
    """
    doc = read_manifest(data_path)
    missing = _missing_fields(doc)
    if missing:
        raise SddcError(
            "provisioning manifest is incomplete - missing required field(s): "
            + ", ".join(missing)
            + f"\n  (manifest at {_manifest_path(data_path)})"
        )
