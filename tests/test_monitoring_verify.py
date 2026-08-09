"""verify: evidence-based gate via the apiserver proxy (no in-pod tooling)."""

from unittest.mock import patch

from click.testing import CliRunner

from sddc.cli import cli

_RULES = {
    "data": {
        "groups": [
            {"name": n}
            for n in (
                "sddc-node",
                "sddc-redfish",
                "sddc-linstor-drbd",
                "sddc-blackbox-slo",
                "sddc-k8s-control",
            )
        ]
    }
}


def _proxy(up: bool):
    targets = {
        "data": {
            "activeTargets": [
                {"health": "up", "labels": {"job": "node-exporter", "instance": "a"}},
                {
                    "health": "up" if up else "down",
                    "labels": {"job": "redfish-exporter", "instance": "b"},
                },
            ]
        }
    }

    def _impl(svc, port, subpath, kc=None, timeout=30):
        if "targets" in subpath:
            return True, targets, "raw"
        if "rules" in subpath:
            return True, _RULES, "raw"
        return True, {"database": "ok"}, "raw"

    return _impl


def test_verify_passes_when_all_targets_up():
    with (
        patch("sddc.commands.monitoring.verify.proxy_get", side_effect=_proxy(True)),
        patch("sddc.commands.monitoring.verify.kubectl_cmd", return_value=(True, "ok", "")),
    ):
        r = CliRunner().invoke(cli, ["monitoring", "--cluster", "dap-staging", "verify"])
    assert r.exit_code == 0, r.output
    assert "verify PASSED" in r.output


def test_verify_fails_with_evidence_when_target_down():
    with (
        patch("sddc.commands.monitoring.verify.proxy_get", side_effect=_proxy(False)),
        patch("sddc.commands.monitoring.verify.kubectl_cmd", return_value=(True, "ok", "")),
    ):
        r = CliRunner().invoke(cli, ["monitoring", "--cluster", "dap-staging", "verify"])
    assert r.exit_code != 0
    assert "target down: redfish-exporter/b" in r.output


def test_verify_uses_proxy_not_exec():
    """The gate must never depend on curl/wget inside vendor images."""
    import inspect

    from sddc.commands.monitoring import verify as vmod

    src = inspect.getsource(vmod)
    assert "exec" not in src  # no `kubectl exec` into Prometheus/Grafana
    assert "proxy_get" in src
