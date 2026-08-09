"""Talos Linux VM management commands.

This package replaces the former single ``talos.py`` module. The split
is purely mechanical (one Click group, helpers, and command groups
across focused submodules); behaviour is unchanged.

The ``talos`` Click group lives in ``_group``; command submodules
register against it via ``@talos.command(...)``. Importing those
submodules here is what makes the commands show up on the group, so the
imports below are load-bearing - do not "clean them up".

``subprocess`` and the ``sddc.tools.talosctl`` helpers are re-exported
at package scope because the test-suite patches them as
``patch.object(talos_mod, "image_pull", ...)`` /
``patch.object(t.subprocess, "run", ...)``. The image-lifecycle
commands resolve those names through this package namespace at call
time, so the patches take effect exactly as they did pre-split.
"""

import subprocess  # re-exported: tests do patch.object(t.subprocess, "run", ...)

from sddc.tools.talosctl import (
    image_import,
    image_list,
    image_pull,
    images_talos_bundle,
)

from ._core import (
    _all_node_ips,
    _etcd_running,
    _host_pingable,
    _purge_stale_vm_leases,
    _talos_factory_schematic_id,
    _talos_section,
    _vm_mac,
    _write_dnsmasq_reservations,
    control_plane_names,
)
from ._group import (
    BOOT_TIMEOUT,
    IMAGE_ALIAS,
    _cluster_arg,
    _get_cluster,
    _get_config_dir,
    _image_alias,
    talos,
)

# Importing the command submodules registers their commands on the
# `talos` group. Order does not matter; each only needs `talos`.
from .image import download_image, import_image
from .image_lifecycle import bundle, image_import_cmd, pre_pull, seed_mirror
from .lifecycle import apply_configs, bootstrap_k8s, create_vms, generate_configs
from .status import destroy, status, verify

__all__ = [
    "BOOT_TIMEOUT",
    "IMAGE_ALIAS",
    "_all_node_ips",
    "_cluster_arg",
    "_etcd_running",
    "_get_cluster",
    "_get_config_dir",
    "_host_pingable",
    "_image_alias",
    "_purge_stale_vm_leases",
    "_talos_factory_schematic_id",
    "_talos_section",
    "_vm_mac",
    "_write_dnsmasq_reservations",
    "apply_configs",
    "bootstrap_k8s",
    "bundle",
    "control_plane_names",
    "create_vms",
    "destroy",
    "download_image",
    "generate_configs",
    "image_import",
    "image_import_cmd",
    "image_list",
    "image_pull",
    "images_talos_bundle",
    "import_image",
    "pre_pull",
    "seed_mirror",
    "status",
    "subprocess",
    "talos",
    "verify",
]
