"""Deterministic system-prompt builder for the local-Qwen authoring loop.

The vLLM prefix cache (`--enable-prefix-caching`) reuses KV state when
the leading bytes of a request match across calls. So §A-§C MUST be
byte-identical across iterations of the same draft session - no
timestamps, no random IDs, no shuffled lists.

Layout:
    [§A] cloudify_dsl_1_3 quick reference (~2k tok, SHA-pinned snippet)
    [§B] sddc node-type catalog (~2k tok, generated from blueprints/types/)
    [§C] 3 worked few-shot pairs (~2k tok, hand-curated, deterministic order)

The user message tail (§D facts, §E intent, §F output contract) varies
per call. Repair iterations only mutate the tail.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import yaml  # type: ignore[import-untyped]

# blueprints/ is a bundled CLI asset at the repo root.
REPO_ROOT = Path(__file__).resolve().parents[3]
TYPES_ROOT = REPO_ROOT / "blueprints" / "types" / "sddc" / "1.0.0"
EXAMPLES_ROOT = Path(__file__).resolve().parent / "examples"


_DSL_REFERENCE = """\
TOSCA / cloudify_dsl_1_3 - minimum useful subset

Top-level keys (in this order, all optional except tosca_definitions_version):
  tosca_definitions_version: cloudify_dsl_1_3
  description: |
    free text
  imports:
    - <relative path>
  inputs:               # optional - declared on topology_template, not top-level
  outputs:              # optional - declared on topology_template
  node_types:
  relationship_types:
  data_types:
  topology_template:
    inputs:
      <name>: { type: string|integer|boolean|float|list, default: <val> }
    node_templates:
      <name>:
        type: <node_type>
        properties:
          <key>: <literal-or-intrinsic>
        requirements:
          - <name>: <node_template_name>           # short form
          - <name>:                                # long form
              node: <node_template_name>
              relationship: <relationship_type>
        relationships:                             # alternative shape
          - type: <relationship_type>
            target: <node_template_name>
        interfaces:
          Standard:
            create:    { implementation: <plugin-name.op> }
    outputs:
      <name>: { value: <literal-or-intrinsic> }

Intrinsic functions (use ONLY these; engine rejects others):
  { get_input: <input_name> }
  { get_attribute: [<node_template>|SELF|HOST, <path>...] }
  { get_property:  [<node_template>|SELF|HOST, <path>...] }
  { concat: [<a>, <b>, ...] }
  { merge:  [<a>, <b>, ...] }

Implementation strings: LOGICAL plugin names ONLY.
  GOOD:  implementation: sddc-hardware.supermicro.configure
  BAD:   implementation: python:my.module:func
  BAD:   implementation: scripts/install.sh
"""


def _load_node_type_catalog() -> str:
    """Render every sddc.nodes.* type as a one-line summary (deterministic order)."""
    out: list[str] = []
    for ypath in sorted(TYPES_ROOT.glob("*.yaml")):
        if ypath.name == "_imports.yaml":
            continue
        with ypath.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        for kind in ("node_types", "relationship_types", "data_types"):
            for tname in sorted((data.get(kind) or {}).keys()):
                tbody = data[kind][tname] or {}
                desc = (tbody.get("description") or "").splitlines()
                first_line = desc[0].strip() if desc else ""
                derived = tbody.get("derived_from", "") or ""
                out.append(f"  {tname}  [{kind[:-1]}{f', derived_from: {derived}' if derived else ''}] {first_line}")
    return "sddc node-type catalog (logical names you may reference):\n" + "\n".join(out)


def _load_few_shots(intent: str | None = None, *, max_examples: int = 3) -> str:
    """Pick top-N exemplars from blueprint/examples/manifest.yaml. Tag-overlap
    rank when intent is given; deterministic lex order otherwise.
    """
    manifest_path = EXAMPLES_ROOT / "manifest.yaml"
    if not manifest_path.exists():
        return "few-shot examples: (none yet - corpus seeded over time)"
    manifest = yaml.safe_load(manifest_path.read_text()) or []
    if not manifest:
        return "few-shot examples: (corpus empty)"
    if intent:
        intent_tokens = {t for t in intent.lower().split() if len(t) > 2}
        ranked = sorted(
            manifest,
            key=lambda e: (
                -len(intent_tokens & set(e.get("tags") or [])),
                e.get("file", ""),
            ),
        )
    else:
        ranked = sorted(manifest, key=lambda e: e.get("file", ""))
    parts: list[str] = []
    for entry in ranked[:max_examples]:
        fp = EXAMPLES_ROOT / entry["file"]
        if not fp.exists():
            continue
        body = fp.read_text().rstrip()
        intent_str = entry.get("intent", "")
        parts.append(f"# example: {intent_str}\n{body}\n")
    return "few-shot examples:\n\n" + "\n---\n".join(parts) if parts else "few-shot examples: (none)"


def build_system_prompt(intent: str | None = None) -> str:
    """Build the deterministic system message.

    For repair iterations within a session, pass the SAME intent so §C
    selection is identical and the prefix cache hits.
    """
    sections = [
        "You are a TOSCA blueprint generator targeting Cloudify DSL 1.3 via the in-house sddc engine.",
        "",
        "[§A] " + _DSL_REFERENCE,
        "",
        "[§B] " + _load_node_type_catalog(),
        "",
        "[§C] " + _load_few_shots(intent),
        "",
        "Output contract:",
        "  - First line MUST be: tosca_definitions_version: cloudify_dsl_1_3",
        "  - YAML only. NO markdown fences, NO prose.",
        "  - Use ONLY node types listed in §B or standard tosca.nodes.* / cloudify.relationships.*.",
        "  - implementation: strings are logical plugin names only.",
        "  - If §B is insufficient, return a YAML comment '# insufficient catalog: ...' and stop.",
    ]
    return "\n".join(sections)


def build_user_prompt(intent: str, facts_json: str = "") -> str:
    return (
        f"Cluster facts (read-only snapshot):\n{facts_json or '(none)'}\n\n"
        f"User intent:\n{intent}\n\n"
        f"Produce the blueprint."
    )


def build_repair_prompt(prev_yaml: str, errors_block: str, intent: str) -> str:
    return (
        f"The previous candidate failed `sddc blueprint validate`.\n\n"
        f"Previous YAML:\n```\n{prev_yaml}\n```\n\n"
        f"Validate errors:\n{errors_block}\n\n"
        f"Original intent:\n{intent}\n\n"
        f"Produce a corrected blueprint. Same output contract. Change ONLY what is necessary to fix the listed errors."
    )


def system_prompt_digest(intent: str | None = None) -> str:
    """SHA-256 of the full system prompt - useful for cache-hit verification."""
    return hashlib.sha256(build_system_prompt(intent).encode("utf-8")).hexdigest()
