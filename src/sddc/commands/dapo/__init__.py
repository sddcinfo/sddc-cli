"""sddc dapo - on-prem Dell Automation Platform (NEO) deployment.

Codified, idempotent automation for deploying Dell Automation Platform
v2.0.0.0 (Dell Native Edge Orchestrator) onto a parallel Talos/Incus
cluster, and onboarding the Supermicro nodes as Redfish endpoints.

Kept deliberately separate from ``sddc dap`` (the SaaS catalog client in
dap.py) - this is the on-prem orchestrator install, a different system.

Phase 1 surface (this module, more phases land incrementally):
    sddc dapo stage      - verify Dell signature + sha256 checksums, extract bundle
    sddc dapo snapshot   - pre-build safety snapshot of the EXISTING cluster

Every subcommand is idempotent and safe to re-run after a partial
failure: each step checks whether its work is already done before
redoing it. Persisted artifacts go to ~/.sddc/dap/ (mode 0700); no
secrets and no large bundle artifacts ever land in the repo tree.

Split into a package (one file per phase) so no module exceeds the
1000-line hard limit; behaviour is unchanged.
"""

from __future__ import annotations

from . import admin_client as _admin_client
from . import blueprint as _blueprint

# Import the phase command modules for their side effect of registering
# their @dapo.command()/@runner.command() subcommands on the group(s).
from . import cluster as _cluster  # noqa: F401
from . import cluster_postinstall as _cluster_postinstall
from . import install as _install  # noqa: F401
from . import license as _license  # noqa: F401
from . import loader as _loader  # noqa: F401
from . import plugin as _plugin
from . import runner_cmds as _runner_cmds  # noqa: F401
from . import stage as _stage  # noqa: F401
from ._group import dapo as _dapo_group

_admin_client.register(_dapo_group)
_blueprint.register(_dapo_group)
_cluster_postinstall.register(_dapo_group)
_plugin.register(_dapo_group)
from ._core import (
    LOADER_CONTAINER,
    _bmc_creds_for,
    _boost_loader_now,
    _configure_org_realm,
    _dapo_netpol_relax_snippet,
    _ensure_dapo_webhook_cert_valid,
    _ensure_dnsmasq_external_listen,
    _ensure_keycloak_hostname_pinned,
    _ensure_private_dir,
    _ensure_registry_pull_secret,
    _iam_db_bypass_snippet,
    _keycloak_boost_snippet,
    _label_dap_namespace_for_webhook_inject,
    _linstor_ctl,
    _linstor_ctl_json,
    _loader_boost_snippet,
    _loader_inspect,
    _outer_entries,
    _phase3c_canary,
    _psa_boost_snippet,
    _restart_dapo_nats,
    _run_step,
    _runner_exec,
    _runner_status_dict,
    _runner_type,
    _scrub,
    _sddc_bin,
    _unzip_to,
    _wipe_orphaned_portal_pvcs,
    _write_dnsmasq_records,
    _write_runner_hosts,
    _zip_member_size,
    parse_checksum_file,
    sha256_file,
    verify_dell_signature,
)
from ._group import dapo, runner

__all__ = [
    "dapo",
    "runner",
    "_outer_entries",
    "parse_checksum_file",
    "sha256_file",
    "verify_dell_signature",
    "LOADER_CONTAINER",
    "_bmc_creds_for",
    "_boost_loader_now",
    "_configure_org_realm",
    "_dapo_netpol_relax_snippet",
    "_ensure_dapo_webhook_cert_valid",
    "_ensure_keycloak_hostname_pinned",
    "_label_dap_namespace_for_webhook_inject",
    "_restart_dapo_nats",
    "_ensure_private_dir",
    "_ensure_registry_pull_secret",
    "_iam_db_bypass_snippet",
    "_keycloak_boost_snippet",
    "_linstor_ctl",
    "_linstor_ctl_json",
    "_loader_boost_snippet",
    "_loader_inspect",
    "_phase3c_canary",
    "_psa_boost_snippet",
    "_run_step",
    "_runner_exec",
    "_runner_status_dict",
    "_runner_type",
    "_scrub",
    "_sddc_bin",
    "_unzip_to",
    "_wipe_orphaned_portal_pvcs",
    "_ensure_dnsmasq_external_listen",
    "_write_dnsmasq_records",
    "_write_runner_hosts",
    "_zip_member_size",
]
