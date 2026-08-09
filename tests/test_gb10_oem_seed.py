"""OEM cloud-init seed render - the customized-ISO injection that replaces the
subiquity-identity path. Guards the YAML validity + the load-bearing pieces
(users: for OOBE-skip, the b64 write_files, single-source provisioning URL)
WITHOUT the multi-minute 9 GB xorriso repack.
"""

from __future__ import annotations

import base64

import pytest

yaml = pytest.importorskip("yaml")

from sddc.commands.gb10_serve_iso import _render_oemdata_cloud_init

_KEYS = [
    "ssh-ed25519 AAAAC3Nz" + "exampleone autosre@host",
    "ssh-ed25519 AAAAC3Nz" + "exampletwo sddc-dap-mgmt@host",
]


def _render(tmp_path):
    seed_path = _render_oemdata_cloud_init(tmp_path, _KEYS, "testhost")
    return seed_path, yaml.safe_load(seed_path.read_text())


def test_seed_is_valid_cloud_config(tmp_path):
    seed_path, doc = _render(tmp_path)
    assert seed_path.read_text().lstrip().startswith("#cloud-config")
    assert isinstance(doc, dict)


def test_users_block_present_for_oobe_skip(tmp_path):
    # The `users:` block is THE OOBE-skip signal per NVIDIA Table 1.
    _, doc = _render(tmp_path)
    names = [u.get("name") for u in doc["users"] if isinstance(u, dict)]
    assert "delladmin" in names
    delladmin = next(u for u in doc["users"] if u.get("name") == "delladmin")
    assert delladmin["ssh_authorized_keys"] == _KEYS


def test_write_files_carry_b64_scripts_resolving_server_dynamically(tmp_path):
    _, doc = _render(tmp_path)
    by_path = {e["path"]: e for e in doc["write_files"]}
    for p in (
        "/usr/local/sbin/oem-set-identity.sh",
        "/usr/local/sbin/sddc-cli-bootstrap.sh",
        "/etc/systemd/system/sddc-onboard.service",
    ):
        assert p in by_path, f"{p} missing from write_files"
        assert by_path[p]["encoding"] == "b64"
    # The provisioning server is NOT baked: the onboard unit resolves it at start
    # from /etc/sddc-provisioning-server (persisted at install from the boot
    # cmdline). No literal IP, no leftover placeholder.
    unit = base64.b64decode(by_path["/etc/systemd/system/sddc-onboard.service"]["content"]).decode()
    assert "/etc/sddc-provisioning-server" in unit
    assert "http://10.88.0.1" not in unit
    assert "${PROVISIONING_URL}" not in unit


def test_runcmd_starts_onboard_on_this_boot(tmp_path):
    # enable alone misses the first boot in the OEM-seed path - must start --no-block.
    _, doc = _render(tmp_path)
    flat = " ".join(" ".join(map(str, c)) if isinstance(c, list) else str(c) for c in doc["runcmd"])
    assert "start --no-block sddc-onboard.service" in flat
    assert "oem-set-identity.sh" in flat
    assert "sddc-cli-bootstrap.sh" in flat


def test_loadbearing_nocloud_cfg_and_oem_hook_staged(tmp_path):
    _render_oemdata_cloud_init(tmp_path, _KEYS, "testhost")
    base = tmp_path / "oemdata"
    assert (base / "cloud-init" / "cfg.d" / "99-oem-nocloud.cfg").is_file()
    assert (base / "oem-iso-cfg.sh").is_file()
    meta = (base / "cloud-init" / "seed" / "meta-data").read_text()
    assert "testhost" in meta and "${HOSTNAME}" not in meta


def test_no_unsubstituted_placeholders_leak(tmp_path):
    # The header-comment ${WRITE_FILES} bug: assert no ${...} token survives.
    seed_path, _ = _render(tmp_path)
    text = seed_path.read_text()
    for tok in ("${WRITE_FILES}", "${SSH_KEYS}", "${HOSTNAME}", "${PROVISIONING_URL}"):
        assert tok not in text, f"unsubstituted {tok} leaked into rendered seed"


def test_refuses_keyless_build(tmp_path):
    from sddc.output import SddcError

    with pytest.raises(SddcError, match="keyless"):
        _render_oemdata_cloud_init(tmp_path, [], "testhost")
