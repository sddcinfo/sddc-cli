"""sddc aidp - AI Data Platform lifecycle (amd-gaming x86 production box).

Public surface:
    sddc aidp up [--no-gpu] [--boot]  - scale the CPU tier to 1, then resume the GPU tier
    sddc aidp down                    - pause the GPU tier + scale everything to 0 (maintenance)
    sddc aidp gpu pause|resume        - park/restore the GPU tier behind the box GPU broker
    sddc aidp host install            - idempotent host setup (scratch dirs, NAS automount, units)
    sddc aidp doctor                  - health + replicas-vs-marker coherence table
    sddc aidp probe --host <ip>       - reach the box (ssh 22 + UI 9443) from any machine
    sddc aidp token                   - print the aidp-ui-token Secret value

The GB10 runs the same chart DORMANT and time-shares its one GPU via
`sddc k3s mode aidp`; this group is the always-on amd-gaming lifecycle.
"""

from __future__ import annotations

# Command submodules - imported for the side-effect of attaching @aidp.command()
# subcommands to the group.
from sddc.commands.aidp import (  # noqa: F401
    doctor,
    down,
    gpu,
    host,
    probe,
    token,
    up,
)
from sddc.commands.aidp._group import aidp

__all__ = ["aidp"]
