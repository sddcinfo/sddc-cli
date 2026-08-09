"""deploy-stack: ArgoCD on lab-current, always-run Helm on non-default."""

from unittest.mock import patch

from click.testing import CliRunner

from sddc.cli import cli


def _run(args):
    return CliRunner().invoke(cli, args)


@patch("sddc.commands.monitoring.deploy_stack.wait_for_pods_ready", return_value=True)
@patch("sddc.commands.monitoring.deploy_stack.helm_cmd", return_value=(True, "", ""))
@patch("sddc.commands.monitoring.deploy_stack.repo_update", return_value=(True, "", ""))
@patch("sddc.commands.monitoring.deploy_stack.repo_add", return_value=(True, "", ""))
@patch("sddc.commands.monitoring.deploy_stack.ensure_monitoring_ns")
@patch("sddc.commands.monitoring.deploy_stack.apply_stdin", return_value=(True, "", ""))
class TestDeployStack:
    def test_lab_current_uses_argocd_not_helm(self, m_apply, m_ns, m_radd, m_rupd, m_helm, m_wait):
        with patch("sddc.commands.monitoring.deploy_stack.get_credential", return_value="pw"):
            r = _run(["monitoring", "deploy-stack"])
        assert r.exit_code == 0, r.output
        assert m_apply.called  # ArgoCD Application applied
        assert not m_helm.called  # never direct-Helm the live cluster

    def test_dap_staging_always_runs_helm_upgrade(self, m_apply, m_ns, m_radd, m_rupd, m_helm, m_wait):
        with patch("sddc.commands.monitoring.deploy_stack.release_exists", return_value=True):
            r = _run(["monitoring", "--cluster", "dap-staging", "deploy-stack"])
        assert r.exit_code == 0, r.output
        # release_exists True must NOT skip Helm - reconciliation always runs.
        assert m_helm.called
        argv = m_helm.call_args[0][0]
        assert argv[:2] == ["upgrade", "--install"]
        assert "--version" in argv and "65.8.1" in argv
        assert m_helm.call_args.kwargs.get("kubeconfig")  # isolated kubeconfig

    def test_dap_staging_helm_runs_when_release_absent(self, m_apply, m_ns, m_radd, m_rupd, m_helm, m_wait):
        with patch("sddc.commands.monitoring.deploy_stack.release_exists", return_value=False):
            r = _run(["monitoring", "--cluster", "dap-staging", "deploy-stack"])
        assert r.exit_code == 0, r.output
        assert m_helm.called
