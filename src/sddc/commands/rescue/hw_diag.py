"""Hardware diagnostics and stress test commands."""

import click

from sddc.context import pass_context, run_on_nodes_ssh
from sddc.ssh import get_provisioning_server, run_ssh


@click.command()
@pass_context
def hw_check(nctx):
    """Run comprehensive hardware diagnostics on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        command = f"curl -sfL http://{get_provisioning_server()}/rescue-scripts/hw-check.sh | sh"
        click.echo(f"[{node.hostname}] Running hardware diagnostics on {node.os_ip}...")
        success, stdout, stderr = run_ssh(node.os_ip, command)

        if success:
            return {"node": node.hostname, "success": True, "data": {"output": stdout.strip()}}
        else:
            return {"node": node.hostname, "success": False, "error": f"Hardware check failed: {stderr.strip()}"}

    run_on_nodes_ssh(nctx, _op, label="hw-check")


@click.command()
@click.option("--duration", default=60, type=int, help="Duration of each stress test in seconds.")
@click.option("--memory-mb", default=256, type=int, help="Memory to test with memtester in MB.")
@click.option("--skip-memory", is_flag=True, help="Skip memtester.")
@click.option("--skip-cpu", is_flag=True, help="Skip CPU stress test.")
@click.option("--skip-io", is_flag=True, help="Skip fio I/O stress test.")
@pass_context
def hw_stress(nctx, duration, memory_mb, skip_memory, skip_cpu, skip_io):
    """Run hardware stress tests on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        tests_run = []
        tests_passed = []
        tests_failed = []
        full_output = []

        if not skip_memory:
            click.echo(f"[{node.hostname}] Running memtester ({memory_mb}MB, 1 iteration)...")
            cmd = f"memtester {memory_mb}M 1 2>&1"
            success, stdout, stderr = run_ssh(node.os_ip, cmd)
            tests_run.append("memtester")
            if success and "Done" in stdout:
                tests_passed.append("memtester")
                full_output.append(f"=== memtester: PASS ({memory_mb}MB) ===")
            else:
                tests_failed.append("memtester")
                full_output.append(f"=== memtester: FAIL ===\n{stdout.strip()}")

        if not skip_cpu:
            click.echo(f"[{node.hostname}] Running stress-ng CPU test ({duration}s)...")
            nproc_ok, nproc_out, _ = run_ssh(node.os_ip, "nproc")
            cores = nproc_out.strip() if nproc_ok else "2"
            cmd = f"stress-ng --cpu {cores} --cpu-method all --metrics-brief --timeout {duration}s 2>&1"
            success, stdout, stderr = run_ssh(node.os_ip, cmd)
            tests_run.append("stress-ng-cpu")
            if success:
                tests_passed.append("stress-ng-cpu")
                full_output.append(f"=== stress-ng CPU: PASS ({duration}s, {cores} workers) ===")
                for line in stdout.strip().splitlines():
                    if "bogo" in line.lower() or "metric" in line.lower() or "stress-ng" in line:
                        full_output.append(f"  {line.strip()}")
            else:
                tests_failed.append("stress-ng-cpu")
                full_output.append(f"=== stress-ng CPU: FAIL ===\n{stdout.strip()[-500:]}")

        if not skip_io:
            click.echo(f"[{node.hostname}] Running fio I/O stress test ({duration}s)...")
            cmd = (
                f"fio --name=hw-stress-test --rw=randrw --bs=4k --size=256M "
                f"--numjobs=4 --time_based --runtime={duration} --group_reporting "
                f"--directory=/tmp --output-format=normal 2>&1"
            )
            success, stdout, stderr = run_ssh(node.os_ip, cmd)
            tests_run.append("fio-io")
            if success:
                tests_passed.append("fio-io")
                full_output.append(f"=== fio I/O: PASS ({duration}s) ===")
                for line in stdout.strip().splitlines():
                    if any(kw in line.lower() for kw in ["read:", "write:", "iops", "bw=", "err="]):
                        full_output.append(f"  {line.strip()}")
            else:
                tests_failed.append("fio-io")
                full_output.append(f"=== fio I/O: FAIL ===\n{stdout.strip()[-500:]}")

        if not skip_memory or not skip_cpu:
            click.echo(f"[{node.hostname}] Checking for post-stress ECC errors...")
            cmd = (
                "echo '=== Post-stress ECC check ==='; "
                "if [ -d /sys/devices/system/edac/mc ]; then "
                "  for mc in /sys/devices/system/edac/mc/mc*; do "
                "    ce=$(cat $mc/ce_count 2>/dev/null); "
                "    ue=$(cat $mc/ue_count 2>/dev/null); "
                '    echo "  $(basename $mc): CE=$ce UE=$ue"; '
                "  done; "
                "else echo '  EDAC not available'; fi; "
                "dmesg | grep -i 'ecc\\|mce\\|hardware error' | tail -5 || true"
            )
            success, stdout, _ = run_ssh(node.os_ip, cmd)
            if success:
                full_output.append(stdout.strip())

        overall_pass = len(tests_failed) == 0
        summary = f"Tests run: {len(tests_run)}, Passed: {len(tests_passed)}, Failed: {len(tests_failed)}"

        return {
            "node": node.hostname,
            "success": overall_pass,
            "data": {
                "summary": summary,
                "tests_passed": tests_passed,
                "tests_failed": tests_failed,
                "output": "\n".join(full_output),
            },
        }

    run_on_nodes_ssh(nctx, _op, label="hw-stress")
