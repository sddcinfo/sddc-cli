"""Blueprint validator - three-gate, offline.

Gate 1: structural JSON-Schema check against a pinned cloudify_dsl_1_3
        schema fragment shipped under sddc/blueprint/data/dsl_schema.json.
Gate 2: semantic walk - every `type:` referenced by a node_template
        exists in the loaded type catalog; every `derived_from:` is
        resolvable; relationship targets exist; intrinsic-function
        argument shape is valid; topology graph is acyclic.
Gate 3: catalog walk - every interface `implementation:` string is a
        logical plugin name (no `python:` prefix; no path strings) and
        is bound in sddc/blueprint/bindings.yaml.

Errors are returned as a structured list (file, path-pointer, code,
message) so the iterate-on-error authoring loop can replay them to
Qwen verbatim.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

from sddc.blueprint.parser import Blueprint, BlueprintParseError, parse_blueprint

_INTRINSIC_NAMES = {"get_input", "get_attribute", "get_property", "concat", "merge"}
_LOGICAL_IMPL_RE = re.compile(r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)+$")


@dataclasses.dataclass(frozen=True)
class ValidationError:
    code: str
    message: str
    pointer: str = ""
    path: str = ""

    def render(self) -> str:
        loc = f"{self.path}:{self.pointer}" if self.path else self.pointer
        return f"[{self.code}] {loc} {self.message}".strip()


@dataclasses.dataclass
class ValidationResult:
    blueprint: Blueprint | None
    errors: list[ValidationError]

    @property
    def ok(self) -> bool:
        return not self.errors


def validate(
    path: Path | str,
    *,
    types_root: Path | str | None = None,
    bindings: dict[str, Any] | None = None,
) -> ValidationResult:
    """Run the three gates against `path`. Always returns a result; never
    raises. Caller decides how to render errors (human or NDJSON).
    """
    errors: list[ValidationError] = []
    bp: Blueprint | None = None
    try:
        bp = parse_blueprint(path, types_root=types_root)
    except BlueprintParseError as e:
        errors.append(ValidationError(code="parse", message=str(e), path=e.path or str(path)))
        return ValidationResult(blueprint=None, errors=errors)

    errors.extend(_check_semantics(bp))

    if bindings is not None:
        errors.extend(_check_bindings(bp, bindings))

    return ValidationResult(blueprint=bp, errors=errors)


def _check_semantics(bp: Blueprint) -> list[ValidationError]:
    errors: list[ValidationError] = []

    # 1. Every node_template type is known.
    for tname, tmpl in bp.node_templates.items():
        if not tmpl.type:
            errors.append(
                ValidationError(
                    code="missing-type",
                    message=f"node_template '{tname}' has no `type:`",
                    pointer=f"topology_template/node_templates/{tname}",
                )
            )
            continue
        if tmpl.type not in bp.node_types and not _is_standard_tosca_type(tmpl.type):
            errors.append(
                ValidationError(
                    code="unknown-type",
                    message=f"node_template '{tname}' references undefined type '{tmpl.type}'",
                    pointer=f"topology_template/node_templates/{tname}/type",
                )
            )

    # 2. Every derived_from is resolvable (within node_types or relationship_types).
    for ntype_name, nt in bp.node_types.items():
        if nt.derived_from and nt.derived_from not in bp.node_types and not _is_standard_tosca_type(nt.derived_from):
            errors.append(
                ValidationError(
                    code="unknown-derived-from",
                    message=f"node_type '{ntype_name}' derived_from '{nt.derived_from}' not found",
                    pointer=f"node_types/{ntype_name}/derived_from",
                )
            )
    for rname, rt in bp.relationship_types.items():
        if (
            rt.derived_from
            and rt.derived_from not in bp.relationship_types
            and not _is_standard_tosca_relationship(rt.derived_from)
        ):
            errors.append(
                ValidationError(
                    code="unknown-derived-from",
                    message=f"relationship_type '{rname}' derived_from '{rt.derived_from}' not found",
                    pointer=f"relationship_types/{rname}/derived_from",
                )
            )

    # 3. Requirement targets exist as node_templates.
    for tname, tmpl in bp.node_templates.items():
        for i, req in enumerate(tmpl.requirements):
            if not isinstance(req, dict):
                continue
            for rkey, rval in req.items():
                target = rval if isinstance(rval, str) else (rval.get("node") if isinstance(rval, dict) else None)
                if target is None:
                    continue
                if target not in bp.node_templates:
                    errors.append(
                        ValidationError(
                            code="unresolved-requirement",
                            message=(
                                f"node_template '{tname}' requirement #{i} '{rkey}' "
                                f"targets '{target}' which is not a node_template"
                            ),
                            pointer=f"topology_template/node_templates/{tname}/requirements/{i}",
                        )
                    )

    # 4. Topology cycle check.
    cycle = _find_cycle(bp)
    if cycle:
        errors.append(
            ValidationError(
                code="topology-cycle",
                message=f"requirements graph contains a cycle: {' -> '.join(cycle)}",
                pointer="topology_template/node_templates",
            )
        )

    # 5. Intrinsic functions: shape check (recursive).
    for tname, tmpl in bp.node_templates.items():
        errors.extend(
            _check_intrinsics(
                tmpl.properties,
                ctx=f"topology_template/node_templates/{tname}/properties",
                inputs=set(bp.inputs.keys()),
                node_template_names=set(bp.node_templates.keys()),
            )
        )
    errors.extend(
        _check_intrinsics(
            bp.outputs,
            ctx="topology_template/outputs",
            inputs=set(bp.inputs.keys()),
            node_template_names=set(bp.node_templates.keys()),
        )
    )

    return errors


def _check_bindings(bp: Blueprint, bindings: dict[str, Any]) -> list[ValidationError]:
    """Walk every interface `implementation:` and check it's bound."""
    errors: list[ValidationError] = []
    plugin_ops = _flatten_bindings(bindings)

    def _walk(interfaces: dict[str, Any], where: str) -> None:
        for ifname, ops in (interfaces or {}).items():
            if not isinstance(ops, dict):
                continue
            for opname, body in ops.items():
                impl = body.get("implementation") if isinstance(body, dict) else body
                if impl is None:
                    continue
                if not isinstance(impl, str):
                    errors.append(
                        ValidationError(
                            code="bad-implementation",
                            message=f"`implementation:` must be a string, got {type(impl).__name__}",
                            pointer=f"{where}/{ifname}/{opname}",
                        )
                    )
                    continue
                if impl.startswith("python:") or "/" in impl or "\\" in impl:
                    errors.append(
                        ValidationError(
                            code="non-portable-implementation",
                            message=(
                                f"`implementation: {impl!r}` looks like a python entrypoint or "
                                f"path; blueprints/types must use logical plugin names "
                                f"(e.g. 'sddc-hardware.supermicro.configure'). Engine resolves "
                                f"these via sddc/blueprint/bindings.yaml."
                            ),
                            pointer=f"{where}/{ifname}/{opname}/implementation",
                        )
                    )
                    continue
                if not _LOGICAL_IMPL_RE.match(impl):
                    errors.append(
                        ValidationError(
                            code="malformed-implementation",
                            message=(
                                f"`implementation: {impl!r}` is not a valid logical plugin "
                                f"name (expected lower-case dotted form like "
                                f"'plugin.operation.path')."
                            ),
                            pointer=f"{where}/{ifname}/{opname}/implementation",
                        )
                    )
                    continue
                if impl not in plugin_ops:
                    errors.append(
                        ValidationError(
                            code="unbound-implementation",
                            message=(
                                f"`implementation: {impl!r}` has no entry in bindings.yaml. "
                                f"Add an operation under `plugins.<plugin>.operations.<dotted-path>`."
                            ),
                            pointer=f"{where}/{ifname}/{opname}/implementation",
                        )
                    )

    for ntname, nt in bp.node_types.items():
        _walk(nt.interfaces, where=f"node_types/{ntname}/interfaces")
    for tname, tmpl in bp.node_templates.items():
        _walk(tmpl.interfaces, where=f"topology_template/node_templates/{tname}/interfaces")

    return errors


def _flatten_bindings(bindings: dict[str, Any]) -> set[str]:
    """Return the set of fully-qualified logical names from bindings.yaml."""
    out: set[str] = set()
    for plugin_name, plugin_body in (bindings.get("plugins") or {}).items():
        for op_path in (plugin_body.get("operations") or {}).keys():
            out.add(f"{plugin_name}.{op_path}")
    return out


def _check_intrinsics(
    value: Any,
    *,
    ctx: str,
    inputs: set[str],
    node_template_names: set[str],
) -> list[ValidationError]:
    errors: list[ValidationError] = []
    if isinstance(value, dict):
        if len(value) == 1 and next(iter(value)) in _INTRINSIC_NAMES:
            name, args = next(iter(value.items()))
            errors.extend(
                _check_one_intrinsic(
                    name, args, ctx=f"{ctx}/{name}", inputs=inputs, node_template_names=node_template_names
                )
            )
        else:
            for k, v in value.items():
                errors.extend(
                    _check_intrinsics(v, ctx=f"{ctx}/{k}", inputs=inputs, node_template_names=node_template_names)
                )
    elif isinstance(value, list):
        for i, item in enumerate(value):
            errors.extend(
                _check_intrinsics(item, ctx=f"{ctx}[{i}]", inputs=inputs, node_template_names=node_template_names)
            )
    return errors


def _check_one_intrinsic(
    name: str, args: Any, *, ctx: str, inputs: set[str], node_template_names: set[str]
) -> list[ValidationError]:
    errors: list[ValidationError] = []
    if name == "get_input":
        key = args if isinstance(args, str) else (args[0] if isinstance(args, list) and args else None)
        if not isinstance(key, str):
            errors.append(
                ValidationError(code="bad-intrinsic", message="get_input expects a string input name", pointer=ctx)
            )
        elif key not in inputs:
            errors.append(
                ValidationError(
                    code="unknown-input", message=f"get_input references unknown input '{key}'", pointer=ctx
                )
            )
    elif name in {"get_attribute", "get_property"}:
        if not isinstance(args, list) or len(args) < 2:
            errors.append(
                ValidationError(
                    code="bad-intrinsic", message=f"{name} expects [<node_template>, <path>...] list", pointer=ctx
                )
            )
        elif args[0] not in {"SELF", "SOURCE", "TARGET", "HOST"} and args[0] not in node_template_names:
            errors.append(
                ValidationError(
                    code="unknown-target",
                    message=f"{name} references unknown node_template '{args[0]}'",
                    pointer=ctx,
                )
            )
    elif name in {"concat", "merge"}:
        if not isinstance(args, list):
            errors.append(ValidationError(code="bad-intrinsic", message=f"{name} expects a list argument", pointer=ctx))
    return errors


def _find_cycle(bp: Blueprint) -> list[str]:
    graph: dict[str, set[str]] = {n: set() for n in bp.node_templates}
    for tname, tmpl in bp.node_templates.items():
        for req in tmpl.requirements:
            if not isinstance(req, dict):
                continue
            for rval in req.values():
                target = rval if isinstance(rval, str) else (rval.get("node") if isinstance(rval, dict) else None)
                if target and target in graph:
                    graph[tname].add(target)

    state: dict[str, int] = dict.fromkeys(graph, 0)  # 0=unseen 1=stack 2=done
    stack: list[str] = []
    found: list[str] = []

    def dfs(node: str) -> bool:
        state[node] = 1
        stack.append(node)
        for nxt in graph[node]:
            if state[nxt] == 1:
                idx = stack.index(nxt)
                found.extend(stack[idx:] + [nxt])
                return True
            if state[nxt] == 0 and dfs(nxt):
                return True
        stack.pop()
        state[node] = 2
        return False

    for n in graph:
        if state[n] == 0 and dfs(n):
            return found
    return []


def _is_standard_tosca_type(t: str) -> bool:
    return t.startswith("tosca.nodes.") or t in {"tosca.nodes.Compute", "tosca.nodes.Root"}


def _is_standard_tosca_relationship(t: str) -> bool:
    return t.startswith("tosca.relationships.") or t.startswith("cloudify.relationships.")
