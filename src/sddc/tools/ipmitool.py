"""ipmitool wrapper for SOL and raw IPMI commands.

The BMC password is passed via the ``IPMI_PASSWORD`` env var with the
``-E`` flag, NOT via ``-P <password>`` on the command line. The latter
exposes the password in ``/proc/<pid>/cmdline`` to any other UID that
can read /proc; ``-E`` reads from the process environment instead.
The env-var-on-the-process is not visible to other UIDs (Linux exposes
``/proc/<pid>/environ`` only to the same UID or root).
"""

import os
import shutil
import subprocess

IPMITOOL_PATH = shutil.which("ipmitool") or "/usr/bin/ipmitool"


def _base_args(ip, user):
    """Build the common ipmitool arguments. Password is fed via env."""
    return [
        IPMITOOL_PATH,
        "-I",
        "lanplus",
        "-H",
        ip,
        "-U",
        user,
        "-E",
    ]


def _env_with_password(password):
    """Return a copy of the current env with IPMI_PASSWORD set, so the
    password is passed in via the process env (not argv).
    """
    env = os.environ.copy()
    env["IPMI_PASSWORD"] = password
    return env


def sol_deactivate(ip, user, password):
    """Deactivate any existing SOL session. Errors are ignored."""
    cmd = _base_args(ip, user) + ["sol", "deactivate"]
    try:
        subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            env=_env_with_password(password),
        )
    except Exception:
        pass


def sol_activate_exec(ip, user, password):
    """Replace the current process with ipmitool sol activate.

    Uses os.execvpe() so the BMC password lands in the new process's
    environ (not argv). Does not return.
    """
    sol_deactivate(ip, user, password)
    args = _base_args(ip, user) + ["sol", "activate"]
    os.execvpe(args[0], args, _env_with_password(password))


def sol_capture(ip, user, password, output_file, duration=None, stream=False):
    """Capture SOL output to a file using the 'script' command for pseudo-TTY.

    Args:
        ip: BMC IP
        user: IPMI username
        password: IPMI password
        output_file: File path to write captured output
        duration: Capture duration in seconds (None = until interrupted)
        stream: If True, also stream output to stdout in real-time

    Returns:
        (success, message)
    """
    sol_deactivate(ip, user, password)
    ipmitool_args = _base_args(ip, user) + ["sol", "activate"]
    ipmitool_cmd = " ".join(ipmitool_args)

    if stream:
        script_cmd = ["script", "-c", ipmitool_cmd, output_file]
    else:
        script_cmd = ["script", "-q", "-c", ipmitool_cmd, output_file]

    env = _env_with_password(password)
    try:
        if stream:
            proc = subprocess.Popen(script_cmd, env=env)
        else:
            proc = subprocess.Popen(
                script_cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        try:
            if duration:
                proc.wait(timeout=duration)
            else:
                proc.wait()
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            return True, f"SOL capture completed ({duration}s) to {output_file}"

        return True, f"SOL output captured to {output_file}"
    except KeyboardInterrupt:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            pass
        return True, f"SOL capture interrupted, output in {output_file}"
    except Exception as e:
        return False, f"SOL capture error: {e}"
    finally:
        sol_deactivate(ip, user, password)


def run_raw(ip, user, password, command):
    """Run a raw ipmitool command.

    Args:
        ip: BMC IP
        user: IPMI username
        password: IPMI password
        command: ipmitool command string (e.g. "chassis status")

    Returns:
        (success, stdout, stderr)
    """
    cmd = _base_args(ip, user) + command.split()
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            env=_env_with_password(password),
        )
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", "Command timed out"
    except Exception as e:
        return False, "", str(e)
