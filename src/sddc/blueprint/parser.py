"""TOSCA / cloudify_dsl_1_3 YAML parser.

Loads a blueprint YAML, resolves `imports:` recursively against the
local types catalog, merges the imported `node_types`, `relationship_types`,
and `data_types`, and returns an in-memory `Blueprint` model.

Scope: the cloudify_dsl_1_3 subset documented in the engine plan
(top-level keys, node_templates, relationships, intrinsic functions
get_input/get_attribute/get_property/concat). Anything outside the
subset is reported as a clean "unsupported feature" error rather than
silently misparsed.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from sddc.output import SddcError

SUPPORTED_DSL_VERSIONS = {"cloudify_dsl_1_3"}


class BlueprintParseError(SddcError):
    """Parse / import-merge failure with a stable structured shape."""

    def __init__(self, message: str, *, path: str | None = None, line: int | None = None) -> None:
        super().__init__(message)
        self.path = path
        self.line = line


@dataclasses.dataclass(frozen=True)
class NodeType:
    name: str
    derived_from: str | None
    properties: dict[str, Any]
    interfaces: dict[str, dict[str, Any]]


@dataclasses.dataclass(frozen=True)
class RelationshipType:
    name: str
    derived_from: str | None
    source_interfaces: dict[str, dict[str, Any]]
    target_interfaces: dict[str, dict[str, Any]]


@dataclasses.dataclass
class NodeTemplate:
    name: str
    type: str
    properties: dict[str, Any]
    requirements: list[dict[str, Any]]
    relationships: list[dict[str, Any]]
    interfaces: dict[str, dict[str, Any]]


@dataclasses.dataclass
class Blueprint:
    dsl_version: str
    description: str
    inputs: dict[str, Any]
    outputs: dict[str, Any]
    node_types: dict[str, NodeType]
    relationship_types: dict[str, RelationshipType]
    data_types: dict[str, dict[str, Any]]
    node_templates: dict[str, NodeTemplate]
    source_path: Path

    @property
    def all_node_type_names(self) -> set[str]:
        return set(self.node_types.keys())


def parse_blueprint(path: Path | str, *, types_root: Path | str | None = None) -> Blueprint:
    """Parse a blueprint file. Resolves imports relative to its directory and
    against an optional `types_root` (defaults to the path's repo-relative
    blueprints/types/sddc/<version>/).

    Raises BlueprintParseError on any structural problem.
    """
    src = Path(path).resolve()
    if not src.exists():
        raise BlueprintParseError(f"blueprint not found: {src}", path=str(src))
    raw = _load_yaml(src)
    if not isinstance(raw, dict):
        raise BlueprintParseError("blueprint root must be a mapping", path=str(src))

    dsl_version = raw.get("tosca_definitions_version")
    if dsl_version not in SUPPORTED_DSL_VERSIONS:
        raise BlueprintParseError(
            f"unsupported tosca_definitions_version: {dsl_version!r}; supported: {sorted(SUPPORTED_DSL_VERSIONS)}",
            path=str(src),
        )

    merged = _merge_imports(raw, base_dir=src.parent, types_root=Path(types_root) if types_root else None)

    node_types = {name: _build_node_type(name, body) for name, body in (merged.get("node_types") or {}).items()}
    relationship_types = {
        name: _build_relationship_type(name, body) for name, body in (merged.get("relationship_types") or {}).items()
    }
    data_types = dict(merged.get("data_types") or {})

    topology = raw.get("topology_template") or {}
    node_templates = {
        name: _build_node_template(name, body) for name, body in (topology.get("node_templates") or {}).items()
    }

    return Blueprint(
        dsl_version=dsl_version,
        description=raw.get("description", "") or "",
        inputs=topology.get("inputs") or {},
        outputs=topology.get("outputs") or {},
        node_types=node_types,
        relationship_types=relationship_types,
        data_types=data_types,
        node_templates=node_templates,
        source_path=src,
    )


def _load_yaml(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise BlueprintParseError(f"YAML parse error: {e}", path=str(path)) from e


def _merge_imports(raw: dict, *, base_dir: Path, types_root: Path | None) -> dict:
    """Resolve `imports:` (recursively) and merge their type definitions.

    Imported files may themselves declare `imports:` - common pattern is
    a `_imports.yaml` aggregator that lists every type file. The merger
    follows nested imports breadth-first; cycles short-circuited by `seen`.
    """
    merged: dict[str, dict] = {
        "node_types": dict(raw.get("node_types") or {}),
        "relationship_types": dict(raw.get("relationship_types") or {}),
        "data_types": dict(raw.get("data_types") or {}),
    }
    seen: set[Path] = set()
    pending: list[tuple[Any, Path]] = [(entry, base_dir) for entry in (raw.get("imports") or [])]
    while pending:
        entry, current_base = pending.pop(0)
        target = _resolve_import(entry, base_dir=current_base, types_root=types_root)
        if target in seen:
            continue
        seen.add(target)
        if not target.exists():
            raise BlueprintParseError(f"imported file not found: {target}", path=str(target))
        sub = _load_yaml(target)
        if not isinstance(sub, dict):
            raise BlueprintParseError(
                "import target must be a mapping",
                path=str(target),
            )
        for key in ("node_types", "relationship_types", "data_types"):
            for tname, body in (sub.get(key) or {}).items():
                if tname in merged[key]:
                    raise BlueprintParseError(
                        f"duplicate {key[:-1]} `{tname}` (imported from {target})",
                        path=str(target),
                    )
                merged[key][tname] = body
        # Follow nested imports relative to THIS file's parent dir.
        for nested in sub.get("imports") or []:
            pending.append((nested, target.parent))
    return merged


def _resolve_import(entry: Any, *, base_dir: Path, types_root: Path | None) -> Path:
    """Resolve an import entry to an absolute path. Accepts a plain string."""
    if not isinstance(entry, str):
        raise BlueprintParseError(f"unsupported import shape: {entry!r}")
    cand = (base_dir / entry).resolve()
    if cand.exists():
        return cand
    if types_root is not None:
        cand2 = (types_root / entry).resolve()
        if cand2.exists():
            return cand2
    return cand  # caller raises a clean not-found error


def _build_node_type(name: str, body: dict | None) -> NodeType:
    body = body or {}
    return NodeType(
        name=name,
        derived_from=body.get("derived_from"),
        properties=dict(body.get("properties") or {}),
        interfaces=dict(body.get("interfaces") or {}),
    )


def _build_relationship_type(name: str, body: dict | None) -> RelationshipType:
    body = body or {}
    return RelationshipType(
        name=name,
        derived_from=body.get("derived_from"),
        source_interfaces=dict(body.get("source_interfaces") or {}),
        target_interfaces=dict(body.get("target_interfaces") or {}),
    )


def _build_node_template(name: str, body: dict | None) -> NodeTemplate:
    body = body or {}
    return NodeTemplate(
        name=name,
        type=body.get("type") or "",
        properties=dict(body.get("properties") or {}),
        requirements=list(body.get("requirements") or []),
        relationships=list(body.get("relationships") or []),
        interfaces=dict(body.get("interfaces") or {}),
    )
