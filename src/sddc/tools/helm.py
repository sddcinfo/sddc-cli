"""Helm CLI wrapper."""

import json
import os
import shutil
import subprocess

HELM_PATH = shutil.which("helm") or "/usr/local/bin/helm"


def _env_for(kubeconfig):
    """Subprocess env with KUBECONFIG overridden (None → ambient)."""
    if not kubeconfig:
        return None
    return {**os.environ, "KUBECONFIG": str(kubeconfig)}


def helm_cmd(args, timeout=300, kubeconfig=None):
    """Run a helm command and return (success, stdout, stderr).

    Args:
        args: List of arguments to helm.
        timeout: Command timeout in seconds.
        kubeconfig: Optional path to a kubeconfig for per-cluster
            targeting; None uses the ambient KUBECONFIG/~/.kube/config.

    Returns:
        (success, stdout, stderr)
    """
    cmd = [HELM_PATH] + args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=_env_for(kubeconfig))
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"helm timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", f"helm not found at {HELM_PATH}"
    except Exception as e:
        return False, "", str(e)


def repo_add(name, url):
    """Add a Helm chart repository."""
    return helm_cmd(["repo", "add", name, url], timeout=30)


def repo_update():
    """Update Helm chart repositories."""
    return helm_cmd(["repo", "update"], timeout=60)


def install(release, chart, namespace, values=None, set_values=None, create_namespace=False, timeout=300):
    """Install a Helm chart.

    Args:
        release: Release name.
        chart: Chart reference (repo/chart).
        namespace: Target namespace.
        values: Optional path to values file.
        set_values: Optional dict of --set key=value pairs.
        create_namespace: Create namespace if it doesn't exist.
        timeout: Command timeout in seconds.
    """
    args = ["install", release, chart, "--namespace", namespace]
    if create_namespace:
        args.append("--create-namespace")
    if values:
        args += ["--values", str(values)]
    if set_values:
        for key, value in set_values.items():
            args += ["--set", f"{key}={value}"]
    return helm_cmd(args, timeout=timeout)


def upgrade(release, chart, namespace, values=None, set_values=None, install=True, timeout=300):
    """Upgrade (or install) a Helm release.

    Args:
        release: Release name.
        chart: Chart reference.
        namespace: Target namespace.
        values: Optional path to values file.
        set_values: Optional dict of --set key=value pairs.
        install: Also install if not present (--install flag).
        timeout: Command timeout in seconds.
    """
    args = ["upgrade", release, chart, "--namespace", namespace]
    if install:
        args.append("--install")
    if values:
        args += ["--values", str(values)]
    if set_values:
        for key, value in set_values.items():
            args += ["--set", f"{key}={value}"]
    return helm_cmd(args, timeout=timeout)


def list_releases(namespace=None, output="json", kubeconfig=None):
    """List Helm releases."""
    args = ["list", "-o", output]
    if namespace:
        args += ["-n", namespace]
    else:
        args += ["-A"]
    ok, stdout, stderr = helm_cmd(args, timeout=10, kubeconfig=kubeconfig)
    if ok and stdout.strip() and output == "json":
        try:
            return ok, json.loads(stdout), stderr
        except json.JSONDecodeError:
            pass
    return ok, stdout, stderr


def release_exists(release, namespace, kubeconfig=None):
    """Check if a Helm release exists in a namespace."""
    ok, data, _ = list_releases(namespace=namespace, kubeconfig=kubeconfig)
    if ok and isinstance(data, list):
        return any(r.get("name") == release for r in data)
    return False


def uninstall(release, namespace, timeout=120):
    """Uninstall a Helm release."""
    return helm_cmd(["uninstall", release, "--namespace", namespace], timeout=timeout)
