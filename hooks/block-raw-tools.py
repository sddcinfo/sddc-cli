#!/usr/bin/env python3
"""Claude Code pre-tool-use hook: Block direct usage of raw infrastructure tools.

Forces usage of sddc CLI instead of raw ipmitool, curl to BMC APIs, bare SSH
to node IPs, bare efibootmgr, sgdisk, direct GRUB config edits, and python -c
imports from sddc internals.

Reads the tool input from stdin (JSON) and exits with code 2 to block,
or code 0 to allow.
"""

import json
import re
import sys

BLOCKED_PATTERNS = {
    r"\bipmitool\b": {
        "message": (
            "BLOCKED: Do not use ipmitool directly. Use the sddc CLI instead.\n"
            "\n"
            "Common equivalents:\n"
            "  sddc -n <node> power status|on|off|cycle|reset\n"
            "  sddc -n <node> boot get\n"
            "  sddc -n <node> boot set-next pxe|hdd\n"
            "  sddc -n <node> sol connect\n"
            "  sddc --all power status   (target all nodes)\n"
            "\n"
            "Use --all to target all nodes, or -n <node> for specific nodes.\n"
            "Node names: console-node1, console-node2, console-node3, console-node4"
        ),
    },
    r"curl\s.*(/redfish/|:8443)": {
        "message": (
            "BLOCKED: Do not curl Redfish/BMC APIs directly. Use sddc CLI.\n"
            "\n"
            "  sddc -n <node> raw redfish <path>   (raw Redfish query)\n"
            "  sddc -n <node> incusos status       (Incus OS API check)\n"
            "  sddc -n <node> inventory all         (full inventory)"
        ),
    },
    r"^\s*ssh\s+.*\b10\.10\.[12]\.\d+\b": {
        "message": (
            "BLOCKED: Do not SSH to nodes directly. Use sddc CLI.\n"
            "\n"
            '  sddc -n <node> rescue ssh "<command>"\n'
            "  sddc -n <node> rescue boot   (boot into rescue)\n"
        ),
    },
    r"^\s*efibootmgr\b": {
        "message": (
            "BLOCKED: Do not run efibootmgr directly. Use sddc CLI.\n"
            "\n"
            "  sddc -n <node> rescue efi-boot-pxe   (set PXE boot)\n"
            "  sddc -n <node> rescue efi-boot-disk  (set disk boot)\n"
        ),
    },
    r"^\s*(sgdisk|sfdisk)\b": {
        "message": (
            "BLOCKED: Do not run sgdisk/sfdisk directly. Use sddc CLI.\n"
            "\n"
            "  sddc -n <node> rescue wipe-disks --confirm\n"
        ),
    },
    r"sudo\s+tee\s+.*/grub/grub\.cfg|sudo\s+tee\s+.*/tftpboot/grub\.cfg": {
        "message": (
            "BLOCKED: Do not edit GRUB config directly. Use sddc CLI.\n"
            "\n"
            "  sddc -n <node> rescue set-grub-mode rescue|local\n"
        ),
    },
    r"python3?\s+-c\s+.*\bfrom\s+sddc\b": {
        "message": ("BLOCKED: Do not import sddc internals via python -c. Use sddc CLI commands.\n"),
    },
}


def check_command(command: str) -> tuple[bool, str]:
    """Check if a command should be blocked. Returns (blocked, message)."""
    # ALLOWLIST: sddc CLI commands pass raw tool names inside their arguments.
    # e.g., `sddc -n node1 rescue ssh "efibootmgr -v"` contains "efibootmgr"
    # but is the correct way to run it. Allow all sddc-routed commands.
    if re.match(r"^\s*sddc\b", command):
        return False, ""

    # Also allow development tools
    if re.match(r"^\s*(pip|pytest|ansible-playbook|cd|ls|cat|grep|head|tail)\b", command):
        return False, ""

    for pattern, info in BLOCKED_PATTERNS.items():
        if re.search(pattern, command):
            return True, info["message"]
    return False, ""


def main():
    try:
        hook_input = json.load(sys.stdin)
    except json.JSONDecodeError, EOFError:
        sys.exit(0)  # Allow if can't parse

    tool_name = hook_input.get("tool_name", "")
    tool_input = hook_input.get("tool_input", {})

    # Only check Bash tool calls
    if tool_name != "Bash":
        sys.exit(0)

    command = tool_input.get("command", "")
    if not command:
        sys.exit(0)

    blocked, message = check_command(command)
    if blocked:
        # Exit code 2 = block with message shown to the AI
        print(message, file=sys.stderr)
        sys.exit(2)

    # Exit code 0 = allow
    sys.exit(0)


if __name__ == "__main__":
    main()
