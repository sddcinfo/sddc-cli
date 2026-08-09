"""deploy orchestrator: step order, rules-last, global reconcile last."""

from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from sddc.cli import cli


def test_deploy_step_order_and_rules_last():
    calls: list[list[str]] = []

    def fake_run(argv, timeout=None):
        calls.append(argv[1:])  # drop the sddc binary
        return MagicMock(returncode=0)

    with patch("sddc.tools.steps.subprocess.run", side_effect=fake_run):
        r = CliRunner().invoke(cli, ["monitoring", "--cluster", "dap-staging", "deploy", "--skip-node-exporters"])
    assert r.exit_code == 0, r.output

    leaves = [c[-1] for c in calls]
    # node-exporters skipped
    assert "install-node-exporters" not in leaves
    # etcd-pki MUST precede deploy-stack: the stack mounts the
    # kube-etcd-client-certs secret into Prometheus, so it has to exist
    # first or the live Prometheus pod bricks (stuck Pending).
    assert leaves.index("etcd-pki") < leaves.index("deploy-stack")
    # readiness gate immediately after deploy-stack, before any exporter
    assert leaves.index("wait-stack-ready") == leaves.index("deploy-stack") + 1
    assert leaves.index("etcd-pki") < leaves.index("deploy-exporters-builtin")
    # rules run LAST among deploy-* (after every exporter exists)
    rules_i = leaves.index("deploy-rules")
    for exp in ("deploy-redfish", "deploy-incus", "deploy-snmp", "deploy-blackbox", "deploy-exporters-builtin"):
        assert leaves.index(exp) < rules_i
    # global Grafana reconcile is the very last step, with NO --cluster
    assert leaves[-1] == "reconcile-global-grafana"
    assert "--cluster" not in calls[-1]
    # mtls-pki first, cluster-independent
    assert leaves[0] == "mtls-pki"
    assert "--cluster" not in calls[0]
    # exporter steps carry the cluster scope
    redfish_call = calls[leaves.index("deploy-redfish")]
    assert "--cluster" in redfish_call and "dap-staging" in redfish_call
