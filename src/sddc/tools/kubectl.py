"""kubectl CLI wrapper."""

import json
import os
import shutil
import subprocess

KUBECTL_PATH = shutil.which("kubectl") or "/usr/local/bin/kubectl"


def _env_for(kubeconfig):
    """Subprocess env with KUBECONFIG overridden for a per-cluster file.

    None → inherit the ambient environment (the live/default cluster).
    """
    if not kubeconfig:
        return None
    return {**os.environ, "KUBECONFIG": str(kubeconfig)}


def kubectl_cmd(args, timeout=120, input_data=None, kubeconfig=None):
    """Run a kubectl command and return (success, stdout, stderr).

    Args:
        args: List of arguments to kubectl.
        timeout: Command timeout in seconds.
        input_data: Optional string data to pass to stdin.
        kubeconfig: Optional path to a kubeconfig (per-cluster targeting);
            None uses the ambient KUBECONFIG/~/.kube/config.

    Returns:
        (success, stdout, stderr)
    """
    cmd = [KUBECTL_PATH] + args
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_data,
            env=_env_for(kubeconfig),
        )
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"kubectl timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", f"kubectl not found at {KUBECTL_PATH}"
    except Exception as e:
        return False, "", str(e)


def kubectl_json(args, timeout=120):
    """Run kubectl with JSON output and parse the result."""
    ok, stdout, stderr = kubectl_cmd(args + ["-o", "json"], timeout=timeout)
    if ok and stdout.strip():
        try:
            return ok, json.loads(stdout), stderr
        except json.JSONDecodeError:
            return ok, stdout, stderr
    return ok, stdout, stderr


def apply_file(path, namespace=None, server_side=False, timeout=120, kubeconfig=None):
    """kubectl apply -f <path>."""
    args = ["apply", "-f", str(path)]
    if namespace:
        args += ["-n", namespace]
    if server_side:
        args.append("--server-side")
    return kubectl_cmd(args, timeout=timeout, kubeconfig=kubeconfig)


def apply_stdin(yaml_content, namespace=None, timeout=120, kubeconfig=None):
    """kubectl apply -f - with stdin data."""
    args = ["apply", "-f", "-"]
    if namespace:
        args += ["-n", namespace]
    return kubectl_cmd(args, timeout=timeout, input_data=yaml_content, kubeconfig=kubeconfig)


def apply_kustomize(url, server_side=True, timeout=180, kubeconfig=None):
    """kubectl apply -k <url>."""
    args = ["apply"]
    if server_side:
        args.append("--server-side")
    args += ["-k", url]
    return kubectl_cmd(args, timeout=timeout, kubeconfig=kubeconfig)


def get_pods(namespace=None, label=None, output="json", timeout=10, kubeconfig=None):
    """Get pods, optionally filtered by namespace and label."""
    args = ["get", "pods"]
    if namespace:
        args += ["-n", namespace]
    else:
        args += ["-A"]
    if label:
        args += ["-l", label]
    args += ["-o", output]
    return kubectl_cmd(args, timeout=timeout, kubeconfig=kubeconfig)


def get_nodes(output="json", timeout=10):
    """Get cluster nodes."""
    return kubectl_cmd(["get", "nodes", "-o", output], timeout=timeout)


def get_resource(resource, name=None, namespace=None, output="json", timeout=10):
    """Get any Kubernetes resource."""
    args = ["get", resource]
    if name:
        args.append(name)
    if namespace:
        args += ["-n", namespace]
    args += ["-o", output]
    return kubectl_cmd(args, timeout=timeout)


def create_namespace(name, timeout=10, kubeconfig=None):
    """Create a namespace (ignores already-exists errors)."""
    ok, stdout, stderr = kubectl_cmd(["create", "namespace", name], timeout=timeout, kubeconfig=kubeconfig)
    if not ok and "already exists" in stderr:
        return True, stdout, stderr
    return ok, stdout, stderr


def create_secret(name, namespace, from_files=None, timeout=10, kubeconfig=None):
    """Create a generic secret from files."""
    args = ["create", "secret", "generic", name, "-n", namespace]
    if from_files:
        for key, path in from_files.items():
            args.append(f"--from-file={key}={path}")
    return kubectl_cmd(args, timeout=timeout, kubeconfig=kubeconfig)


def rollout_restart(resource, namespace, timeout=30):
    """Restart a deployment/statefulset."""
    return kubectl_cmd(["rollout", "restart", resource, "-n", namespace], timeout=timeout)


def cluster_info(timeout=10, kubeconfig=None):
    """Get cluster info."""
    return kubectl_cmd(["cluster-info"], timeout=timeout, kubeconfig=kubeconfig)


def delete_resource(resource, name, namespace=None, timeout=30):
    """Delete a resource."""
    args = ["delete", resource, name]
    if namespace:
        args += ["-n", namespace]
    return kubectl_cmd(args, timeout=timeout)


def wait_for_pods_ready(namespace, timeout=300, interval=10, kubeconfig=None):
    """Wait for all pods in a namespace to be Running/Succeeded."""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        ok, stdout, stderr = get_pods(namespace=namespace, kubeconfig=kubeconfig)
        if ok and stdout:
            try:
                pods = json.loads(stdout) if isinstance(stdout, str) else stdout
                items = pods.get("items", [])
                if items and all(p.get("status", {}).get("phase") in ("Running", "Succeeded") for p in items):
                    return True
            except json.JSONDecodeError, AttributeError:
                pass
        time.sleep(interval)
    return False
