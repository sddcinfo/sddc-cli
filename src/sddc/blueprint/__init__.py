"""sddc.blueprint - TOSCA/cloudify_dsl_1_3 engine for the sddcinfo
blueprint platform.

This package owns the in-house declarative runtime that DAP-style
blueprints execute against. Public modules:

    parser       - YAML → in-memory blueprint model with import merging
    validator    - three-gate validation (schema + semantic + catalog walk)
    engine       - DAG planner + idempotent install/uninstall workflow runner
    bindings     - logical plugin name → Python entrypoint resolver
    state        - per-deployment state at ~/.sddc/blueprint-state/<id>/
    catalog      - deterministic CSAR pack + cosign sign/verify
    qwen         - local Qwen 3.6 httpx client (no MCP) for authoring
    prompts      - deterministic system-prompt builder for Qwen
    loop         - iterate-on-error harness with hard limits
    plugins/     - Python entrypoints; import sddc.tools.* only

See the blueprint design plan (keen-riding-cherny.md) for the design.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
