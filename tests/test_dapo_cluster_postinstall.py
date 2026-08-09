"""Tests for the codified post-install cluster fixes.

Mocks kubectl_cmd so no cluster is touched. Locks in the load-bearing
behaviour:

- ``dns-zone add`` is idempotent (no-op when the same block already
  exists) and refuses to patch an empty Corefile (a corrupted state
  observed in production on 2026-05-21 - see module docstring).
- Updating an existing zone replaces the block in place rather than
  appending a second one.
- ``ingress-body-size set`` short-circuits when the annotation already
  matches and refuses obviously-bad size values.
"""

from __future__ import annotations

from unittest.mock import patch

import sddc.cli  # noqa: F401
from sddc.commands.dapo.cluster_postinstall import (
    _find_zone_in_corefile,
    _zone_block,
)


def test_zone_block_has_expected_shape():
    block = _zone_block("example.com", "192.168.1.1")
    assert "example.com:53 {" in block
    assert "forward . 192.168.1.1" in block
    assert "errors" in block
    assert "reload" in block


def test_find_zone_returns_none_when_absent():
    corefile = ".:53 {\n  errors\n}\n"
    assert _find_zone_in_corefile(corefile, "example.com") is None


def test_find_zone_returns_offsets_when_present():
    corefile = ".:53 {\n  errors\n}\n\nexample.com:53 {\n    forward . 192.168.1.1\n}\n"
    rng = _find_zone_in_corefile(corefile, "example.com")
    assert rng is not None
    start, end = rng
    snippet = corefile[start:end]
    assert snippet.startswith("example.com:53 {")
    assert snippet.rstrip().endswith("}")


def test_find_zone_handles_nested_braces():
    """CoreDNS allows nested blocks (e.g. cache 30 { disable ... }); the
    brace-counter parse must not break out of the outer block early.
    """
    corefile = (
        "example.com:53 {\n    forward . 192.168.1.1\n    cache 30 {\n        disable success cluster.local\n    }\n}\n"
    )
    rng = _find_zone_in_corefile(corefile, "example.com")
    assert rng is not None
    snippet = corefile[slice(*rng)]
    # Must include the entire block, including the nested cache subblock.
    assert "disable success cluster.local" in snippet


def _fake_kubectl_factory(corefile: str, ingress_annotation: str = ""):
    """Builds a kubectl_cmd stand-in that responds to the queries the
    post-install module makes. Records writes so tests can assert.
    """
    state = {"corefile": corefile, "annotation": ingress_annotation, "apply_calls": []}

    def fake(args, timeout=120, input_data=None, kubeconfig=None):
        # Read the Corefile (only the jsonpath read, NOT the dry-run create).
        if (
            args[:2] == ["-n", "kube-system"]
            and "get" in args
            and any(a.startswith("jsonpath={.data.Corefile}") for a in args)
        ):
            return True, state["corefile"], ""
        # Dry-run create cm Corefile.
        if "create" in args and "cm" in args and "--dry-run=client" in args:
            # Pretend we built the manifest; just echo the input.
            from_file_arg = next(a for a in args if a.startswith("--from-file=Corefile="))
            path = from_file_arg.split("=", 2)[2]
            new_corefile = open(path).read()
            return True, f"FAKE-MANIFEST\nCOREFILE:\n{new_corefile}", ""
        if args[:1] == ["apply"] and input_data:
            marker = "COREFILE:\n"
            idx = input_data.find(marker)
            if idx >= 0:
                state["corefile"] = input_data[idx + len(marker) :]
            state["apply_calls"].append(input_data)
            return True, "configmap/coredns configured", ""
        # rollout restart
        if "rollout" in args and "restart" in args:
            return True, "deployment.apps/coredns restarted", ""
        if "ingress" in args and "get" in args:
            return True, state["annotation"], ""
        if "annotate" in args and "ingress" in args:
            # Parse "<annotation>=<value>" from argv
            for a in args:
                if a.startswith("nginx.ingress.kubernetes.io/proxy-body-size="):
                    state["annotation"] = a.split("=", 1)[1]
                    break
            return True, "ingress annotated", ""
        return False, "", f"fake kubectl: unhandled args {args}"

    return fake, state


def test_dns_zone_add_idempotent():
    base = (
        ".:53 {\n"
        "    forward . /etc/resolv.conf\n"
        "}\n\n"
        "example.com:53 {\n"
        "    errors\n"
        "    cache 30\n"
        "    forward . 192.168.1.1\n"
        "    reload\n"
        "}\n"
    )
    fake, state = _fake_kubectl_factory(base)
    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner()
        result = runner.invoke(
            cli, ["dapo", "dns-zone", "add", "example.com", "--upstream", "192.168.1.1", "--no-restart"]
        )
    assert result.exit_code == 0, result.output
    assert "no-op" in result.output
    assert len(state["apply_calls"]) == 0, "idempotent path must skip apply"


def test_dns_zone_add_updates_when_upstream_changes():
    base = ".:53 {\n}\n\nexample.com:53 {\n    errors\n    cache 30\n    forward . 10.0.0.1\n    reload\n}\n"
    fake, state = _fake_kubectl_factory(base)
    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner()
        result = runner.invoke(
            cli, ["dapo", "dns-zone", "add", "example.com", "--upstream", "192.168.1.1", "--no-restart"]
        )
    assert result.exit_code == 0, result.output
    assert "updating" in result.output
    # Apply path must have fired exactly once.
    assert len(state["apply_calls"]) == 1
    # And the resulting Corefile must mention the NEW upstream and only that.
    assert "forward . 192.168.1.1" in state["corefile"]
    assert "forward . 10.0.0.1" not in state["corefile"]


def test_dns_zone_add_refuses_empty_corefile():
    fake, _ = _fake_kubectl_factory("")
    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner(catch_exceptions=False)
        result = runner.invoke(cli, ["dapo", "dns-zone", "add", "example.com", "--upstream", "192.168.1.1"])
    # Expect non-zero exit (SddcError surfaces as exit code 1 via the
    # sddc.cli error-handling decorator).
    assert result.exit_code != 0
    assert "empty" in result.output.lower()


def test_ingress_body_size_idempotent_when_matches():
    fake, state = _fake_kubectl_factory("", ingress_annotation="200m")
    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dapo", "ingress-body-size", "set", "--size", "200m"])
    assert result.exit_code == 0, result.output
    assert "no-op" in result.output


def test_ingress_body_size_rejects_bad_value():
    fake, _ = _fake_kubectl_factory("", ingress_annotation="")
    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dapo", "ingress-body-size", "set", "--size", "huge"])
    assert result.exit_code != 0
    assert "not a valid nginx body-size" in result.output


def test_recover_portal_restarts_targets_in_order():
    calls: list[tuple] = []

    def fake(args, timeout=120, input_data=None, kubeconfig=None):
        calls.append(tuple(args))
        return True, "", ""

    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dapo", "recover-portal", "--timeout", "60"])
    assert result.exit_code == 0, result.output
    # 6 targets × (restart, status) = 12 kubectl invocations
    assert len(calls) == 12
    restart_calls = [c for c in calls if "restart" in c]
    targets = [(c[1], c[c.index("deployment") + 1]) for c in restart_calls]
    expected = [
        ("dapp", "dap-portal-haproxy"),
        ("dapp", "dsp-portal-nginx"),
        ("dapp", "dsp-iam-mgmt-svc"),
        ("dapp", "dsp-iam-session-svc"),
        ("dapo", "nginx-gw"),
        ("dapo", "fusion-nginx"),
    ]
    assert targets == expected


def test_recover_portal_dry_run_is_read_only():
    calls: list[tuple] = []

    def fake(args, timeout=120, input_data=None, kubeconfig=None):
        calls.append(tuple(args))
        return True, "", ""

    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dapo", "recover-portal", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert calls == []
    assert "would restart" in result.output


def test_ingress_body_size_applies_when_different():
    fake, state = _fake_kubectl_factory("", ingress_annotation="1m")
    with patch("sddc.commands.dapo.cluster_postinstall.kubectl_cmd", new=fake):
        from click.testing import CliRunner

        from sddc.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dapo", "ingress-body-size", "set", "--size", "200m"])
    assert result.exit_code == 0, result.output
    assert state["annotation"] == "200m"
