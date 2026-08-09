"""sddc okd - community-OKD 3-node compact HCI cluster (package).

Public surface preserved across the file-size-limit split: the Click
``okd`` group plus every pure helper / renderer the test-suite imports.
The command submodules are imported for their registration side-effect
(each ``@okd.command`` attaches to the group).
"""

from __future__ import annotations

# Command submodules - imported last, purely for the side-effect of
# registering each `@okd.command` on the group above.
from sddc.commands.okd import (
    _verify,
    day2,
    orchestrate,
    phase_install,
    phase_platform,
    phase_setup,
)
from sddc.commands.okd._core import (
    OKD_CLUSTER,
    _deep_merge_keep,
    _default_okd_block,
    _inputs_hash,
    _manifest_image_refs,
    _pull_secret,
    discover_data_devices,
    etcd_optane_eligible_at,
    ip_in,
    load_okd_matrix,
    matrix_image_refs,
    pin_manifest,
    select_matrix_row,
)
from sddc.commands.okd._group import okd
from sddc.commands.okd._helpers import (
    _classify_csr,
    _expected_node_identities,
    _parse_csr,
    classify_data_device,
    device_signature_decision,
    optane_layout_plan,
)
from sddc.commands.okd._render import (
    render_agent_config,
    render_ceph_cluster,
    render_install_config,
    render_kubeletconfig,
    render_metallb_pool,
    render_reference_vm,
    render_rook_values,
    render_storage_stack,
    render_vm_ns_quota,
)
from sddc.commands.okd.day2 import (
    backup_set_complete,
    etcd_move_preconditions,
    render_etcd_mc,
)
from sddc.commands.okd.orchestrate import _UP_PHASES
from sddc.creds import get_credential

__all__ = [
    "OKD_CLUSTER",
    "_UP_PHASES",
    "_classify_csr",
    "_deep_merge_keep",
    "_default_okd_block",
    "_expected_node_identities",
    "_inputs_hash",
    "_manifest_image_refs",
    "_parse_csr",
    "_pull_secret",
    "_verify",
    "backup_set_complete",
    "classify_data_device",
    "day2",
    "device_signature_decision",
    "discover_data_devices",
    "etcd_move_preconditions",
    "etcd_optane_eligible_at",
    "render_etcd_mc",
    "get_credential",
    "ip_in",
    "load_okd_matrix",
    "matrix_image_refs",
    "okd",
    "optane_layout_plan",
    "orchestrate",
    "phase_install",
    "phase_platform",
    "phase_setup",
    "pin_manifest",
    "render_agent_config",
    "render_ceph_cluster",
    "render_install_config",
    "render_kubeletconfig",
    "render_metallb_pool",
    "render_reference_vm",
    "render_rook_values",
    "render_storage_stack",
    "render_vm_ns_quota",
    "select_matrix_row",
]
