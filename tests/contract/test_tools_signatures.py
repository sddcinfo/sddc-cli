"""Contract test: pin the public signatures of sddc.tools.* functions
that future blueprint plugins will call. Any change to one of these
signatures must be paired with a coordinated plugin update.

These tests exist to catch silent breakage when commands.* helpers are
refactored. They do NOT require live infrastructure.
"""

from __future__ import annotations

import inspect


def _params(fn) -> list[str]:
    """Return the ordered list of parameter names for `fn`."""
    return list(inspect.signature(fn).parameters.keys())


def test_redfish_client_constructor() -> None:
    from sddc.tools.redfish import RedfishClient

    expected = ["host", "username", "password", "max_retries", "timeout"]
    assert _params(RedfishClient.__init__)[1:] == expected


def test_redfish_vendor_enum() -> None:
    from sddc.tools.redfish import Vendor

    assert {v.value for v in Vendor} == {"supermicro", "dell", "generic"}


def test_redfish_discover_vendor() -> None:
    from sddc.tools.redfish import RedfishClient, discover_vendor

    assert _params(discover_vendor) == ["client"]
    sig = inspect.signature(discover_vendor)
    assert sig.parameters["client"].annotation is RedfishClient


def test_gb10_run_remote() -> None:
    from sddc.tools.gb10 import run_remote

    assert _params(run_remote) == ["host", "user", "key", "cmd", "check", "timeout"]


def test_gb10_scp_to() -> None:
    from sddc.tools.gb10 import scp_to

    assert _params(scp_to) == ["host", "user", "key", "local_path", "remote_path"]


def test_cluster_generate_cert() -> None:
    from sddc.tools.cluster import generate_cluster_cert_with_sans

    assert _params(generate_cluster_cert_with_sans) == ["nodes"]


def test_linstor_build_wipe_plan() -> None:
    from sddc.tools.linstor import build_wipe_plan

    assert _params(build_wipe_plan) == ["nodes", "zfs_pool"]


def test_k8s_render_manifest() -> None:
    from sddc.tools.k8s import render_manifest

    assert _params(render_manifest) == ["path", "config", "nodes"]


def test_redfish_exception_hierarchy() -> None:
    from sddc.tools.redfish import (
        RedfishAuthError,
        RedfishConnectionError,
        RedfishError,
        RedfishHTTPError,
    )

    assert issubclass(RedfishAuthError, RedfishError)
    assert issubclass(RedfishConnectionError, RedfishError)
    assert issubclass(RedfishHTTPError, RedfishError)
