"""Hermetic tests for `sddc k8s deploy-portal-proxy`.

DAP FQDN-mode portal-nginx:443 requires PROXY protocol (chart
ip_mode=false); ingress-nginx can't send it → dap-portal.sddc.info 502s
and install-upgrade.sh's IAM token fetch fails. This deploys a tiny
MetalLB-fronted HAProxy that prepends PROXY v2 (send-proxy-v2) to
dsp-portal-nginx-tls:443 - exactly DAP's contract. No cluster: apply +
kubectl are patched.
"""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

from sddc.cli import cli


def _run(args):
    return CliRunner().invoke(cli, args)


@patch("sddc.commands.k8s.deploy_core._kc", return_value="/tmp/kc")
@patch("sddc.commands.k8s.deploy_core.kubectl_cmd", return_value=(True, "", ""))
@patch("sddc.commands.k8s.deploy_core.apply_stdin", return_value=(True, "", ""))
def test_dap_staging_applies_proxy_protocol_front(m_apply, m_kubectl, m_kc) -> None:
    r = _run(["k8s", "--cluster", "dap-staging", "deploy-portal-proxy"])
    assert r.exit_code == 0, r.output + str(r.exception or "")
    assert m_apply.called
    manifest = m_apply.call_args[0][0]
    # the whole point: PROXY v2 to portal-nginx:443
    assert "send-proxy-v2" in manifest
    assert "dsp-portal-nginx-tls.dapp.svc.cluster.local:443" in manifest
    assert "mode tcp" in manifest  # TLS passthrough; portal-nginx terminates
    assert "namespace: dapp" in manifest
    # reserved MetalLB portal IP from cluster-config (dap-staging)
    assert 'metallb.universe.tf/loadBalancerIPs: "10.10.1.82"' in manifest
    assert "type: LoadBalancer" in manifest
    assert "port: 443" in manifest and "targetPort: 8443" in manifest


@patch("sddc.commands.k8s.deploy_core._kc", return_value="/tmp/kc")
@patch("sddc.commands.k8s.deploy_core.apply_stdin", return_value=(True, "", ""))
def test_refuses_default_live_cluster(m_apply, m_kc) -> None:
    """Must never touch the default/live cluster - dap-cluster only."""
    r = _run(["k8s", "deploy-portal-proxy"])  # no --cluster → default
    assert r.exit_code != 0
    assert "dap-cluster only" in (r.output + str(r.exception or ""))
    assert not m_apply.called
