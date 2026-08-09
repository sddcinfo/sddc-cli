"""Output formatting for sddc - human-readable and JSON modes."""

import json
import sys

import click


class SddcError(click.ClickException):
    """CLI error that respects --json mode.

    When json_mode is True, formats the error as {"error": "..."} on stderr.
    Otherwise, prints "Error: ..." on stderr (standard Click behavior).
    """

    def __init__(self, message, json_mode=False):
        super().__init__(message)
        self.json_mode = json_mode

    def show(self, file=None):
        if self.json_mode:
            click.echo(json.dumps({"error": self.message}), err=True)
        else:
            click.echo(f"Error: {self.message}", err=True)


def format_json(data):
    """Format data as pretty-printed JSON."""
    return json.dumps(data, indent=2)


def print_result(data, json_mode=False, file=sys.stdout):
    """Print a result dict in human-readable or JSON format."""
    if json_mode:
        click.echo(format_json(data), file=file)
    else:
        click.echo(_format_human(data), file=file)


def print_error(message, json_mode=False):
    """Print an error message, respecting --json flag."""
    if json_mode:
        click.echo(format_json({"error": message}), err=True)
    else:
        click.echo(f"Error: {message}", err=True)


def print_node_header(node_name, json_mode=False):
    """Print a header line for multi-node output."""
    if not json_mode:
        click.echo(f"\n--- {node_name} ---")


def print_multi_node_results(results, json_mode=False):
    """Print results from a multi-node operation.

    Args:
        results: list of dicts with keys: node, success, data/error
        json_mode: output as JSON if True
    """
    if json_mode:
        click.echo(format_json(results))
        return

    for result in results:
        node = result.get("node", "unknown")
        click.echo(f"\n--- {node} ---")
        if result.get("success"):
            click.echo(_format_human(result.get("data", {})))
        else:
            click.echo(f"Error: {result.get('error', 'unknown error')}", err=True)


def _format_human(data):
    """Convert a data dict to human-readable text."""
    if not data:
        return "No data."

    if "Success" in data:
        return data["Success"].get("Message", "Success")

    # Sensor data (Thermal endpoint)
    if "Temperatures" in data or "Fans" in data:
        return _format_sensors(data)

    # System info (check before boot - system endpoint has both Boot and Model)
    if "Model" in data and "Manufacturer" in data:
        return _format_system_info(data)

    # Boot options (only when Boot is the primary data, not part of system info)
    if "Boot" in data and isinstance(data["Boot"], dict):
        return _format_boot(data)

    # Firmware inventory
    if "FirmwareInventory" in data:
        return _format_firmware(data)

    # Generic: pretty print key-value pairs
    return _format_generic(data)


def _format_sensors(data):
    lines = []
    for temp in data.get("Temperatures", []):
        name = temp.get("Name", "N/A")
        reading = temp.get("ReadingCelsius", "N/A")
        health = temp.get("Status", {}).get("Health", "N/A")
        lines.append(f"  Temp: {name}: {reading} C (Status: {health})")
    for fan in data.get("Fans", []):
        name = fan.get("FanName", fan.get("Name", "N/A"))
        reading = fan.get("Reading", "N/A")
        units = fan.get("ReadingUnits", "")
        health = fan.get("Status", {}).get("Health", "N/A")
        lines.append(f"  Fan: {name}: {reading} {units} (Status: {health})")
    return "\n".join(lines) if lines else "No sensor data."


def _format_boot(data):
    boot = data["Boot"]
    lines = ["Boot Options:"]
    lines.append(f"  Boot Source Override Enabled: {boot.get('BootSourceOverrideEnabled', 'N/A')}")
    lines.append(f"  Boot Source Override Target: {boot.get('BootSourceOverrideTarget', 'N/A')}")
    boot_order = boot.get("BootOrder", [])
    if boot_order:
        lines.append("  Boot Order:")
        for i, device in enumerate(boot_order):
            lines.append(f"    {i + 1}. {device}")
    return "\n".join(lines)


def _format_system_info(data):
    lines = [
        f"  Manufacturer: {data.get('Manufacturer', 'N/A')}",
        f"  Model: {data.get('Model', 'N/A')}",
        f"  Serial: {data.get('SerialNumber', 'N/A')}",
        f"  SKU: {data.get('SKU', 'N/A')}",
        f"  BIOS Version: {data.get('BiosVersion', 'N/A')}",
        f"  Power State: {data.get('PowerState', 'N/A')}",
        f"  UUID: {data.get('UUID', 'N/A')}",
    ]
    proc = data.get("ProcessorSummary", {})
    if proc:
        lines.append(f"  Processors: {proc.get('Count', 'N/A')} x {proc.get('Model', 'N/A')}")
    mem = data.get("MemorySummary", {})
    if mem:
        lines.append(f"  Total Memory: {mem.get('TotalSystemMemoryGiB', 'N/A')} GiB")
    return "\n".join(lines)


def _format_firmware(data):
    lines = []
    for fw in data.get("FirmwareInventory", []):
        name = fw.get("Name", fw.get("Id", "N/A"))
        version = fw.get("Version", "N/A")
        lines.append(f"  {name}: {version}")
    return "\n".join(lines) if lines else "No firmware information."


def _format_generic(data):
    """Format arbitrary dict as indented key-value lines."""
    lines = []
    for key, value in data.items():
        if key.startswith("@") or key.startswith("odata"):
            continue
        if isinstance(value, dict):
            lines.append(f"  {key}:")
            for k2, v2 in value.items():
                if not str(k2).startswith("@"):
                    lines.append(f"    {k2}: {v2}")
        elif isinstance(value, list):
            lines.append(f"  {key}: [{len(value)} items]")
        else:
            lines.append(f"  {key}: {value}")
    return "\n".join(lines) if lines else json.dumps(data, indent=2)


# ---------------------------------------------------------------------------
# Service command helpers (shared by cloudflare, mikrotik, truenas, etc.)
# ---------------------------------------------------------------------------


def get_json_mode(ctx) -> bool:
    """Check if --json was passed on the root CLI context."""
    root = ctx
    while root.parent:
        root = root.parent
    if root.obj and hasattr(root.obj, "json_mode"):
        return root.obj.json_mode
    return False


def service_output(data, json_mode):
    """Print data as JSON or formatted human-readable text."""
    if json_mode:
        click.echo(json.dumps(data, indent=2))
    else:
        print_human(data)


def print_human(data):
    """Print data dict/list/str as human-readable text."""
    if isinstance(data, str):
        click.echo(data)
        return
    if isinstance(data, list):
        for item in data:
            print_human(item)
            click.echo()
        return
    for key, value in data.items():
        if isinstance(value, list):
            click.echo(f"\n{key}:")
            if value and isinstance(value[0], dict):
                print_table(value)
            else:
                for item in value:
                    click.echo(f"  {item}")
        elif isinstance(value, dict):
            click.echo(f"\n{key}:")
            for k, v in value.items():
                click.echo(f"  {k}: {v}")
        else:
            click.echo(f"  {key}: {value}")


def print_table(rows):
    """Print a list of dicts as an aligned table."""
    if not rows:
        click.echo("  (none)")
        return
    headers = list(rows[0].keys())
    widths = {h: len(h) for h in headers}
    for row in rows:
        for h in headers:
            widths[h] = max(widths[h], len(str(row.get(h, ""))))

    header_line = "  ".join(h.ljust(widths[h]) for h in headers)
    click.echo(f"  {header_line}")
    click.echo(f"  {'  '.join('-' * widths[h] for h in headers)}")
    for row in rows:
        line = "  ".join(str(row.get(h, "")).ljust(widths[h]) for h in headers)
        click.echo(f"  {line}")


def run_service_command(ctx, get_client, fn, error_type=Exception):
    """Run a service command with standard error handling and output.

    Args:
        ctx: Click context
        get_client: callable returning a client instance
        fn: callable(client) -> dict
        error_type: exception class to catch and wrap as SddcError
    """
    jm = get_json_mode(ctx)
    try:
        client = get_client()
        data = fn(client)
        service_output(data, jm)
    except error_type as e:
        raise SddcError(str(e), json_mode=jm) from e
