"""Smoke tests for the in-house blueprint engine. Each module imports
cleanly; a minimal end-to-end blueprint parses, validates, plans, and
the CSAR pack/verify round-trip succeeds.

These are import + happy-path checks - wider plugin/catalog tests live
under tests/contract/test_plugin_layering.py and integration tests
under blueprints/tests/ (Phase 1 verification).
"""

from __future__ import annotations

from pathlib import Path


def test_engine_modules_importable() -> None:
    """All sddc.blueprint.* modules import without ImportError."""
    import sddc.blueprint
    import sddc.blueprint.bindings
    import sddc.blueprint.catalog
    import sddc.blueprint.engine
    import sddc.blueprint.parser
    import sddc.blueprint.plugins
    import sddc.blueprint.state
    import sddc.blueprint.validator  # noqa: F401


def test_minimal_blueprint_parses_and_validates(tmp_path: Path) -> None:
    """End-to-end: write a tiny blueprint with one node template, parse,
    validate, and confirm the topology order is non-empty.
    """
    from sddc.blueprint.engine import plan

    types_dir = tmp_path / "types"
    types_dir.mkdir()
    (types_dir / "core.yaml").write_text(
        """\
node_types:
  sddc.test.Hello:
    derived_from: tosca.nodes.Compute
    properties:
      message:
        type: string
"""
    )
    bp_path = tmp_path / "service-template.yaml"
    bp_path.write_text(
        """\
tosca_definitions_version: cloudify_dsl_1_3
description: smoke test
imports:
  - core.yaml
topology_template:
  inputs:
    greeting: { type: string, default: hi }
  node_templates:
    sayer:
      type: sddc.test.Hello
      properties:
        message: { get_input: greeting }
"""
    )

    result, order = plan(bp_path, types_root=types_dir)
    assert result.ok, [e.render() for e in result.errors]
    assert order == ["sayer"]


def test_validator_catches_unknown_type(tmp_path: Path) -> None:
    from sddc.blueprint.validator import validate

    bp_path = tmp_path / "bad.yaml"
    bp_path.write_text(
        """\
tosca_definitions_version: cloudify_dsl_1_3
topology_template:
  node_templates:
    x:
      type: sddc.does.not.exist
"""
    )
    result = validate(bp_path)
    assert not result.ok
    codes = [e.code for e in result.errors]
    assert "unknown-type" in codes


def test_validator_catches_topology_cycle(tmp_path: Path) -> None:
    from sddc.blueprint.validator import validate

    bp_path = tmp_path / "cycle.yaml"
    bp_path.write_text(
        """\
tosca_definitions_version: cloudify_dsl_1_3
node_types:
  T:
    derived_from: tosca.nodes.Compute
topology_template:
  node_templates:
    a:
      type: T
      requirements:
        - host: b
    b:
      type: T
      requirements:
        - host: a
"""
    )
    result = validate(bp_path)
    assert not result.ok
    codes = [e.code for e in result.errors]
    assert "topology-cycle" in codes


def test_validator_rejects_python_implementation(tmp_path: Path) -> None:
    """Per the binding-model contract, blueprints/types must NOT contain
    `python:` strings - those live only in bindings.yaml.
    """
    from sddc.blueprint.bindings import load_bindings
    from sddc.blueprint.validator import validate

    bp_path = tmp_path / "bad.yaml"
    bp_path.write_text(
        """\
tosca_definitions_version: cloudify_dsl_1_3
node_types:
  T:
    derived_from: tosca.nodes.Compute
    interfaces:
      Standard:
        create:
          implementation: python:bad.module:bad_func
topology_template:
  node_templates:
    x:
      type: T
"""
    )
    bindings = load_bindings()
    result = validate(bp_path, bindings=bindings)
    assert not result.ok
    codes = [e.code for e in result.errors]
    assert "non-portable-implementation" in codes


def test_validator_accepts_logical_implementation(tmp_path: Path) -> None:
    """Logical names that ARE bound resolve cleanly. We test against the
    real bindings.yaml: sddc-hardware.supermicro.configure must be valid.
    """
    from sddc.blueprint.bindings import load_bindings
    from sddc.blueprint.validator import validate

    bp_path = tmp_path / "ok.yaml"
    bp_path.write_text(
        """\
tosca_definitions_version: cloudify_dsl_1_3
node_types:
  T:
    derived_from: tosca.nodes.Compute
    interfaces:
      Standard:
        configure:
          implementation: sddc-hardware.supermicro.configure
topology_template:
  node_templates:
    x:
      type: T
"""
    )
    bindings = load_bindings()
    result = validate(bp_path, bindings=bindings)
    # No "non-portable-implementation" or "unbound-implementation" errors.
    impl_codes = {e.code for e in result.errors if e.code.endswith("-implementation")}
    assert impl_codes == set(), [e.render() for e in result.errors]


def test_csar_pack_and_verify_round_trip(tmp_path: Path) -> None:
    from sddc.blueprint.catalog import csar_digest, pack_csar, verify_csar

    src = tmp_path / "blueprint"
    src.mkdir()
    (src / "service-template.yaml").write_text("tosca_definitions_version: cloudify_dsl_1_3\n")
    (src / "README.md").write_text("hi\n")

    out = tmp_path / "out.csar"
    pack_csar(src, out)
    assert out.exists()
    digest = csar_digest(out)
    assert len(digest) == 64

    # Round-trip pack: identical inputs → byte-identical CSAR (deterministic).
    out2 = tmp_path / "out2.csar"
    pack_csar(src, out2)
    assert csar_digest(out2) == digest

    verify_csar(out)


def test_state_lifecycle(tmp_path: Path, monkeypatch) -> None:
    from sddc.blueprint import state as state_mod

    monkeypatch.setattr(state_mod, "STATE_ROOT", tmp_path / "state")
    s = state_mod.init_deployment("test-1", blueprint_path="/x.yaml", inputs_hash="abcd")
    assert s.status == "pending"
    state_mod.mark_step_complete("test-1", "node1.create")
    assert state_mod.is_step_complete("test-1", "node1.create")
    assert not state_mod.is_step_complete("test-1", "node1.configure")
    state_mod.update_state("test-1", status="applied")
    assert state_mod.load_state("test-1").status == "applied"


def test_topo_order_respects_requirements(tmp_path: Path) -> None:
    from sddc.blueprint.engine import plan

    bp_path = tmp_path / "two.yaml"
    bp_path.write_text(
        """\
tosca_definitions_version: cloudify_dsl_1_3
node_types:
  T:
    derived_from: tosca.nodes.Compute
topology_template:
  node_templates:
    parent:
      type: T
    child:
      type: T
      requirements:
        - host: parent
"""
    )
    result, order = plan(bp_path)
    assert result.ok, [e.render() for e in result.errors]
    assert order.index("parent") < order.index("child")
