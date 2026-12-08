import hashlib
import json
import os
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from enum import Enum
from textwrap import dedent

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline import (
    BindNode,
    CapabilityFallbackNode,
    GateNode,
    GroupMode,
    GroupNode,
    ImportNode,
    PlanBuilder,
    PlanDefinitionError,
    ProcessingPlan,
    SelectNode,
    SinkNode,
    TransformNode,
    ValidateNode,
)


class Adapter:
    def __init__(self, adapter_id="test"):
        self.adapter_id = adapter_id


class ConfiguredAdapter(Adapter):
    def __init__(self, adapter_id, config_digest):
        super().__init__(adapter_id)
        self.config_digest = config_digest


@pytest.mark.parametrize("direct", [False, True])
def test_duplicate_destination_keys_name_both_sinks(direct):
    adapter = Adapter()
    with pytest.raises(PlanDefinitionError, match=r"'a'.*'b'.*'shared'"):
        if direct:
            ProcessingPlan(
                {
                    "b": SinkNode("b", "input", adapter, "shared"),
                    "a": SinkNode("a", "input", adapter, "shared"),
                },
                "b",
            )
        else:
            builder = PlanBuilder().sink("b", source="input", using=adapter, destination="shared")
            builder.sink("a", source="input", using=adapter, destination="shared").build("b")


# A str mixin keeps Enum's display spelling, unlike StrEnum.
Name = Enum(
    "Name",
    {
        "INPUT": "input",
        "CHECK": "check",
        "RENDER": "render",
        "AUTHORED": "authored",
        "SINK": "sink",
        "DESTINATION": "destination",
        "GROUP": "group",
        "FALLBACK": "fallback",
        "CODE": "code",
        "CAPABILITY": "capability",
        "MISSING": "missing",
        "AUTO": "auto",
    },
    type=str,
)


@pytest.mark.parametrize("explicit_action", [False, True])
def test_string_enum_builder_names_preserve_gate_ids_and_identity(explicit_action):
    adapter = Adapter()

    def build(name):
        return (
            PlanBuilder()
            .gate(name("authored"), action=name("check"), transform=name("render"))
            .transform(
                name("render"),
                source=name("input"),
                using=adapter,
                require_valid=name("check") if explicit_action else True,
            )
            .validate(name("check"), source=name("input"), using=adapter)
            .sink(
                name("sink"), source=name("render"), using=adapter, destination=name("destination")
            )
            .build(name("sink"))
        )

    plan = build(Name)
    assert set(plan.nodes["render"].gates) == {"render.gate.check", "authored"}
    assert plan.nodes["render.gate.check"].action == "check"
    assert plan.nodes["sink"].destination == "destination"
    assert type(plan.nodes["sink"].destination) is str
    assert type(plan.nodes["authored"].action) is str
    assert type(plan.terminal) is str
    assert all(type(key) is str and type(node.id) is str for key, node in plan.nodes.items())
    assert plan.identity == build(str).identity


def test_direct_plan_normalizes_string_enum_keys_and_node_names():
    adapter = Adapter()
    node = ValidateNode(Name.CHECK, Name.INPUT, adapter)
    plan = ProcessingPlan({Name.CHECK: node}, Name.CHECK)

    assert plan.nodes["check"] is node
    assert all(type(name) is str for name in (node.id, node.source, plan.terminal, *plan.nodes))
    assert plan.identity == ProcessingPlan({"check": node}, "check").identity


def test_node_name_sequences_store_plain_strings():
    transform = TransformNode(Name.RENDER, Name.INPUT, Adapter(), (Name.AUTHORED,))
    group = GroupNode(Name.GROUP, GroupMode.ALL, [Name.CHECK])
    fallback = CapabilityFallbackNode(Name.FALLBACK, [Name.GROUP], [Name.CODE], [Name.CAPABILITY])
    assert (transform.gates, group.children, fallback.alternatives) == (
        ("authored",),
        ("check",),
        ("group",),
    )
    assert (fallback.codes, fallback.capabilities) == (("code",), ("capability",))
    assert all(
        type(name) is str
        for name in (
            *transform.gates,
            *group.children,
            *fallback.alternatives,
            *fallback.codes,
            *fallback.capabilities,
        )
    )


def test_string_enum_names_are_reported_by_value():
    def error(name):
        builder = PlanBuilder().validate(name("check"), source=name("missing"), using=Adapter())
        with pytest.raises(PlanDefinitionError) as exc:
            builder.build(name("check"))
        return str(exc.value)

    assert error(Name) == error(str) == "'check': source references unknown node 'missing'"
    with pytest.raises(PlanDefinitionError, match=r"'render': require_valid must be"):
        PlanBuilder().transform(
            Name.RENDER, using=Adapter(), source=Name.INPUT, require_valid=Name.AUTO
        )


def test_component_identity_uses_underlying_string_values():
    class DisplayName(str):
        def __str__(self):
            return f"<{str.__str__(self)}>"

        def __bool__(self):
            return False

    def build(name):
        selector = ConfiguredAdapter(name("selector"), name("selector configuration"))
        adapter = ConfiguredAdapter(name("adapter"), name("adapter configuration"))
        return (
            PlanBuilder()
            .select("pick", source="input", selector=selector)
            .validate("check", source="pick", using=adapter)
            .build("check")
        )

    assert build(DisplayName).identity == build(str).identity


def test_builder_freezes_node_table_and_resolves_auto_gate():
    adapter = Adapter()
    builder = PlanBuilder().transform("render", using=adapter, source="input")
    assert builder.validate("xsd", using=adapter, source="input") is builder
    plan = builder.build("render")

    assert plan.nodes["render"].gates == ("render.gate.xsd",)
    assert plan.nodes["render.gate.xsd"].action == "xsd"
    assert plan.nodes["render"].dependencies == ("render.gate.xsd",)
    assert plan.nodes["render"].adapter is adapter
    assert plan.terminal == "render"
    assert not hasattr(plan, "__dict__")
    with pytest.raises(TypeError):
        plan.nodes["render"] = plan.nodes["xsd"]
    with pytest.raises(FrozenInstanceError):
        plan.terminal = "xsd"
    builder.sink("out", source="render", using=adapter, destination="file")
    assert "out" not in plan.nodes
    assert builder.build("out").nodes["render"] == plan.nodes["render"]


def test_nodes_expose_kind_fields_and_dependencies():
    adapter, selector = Adapter("adapter"), Adapter("xpath")
    cases = [
        (SelectNode("select", "render", selector), "select", ("render",)),
        (ImportNode("import", "select", adapter), "import", ("select",)),
        (ValidateNode("validate", "input", adapter), "validate", ()),
        (BindNode("bind", "validate", adapter), "bind", ("validate",)),
        (
            TransformNode("transform", "render", adapter, ("derived", "authored")),
            "transform",
            ("derived", "authored", "render"),
        ),
        (GateNode("gate", "validate"), "gate", ("validate",)),
        (GroupNode("group", GroupMode.ALL, ("second", "first")), "group", ("second", "first")),
        (
            CapabilityFallbackNode("fallback", ("group", "validate"), ("code",), ("feature",)),
            "capability_fallback",
            ("group", "validate"),
        ),
        (SinkNode("sink", "bind", adapter, "file"), "sink", ("bind",)),
    ]
    for node, kind, dependencies in cases:
        assert node.kind == type(node).kind == kind
        assert node.dependencies == dependencies
        assert not hasattr(node, "__dict__")
        with pytest.raises(FrozenInstanceError):
            node.id = "replacement"
    assert cases[0][0].selector is selector
    assert cases[-1][0].destination == "file"
    assert TransformNode("plain", "input", adapter).dependencies == ()


def test_builder_copies_sequences_and_retains_declared_order():
    adapter = Adapter()
    alternatives, codes, capabilities = ["choice", "c"], ["z", "a"], ["y", "b"]
    children = ["b", "a"]
    builder = PlanBuilder()
    for action in ("a", "b", "c"):
        builder.validate(action, using=adapter, source="input")
    assert builder.first_valid("choice", children=children) is builder
    assert (
        builder.capability_fallback(
            "fallback", alternatives=alternatives, codes=codes, capabilities=capabilities
        )
        is builder
    )
    for values in (alternatives, codes, capabilities, children):
        values.reverse()
    plan = builder.build("fallback")
    assert plan.nodes["choice"].mode is GroupMode.FIRST_VALID
    assert plan.nodes["choice"].children == ("b", "a")
    assert plan.nodes["fallback"].alternatives == ("choice", "c")
    assert plan.nodes["fallback"].codes == ("z", "a")
    assert plan.nodes["fallback"].capabilities == ("y", "b")
    assert (GroupMode.ALL.value, GroupMode.ANY.value, GroupMode.FIRST_VALID.value) == (
        "all",
        "any",
        "first_valid",
    )


def test_builder_supports_select_import_validate_bind_and_sink():
    adapter, selector = Adapter("engine"), Adapter("selector")
    builder = PlanBuilder()
    assert builder.select("pick", source="input", selector=selector) is builder
    assert builder.import_occurrences("import", source="pick", using=adapter) is builder
    assert builder.validate("first", using=adapter, source="import") is builder
    assert builder.validate("second", using=adapter, source="first") is builder
    assert builder.bind("bind", using=adapter, source="second") is builder
    assert builder.sink("sink", source="bind", using=adapter, destination="out") is builder
    plan = builder.build("sink")
    assert plan.nodes["pick"].selector is selector
    assert plan.nodes["pick"].dependencies == ()
    assert plan.nodes["import"].adapter is adapter
    assert plan.nodes["first"].dependencies == ("import",)
    assert plan.nodes["second"].dependencies == ("first",)
    assert plan.nodes["bind"].dependencies == ("second",)
    assert plan.nodes["sink"].dependencies == ("bind",)


def test_transform_named_inputs_are_dependencies_in_builder_and_direct_plans():
    adapter = Adapter()
    bindings, views = ["bind"], ["view"]
    builder = (
        PlanBuilder()
        .transform("prepare", using=adapter, source="input", require_valid=False)
        .transform(
            "render",
            using=adapter,
            source="prepare",
            require_valid=False,
            bindings=bindings,
            views=views,
        )
        .validate("view", using=adapter, source="prepare")
        .bind("bind", using=adapter, source="view")
        .gate("gate", action="view", transform="render")
    )
    bindings.clear()
    views.clear()
    plan = builder.build("render")
    direct = ProcessingPlan(
        {
            "render": TransformNode("render", "prepare", adapter, ("gate",), ("bind",), ("view",)),
            "prepare": TransformNode("prepare", "input", adapter),
            "bind": BindNode("bind", "view", adapter),
            "view": ValidateNode("view", "prepare", adapter),
            "gate": GateNode("gate", "view"),
        },
        "render",
    )
    assert direct.identity == plan.identity
    for graph in (plan, direct):
        transform = graph.nodes["render"]
        assert transform.bindings == ("bind",)
        assert transform.views == ("view",)
        assert transform.dependencies == ("gate", "bind", "view", "prepare")


@pytest.mark.parametrize("field", ["bindings", "views"])
@pytest.mark.parametrize(
    ("value", "error"),
    [("check", TypeError), ((4,), TypeError), (("check", "check"), PlanDefinitionError)],
)
def test_transform_named_ports_validate_sequences(field, value, error):
    with pytest.raises(error, match=rf"render.*{field}"):
        TransformNode("render", "input", Adapter(), **{field: value})
    with pytest.raises(error, match=rf"render.*{field}"):
        PlanBuilder().transform("render", source="input", using=Adapter(), **{field: value})


@pytest.mark.parametrize(
    ("field", "name", "error"),
    [
        ("bindings", "valid", "bindings port cannot reference 'valid'"),
        ("views", "bind", "views port cannot reference 'bind'"),
        ("bindings", "missing", "bindings references unknown node 'missing'"),
        ("views", "missing", "views references unknown node 'missing'"),
        ("views", "valid", "references 'valid' outside its group 'group'"),
    ],
)
@pytest.mark.parametrize("direct", [False, True])
def test_transform_checks_named_port_references(field, name, error, direct):
    adapter = Adapter()
    if direct:
        nodes = {
            "render": TransformNode("render", "input", adapter, **{field: (name,)}),
            "bind": BindNode("bind", "other", adapter),
            "other": ValidateNode("other", "input", adapter),
            "valid": ValidateNode("valid", "input", adapter),
            "group": GroupNode("group", GroupMode.ALL, ("valid",)),
        }
        with pytest.raises(PlanDefinitionError, match=rf"^'render': {error}"):
            ProcessingPlan(nodes, "render")
    else:
        builder = (
            PlanBuilder()
            .transform(
                "render", source="input", using=adapter, require_valid=False, **{field: (name,)}
            )
            .bind("bind", using=adapter, source="other")
            .validate("other", using=adapter, source="input")
            .validate("valid", using=adapter, source="input")
            .all("group", children=["valid"])
        )
        with pytest.raises(PlanDefinitionError, match=rf"^'render': {error}"):
            builder.build("render")


def test_duplicate_authored_ids_fail_at_method_call():
    builder = PlanBuilder().validate("same", using=Adapter(), source="input")
    with pytest.raises(PlanDefinitionError, match=r"same.*duplicate") as error:
        builder.gate("same", action="validation", transform="render")
    assert isinstance(error.value, PyXSDError)
    assert builder.build("same").nodes["same"].kind == "validate"


def test_direct_plan_rejects_duplicate_node_ids_before_mismatched_keys():
    node = ValidateNode("same", "input", Adapter())
    with pytest.raises(PlanDefinitionError, match=r"same.*duplicate"):
        ProcessingPlan({"alias": node, "same": node}, "missing")


@pytest.mark.parametrize("invalid_key", ["", 42])
def test_direct_plan_rejects_duplicate_node_ids_before_invalid_keys(invalid_key):
    node = ValidateNode("a", "input", Adapter())
    other = ValidateNode(Name.CHECK, Name.INPUT, Adapter())
    plain = ValidateNode("check", "input", Adapter())

    with pytest.raises(PlanDefinitionError, match=r"^'a': duplicate node ID$"):
        ProcessingPlan({invalid_key: node, "a": node}, "a")
    for value, terminal in ((other, Name.CHECK), (plain, "check")):
        with pytest.raises(PlanDefinitionError, match=r"^'check': duplicate node ID$"):
            ProcessingPlan({invalid_key: value, terminal: value}, terminal)


def test_direct_plan_rejects_key_that_does_not_match_node_id():
    node = ValidateNode("actual", "input", Adapter())
    with pytest.raises(PlanDefinitionError, match=r"alias.*actual"):
        ProcessingPlan({"alias": node}, "alias")


def test_direct_plan_requires_string_keys_and_terminal():
    node = ValidateNode("actual", "input", Adapter())
    with pytest.raises(TypeError, match="key"):
        ProcessingPlan({1: node}, "actual")
    with pytest.raises(TypeError, match="terminal"):
        ProcessingPlan({"actual": node}, [])


def test_reserved_node_id_is_rejected():
    with pytest.raises(PlanDefinitionError, match=r"input.*reserved"):
        PlanBuilder().validate("input", using=Adapter(), source="input")


@pytest.mark.parametrize("terminal", ["missing", "input", ""])
def test_unknown_terminal_is_rejected(terminal):
    with pytest.raises(PlanDefinitionError, match=r"terminal.*unknown"):
        PlanBuilder().build(terminal)


@pytest.mark.parametrize(
    ("node", "port"),
    [
        (SelectNode("node", "missing", Adapter()), "source"),
        (TransformNode("node", "input", Adapter(), ("missing",)), "gates"),
        (GateNode("node", "missing"), "action"),
        (GroupNode("node", GroupMode.ANY, ("missing",)), "children"),
        (CapabilityFallbackNode("node", ("missing",), ("code",), ("cap",)), "alternatives"),
    ],
)
def test_unknown_dependencies_name_the_node_and_port(node, port):
    with pytest.raises(PlanDefinitionError, match=rf"node.*{port}.*unknown.*missing"):
        ProcessingPlan({"node": node}, "node")


@pytest.mark.parametrize(
    ("node", "port"),
    [
        (SelectNode("node", "valid", Adapter()), "source"),
        (ImportNode("node", "valid", Adapter()), "source"),
        (ValidateNode("node", "group", Adapter()), "source"),
        (BindNode("node", "input", Adapter()), "source"),
        (TransformNode("node", "valid", Adapter()), "source"),
        (TransformNode("node", "input", Adapter(), ("valid",)), "gates"),
        (GateNode("node", "input"), "action"),
        (GroupNode("node", GroupMode.ANY, ("render",)), "children"),
        (CapabilityFallbackNode("node", ("render",), ("code",), ("cap",)), "alternatives"),
        (SinkNode("node", "valid", Adapter(), "out"), "source"),
    ],
)
def test_port_types_are_checked_before_ownership_or_reachability(node, port):
    adapter = Adapter()
    nodes = {
        "node": node,
        "valid": ValidateNode("valid", "input", adapter),
        "group": GroupNode("group", GroupMode.ALL, ("valid",)),
        "render": TransformNode("render", "input", adapter),
    }
    with pytest.raises(PlanDefinitionError, match=rf"node.*{port}.*port"):
        ProcessingPlan(nodes, "node")


@pytest.mark.parametrize(
    ("terminal", "expected"),
    [
        ("pick", ("render",)),
        ("check-pick", ("pick",)),
        ("check-render", ("render",)),
        ("sink-render", ("render",)),
        ("sink-input", ()),
    ],
)
def test_supported_document_ports(terminal, expected):
    adapter = Adapter()
    builder = PlanBuilder()
    if terminal != "sink-input":
        builder.transform("render", using=adapter, source="input", require_valid=False)
    if terminal in ("pick", "check-pick"):
        builder.select("pick", source="render", selector=adapter)
    if terminal == "check-pick":
        builder.validate("check-pick", using=adapter, source="pick")
    if terminal == "check-render":
        builder.validate("check-render", using=adapter, source="render")
    if terminal.startswith("sink-"):
        builder.sink(
            terminal, using=adapter, source=terminal.removeprefix("sink-"), destination="out"
        )
    assert builder.build(terminal).nodes[terminal].dependencies == expected


def test_plan_rejects_external_reference_into_first_valid_group():
    adapter = Adapter()
    builder = (
        PlanBuilder()
        .validate("a", using=adapter, source="input")
        .validate("b", using=adapter, source="input")
        .first_valid("choice", children=["a", "b"])
        .validate("leak", using=adapter, source="b")
        .transform("render", using=adapter, source="input", require_valid="leak")
        .gate("choice-gate", action="choice", transform="render")
    )
    with pytest.raises(PlanDefinitionError, match=r"leak.*b.*outside its group.*choice"):
        builder.build("render")


def test_fallback_owns_each_alternative():
    adapter = Adapter()
    builder = PlanBuilder().validate("a", using=adapter, source="input")
    builder.capability_fallback(
        "fallback", alternatives=["a"], codes=["code"], capabilities=["cap"]
    )
    with pytest.raises(PlanDefinitionError, match=r"terminal.*a.*outside its group.*fallback"):
        builder.build("a")


def test_two_owners_are_rejected_as_ambiguous_group_membership():
    builder = PlanBuilder().validate("a", using=Adapter(), source="input")
    builder.all("one", children=["a"]).any("two", children=["a"])
    with pytest.raises(PlanDefinitionError, match=r"a.*ambiguous group membership.*one.*two"):
        builder.build("one")


def test_a_group_can_share_a_validation_within_its_nested_subgraph():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .validate("a", using=adapter, source="input")
        .validate("b", using=adapter, source="a")
        .any("inner", children=["b"])
        .all("outer", children=["a", "inner"])
        .build("outer")
    )
    assert plan.nodes["outer"].mode is GroupMode.ALL
    assert plan.nodes["inner"].mode is GroupMode.ANY
    assert plan.nodes["b"].dependencies == ("a",)


def test_plan_rejects_a_real_cycle():
    adapter = Adapter()
    nodes = {"a": ValidateNode("a", "b", adapter), "b": ValidateNode("b", "a", adapter)}
    with pytest.raises(PlanDefinitionError, match=r"cycle.*a.*b"):
        ProcessingPlan(nodes, "a")


def test_auto_resolution_does_not_hide_a_group_cycle():
    builder = PlanBuilder().all("choice", children=["choice"])
    builder.transform("render", using=Adapter(), source="input")
    with pytest.raises(PlanDefinitionError, match=r"cycle.*choice"):
        builder.build("render")


def test_auto_resolution_does_not_hide_a_malformed_group():
    builder = PlanBuilder().all("choice", children=["missing"])
    builder.transform("render", using=Adapter(), source="input")
    with pytest.raises(PlanDefinitionError, match=r"choice.*children.*unknown.*missing"):
        builder.build("render")


def test_ownership_check_terminates_even_if_the_ownership_chain_cycles():
    adapter = Adapter()
    builder = (
        PlanBuilder()
        .all("outer", children=["inner", "a"])
        .all("inner", children=["outer"])
        .all("other", children=["b"])
        .validate("a", source="b", using=adapter)
        .validate("b", source="input", using=adapter)
    )
    with pytest.raises(PlanDefinitionError, match=r"a.*b.*outside its group.*other"):
        builder.build("other")


@pytest.mark.parametrize("kind", ["select", "validate"])
def test_unreachable_node_is_rejected(kind):
    adapter = Adapter()
    builder = PlanBuilder()
    if kind == "select":
        builder.select("unused", selector=adapter, source="input")
    else:
        builder.validate("unused", using=adapter, source="input")
    builder.sink("sink", source="input", using=adapter, destination="out")
    with pytest.raises(PlanDefinitionError, match=r"unused.*unreachable"):
        builder.build("sink")
    node = (
        SelectNode("unused", "input", adapter)
        if kind == "select"
        else ValidateNode("unused", "input", adapter)
    )
    with pytest.raises(PlanDefinitionError, match=r"unused.*unreachable"):
        ProcessingPlan({"unused": node, "sink": SinkNode("sink", "input", adapter, "out")}, "sink")


@pytest.mark.parametrize("terminal", ["render", "second"])
def test_each_sink_is_a_root_and_keeps_its_dependencies_reachable(terminal):
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .transform("render", source="input", using=adapter, require_valid=False)
        .validate("check", source="input", using=adapter)
        .bind("bind", source="check", using=adapter)
        .sink("first", source="bind", using=adapter, destination="a")
        .sink("second", source="render", using=adapter, destination="b")
        .build(terminal)
    )
    direct = ProcessingPlan(
        {
            "second": SinkNode("second", "render", adapter, "b"),
            "first": SinkNode("first", "bind", adapter, "a"),
            "check": ValidateNode("check", "input", adapter),
            "bind": BindNode("bind", "check", adapter),
            "render": TransformNode("render", "input", adapter),
        },
        terminal,
    )
    assert direct.identity == plan.identity
    assert direct.terminal == plan.terminal == terminal
    assert set(direct.nodes) == set(plan.nodes) == {"render", "check", "bind", "first", "second"}


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize(
    ("mode", "children", "error"),
    [
        (GroupMode.FIRST_VALID, ("a", "b"), None),
        (
            GroupMode.FIRST_VALID,
            ("b", "a"),
            r"^'b' depends on later sibling 'a' in first_valid group 'choice'$",
        ),
        (GroupMode.ALL, ("b", "a"), None),
        (GroupMode.ANY, ("b", "a"), None),
        ("fallback", ("b", "c"), None),
        ("fallback", ("a", "b"), r"(?=.*'choice')(?=.*'b')(?=.*'a')"),
    ],
)
def test_short_circuit_sibling_dependencies(direct, mode, children, error):
    adapter = Adapter()

    def build():
        if direct:
            nodes = {
                "a": ValidateNode("a", "input", adapter),
                "b": ValidateNode("b", "a", adapter),
                "c": ValidateNode("c", "input", adapter),
                "choice": (
                    CapabilityFallbackNode("choice", children, ("code",), ("cap",))
                    if mode == "fallback"
                    else GroupNode("choice", mode, children)
                ),
            }
            if mode != "fallback" or "c" not in children:
                del nodes["c"]
            return ProcessingPlan(nodes, "choice")
        builder = PlanBuilder().validate("a", source="input", using=adapter)
        builder.validate("b", source="a", using=adapter)
        if mode == "fallback":
            if "c" in children:
                builder.validate("c", source="input", using=adapter)
            builder.capability_fallback(
                "choice", alternatives=children, codes=["code"], capabilities=["cap"]
            )
        else:
            getattr(builder, mode.value)("choice", children=children)
        return builder.build("choice")

    if error:
        with pytest.raises(PlanDefinitionError, match=error):
            build()
    else:
        plan = build()
        assert plan.nodes["choice"].dependencies == children
        assert plan.nodes["b"].dependencies == ("a",)


@pytest.mark.parametrize("fallback", [False, True])
def test_short_circuit_dependency_follows_nested_graph_paths(fallback):
    adapter = Adapter()
    builder = (
        PlanBuilder()
        .validate("inside", source="later", using=adapter)
        .all("early", children=["inside"])
        .validate("later", source="input", using=adapter)
        .validate("unrelated", source="input", using=adapter)
        .validate("unreachable", source="input", using=adapter)
    )
    children = ("early", "unrelated", "later")
    if fallback:
        builder.capability_fallback(
            "choice", alternatives=children, codes=["code"], capabilities=["cap"]
        )
    else:
        builder.first_valid("choice", children=children)
    with pytest.raises(PlanDefinitionError, match=r"(?=.*'choice')(?=.*'early')(?=.*'later')"):
        builder.build("choice")


def test_cycle_precedes_short_circuit_dependency_error():
    adapter = Adapter()
    nodes = {
        "b": ValidateNode("b", "a", adapter),
        "a": ValidateNode("a", "b", adapter),
        "group": GroupNode("group", GroupMode.FIRST_VALID, ("a", "b")),
    }
    with pytest.raises(PlanDefinitionError, match=r"cycle.*'a'.*'b'"):
        ProcessingPlan(nodes, "group")
    builder = (
        PlanBuilder()
        .validate("b", using=adapter, source="a")
        .validate("a", using=adapter, source="b")
        .first_valid("group", children=["a", "b"])
    )
    with pytest.raises(PlanDefinitionError, match=r"cycle.*'a'.*'b'"):
        builder.build("group")


def test_first_failure_wins_in_graph_validation_order():
    adapter = Adapter()
    builder = (
        PlanBuilder()
        .validate("a", using=adapter, source="a")
        .validate("b", using=adapter, source="input")
        .all("group", children=["b"])
        .bind("leak", using=adapter, source="b")
        .bind("port", using=adapter, source="group")
        .validate("missing", using=adapter, source="unknown")
    )
    with pytest.raises(PlanDefinitionError, match=r"missing.*source.*unknown"):
        builder.build("leak")

    nodes = {
        "a": ValidateNode("a", "a", adapter),
        "b": ValidateNode("b", "input", adapter),
        "group": GroupNode("group", GroupMode.ALL, ("b",)),
        "leak": BindNode("leak", "b", adapter),
        "port": BindNode("port", "group", adapter),
    }
    with pytest.raises(PlanDefinitionError, match=r"port.*source.*port"):
        ProcessingPlan(nodes, "leak")
    del nodes["port"]
    with pytest.raises(PlanDefinitionError, match="outside its group"):
        ProcessingPlan(nodes, "leak")
    del nodes["leak"]
    with pytest.raises(PlanDefinitionError, match=r"cycle.*a"):
        ProcessingPlan(nodes, "group")


@pytest.mark.parametrize("field", ["alternatives", "codes", "capabilities"])
def test_fallback_requires_nonempty_declarations(field):
    fields = {"alternatives": ["a"], "codes": ["code"], "capabilities": ["cap"]}
    fields[field] = []
    with pytest.raises(PlanDefinitionError, match=rf"fallback.*{field}.*empty"):
        PlanBuilder().capability_fallback("fallback", **fields)


def test_group_requires_children():
    with pytest.raises(PlanDefinitionError, match=r"group.*children.*empty"):
        PlanBuilder().all("group", children=[])


@pytest.mark.parametrize("destination", ["", 42])
def test_sink_requires_a_nonempty_destination_key(destination):
    with pytest.raises(PlanDefinitionError, match=r"sink.*destination"):
        PlanBuilder().sink("sink", source="input", using=Adapter(), destination=destination)


@pytest.mark.parametrize("value", ["", 42])
@pytest.mark.parametrize("field", ["id", "source", "action", "transform", "gates"])
def test_names_must_be_nonempty_strings(field, value):
    with pytest.raises(TypeError, match=field):
        match field:
            case "id":
                PlanBuilder().validate(value, source="input", using=Adapter())
            case "source":
                ValidateNode("check", value, Adapter())
            case "action":
                GateNode("gate", value)
            case "transform":
                PlanBuilder().gate("gate", action="check", transform=value)
            case "gates":
                TransformNode("render", "input", Adapter(), (value,))


@pytest.mark.parametrize("value", ["word", {"item"}, [""], [None], b"bytes"])
@pytest.mark.parametrize("field", ["children", "alternatives", "codes", "capabilities", "gates"])
def test_name_sequences_are_validated(field, value):
    with pytest.raises(TypeError, match=field):
        if field == "children":
            PlanBuilder().all("group", children=value)
        elif field == "gates":
            TransformNode("render", "input", Adapter(), value)
        else:
            fields = {"alternatives": ["a"], "codes": ["code"], "capabilities": ["cap"]}
            PlanBuilder().capability_fallback("fallback", **(fields | {field: value}))


def test_direct_group_requires_a_group_mode():
    with pytest.raises(TypeError, match="mode"):
        GroupNode("group", "all", ("check",))


def test_direct_plan_requires_node_values():
    with pytest.raises(TypeError, match=r"check.*node"):
        ProcessingPlan({"check": object()}, "check")


@pytest.mark.parametrize("policy", ["auto", None])
def test_old_require_valid_spellings_are_rejected(policy):
    with pytest.raises(PlanDefinitionError, match=r"render.*require_valid.*True.*False.*ID"):
        PlanBuilder().transform("render", using=Adapter(), source="input", require_valid=policy)


def test_require_valid_rejects_wrong_type():
    with pytest.raises(TypeError, match="require_valid"):
        PlanBuilder().transform("render", using=Adapter(), source="input", require_valid=1)


def test_require_valid_names_must_be_nonempty():
    with pytest.raises(TypeError, match="require_valid"):
        PlanBuilder().transform("render", using=Adapter(), source="input", require_valid="")


@pytest.mark.parametrize(
    ("policy", "error"),
    [
        (None, PlanDefinitionError),
        (Name.AUTO, PlanDefinitionError),
        ("", TypeError),
        (1, TypeError),
    ],
)
def test_builder_transform_checks_policy_before_source(policy, error):
    with pytest.raises(error, match=r"^'render': require_valid"):
        PlanBuilder().transform(Name.RENDER, source=None, using=Adapter(), require_valid=policy)


@pytest.mark.parametrize(("node_id", "label"), [(Name.INPUT, "'input'"), (42, "42")])
def test_builder_gate_checks_transform_target_before_id_and_action(node_id, label):
    with pytest.raises(TypeError, match=rf"^{label}: transform"):
        PlanBuilder().gate(node_id, action=None, transform="")


@pytest.mark.parametrize("method", ["all", "any", "first_valid"])
def test_builder_group_checks_children_before_reserved_id(method):
    with pytest.raises(PlanDefinitionError, match=r"^'input': children cannot be empty$"):
        getattr(PlanBuilder(), method)(Name.INPUT, children=[])


@pytest.mark.parametrize("field", ["alternatives", "codes", "capabilities"])
def test_builder_fallback_checks_sequences_before_reserved_id(field):
    fields = {"alternatives": ["check"], "codes": ["code"], "capabilities": ["capability"]}
    fields[field] = []
    with pytest.raises(PlanDefinitionError, match=rf"^'input': {field} cannot be empty$"):
        PlanBuilder().capability_fallback(Name.INPUT, **fields)


def test_direct_group_and_fallback_still_check_id_before_sequences():
    with pytest.raises(PlanDefinitionError, match=r"'input' is reserved"):
        GroupNode(Name.INPUT, GroupMode.ALL, [])
    with pytest.raises(PlanDefinitionError, match=r"'input' is reserved"):
        CapabilityFallbackNode(Name.INPUT, [], [], [])


def test_auto_gate_uses_all_ungrouped_matches():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .validate("z", using=adapter, source="input")
        .transform("render", using=adapter, source="input", require_valid=True)
        .validate("a", using=adapter, source="input")
        .build("render")
    )
    assert set(plan.nodes["render"].gates) == {"render.gate.a", "render.gate.z"}


def test_transform_can_gate_on_a_validation_of_its_transformed_source():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .transform("prepare", using=adapter, source="input")
        .transform("render", using=adapter, source="prepare")
        .validate("check", using=adapter, source="prepare")
        .build("render")
    )
    assert plan.nodes["prepare"].gates == ()
    assert plan.nodes["render"].dependencies == ("render.gate.check", "prepare")
    assert plan.nodes["render.gate.check"].action == "check"
    assert ProcessingPlan(plan.nodes, "render").identity == plan.identity


def test_auto_gate_uses_same_source_outer_group_and_ignores_owned_children():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .transform("render", using=adapter, source="input")
        .validate("a", using=adapter, source="input")
        .validate("b", using=adapter, source="input")
        .any("inner", children=["b"])
        .all("outer", children=["a", "inner"])
        .build("render")
    )
    assert plan.nodes["render"].gates == ("render.gate.outer",)
    assert plan.nodes["render.gate.outer"].action == "outer"


def test_auto_gate_uses_one_group_gate_when_that_group_repeats_a_child():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .transform("render", using=adapter, source="input")
        .validate("a", using=adapter, source="input")
        .all("choice", children=["a", "a"])
        .build("render")
    )
    assert plan.nodes["choice"].children == ("a", "a")
    assert plan.nodes["render"].gates == ("render.gate.choice",)


def test_auto_gate_ignores_mixed_source_group_and_its_children():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .transform("render", using=adapter, source="input")
        .validate("a", using=adapter, source="input")
        .validate("b", using=adapter, source="a")
        .all("choice", children=["a", "b"])
        .gate("authored", action="choice", transform="render")
        .build("render")
    )
    assert plan.nodes["render"].gates == ("authored",)


def test_auto_gate_ignores_validation_owned_by_fallback():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .transform("render", using=adapter, source="input")
        .validate("a", using=adapter, source="input")
        .validate("result", using=adapter, source="render")
        .capability_fallback(
            "fallback", alternatives=["a", "result"], codes=["code"], capabilities=["cap"]
        )
        .build("fallback")
    )
    assert plan.nodes["render"].gates == ()


def test_auto_gate_ignores_validation_on_another_source():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .transform("render", using=adapter, source="input")
        .validate("after", using=adapter, source="render")
        .build("after")
    )
    assert plan.nodes["render"].gates == ()
    assert set(plan.nodes) == {"render", "after"}


def test_default_transform_has_no_gate_when_there_are_no_validators():
    plan = PlanBuilder().transform("render", using=Adapter(), source="input").build("render")
    assert plan.nodes["render"].gates == ()
    assert set(plan.nodes) == {"render"}


def test_false_disables_auto_gate_even_with_matching_validation():
    adapter = Adapter()
    plan = (
        PlanBuilder()
        .validate("before", using=adapter, source="input")
        .transform("render", using=adapter, source="input", require_valid=False)
        .gate("manual", action="before", transform="render")
        .build("render")
    )
    assert plan.nodes["render"].gates == ("manual",)
    assert "render.gate.before" not in plan.nodes


@pytest.mark.parametrize("action", ["validate", "group"])
def test_string_require_valid_names_one_validation_or_group(action):
    adapter = Adapter()
    builder = PlanBuilder().transform("render", using=adapter, source="input", require_valid=action)
    builder.validate("validate", using=adapter, source="input")
    if action == "group":
        builder.first_valid("group", children=["validate"])
    plan = builder.build("render")
    assert plan.nodes["render"].gates == (f"render.gate.{action}",)
    assert plan.nodes[f"render.gate.{action}"].action == action


def test_string_require_valid_obeys_group_ownership():
    adapter = Adapter()
    builder = PlanBuilder().transform("render", using=adapter, source="input", require_valid="a")
    builder.validate("a", using=adapter, source="input").all("group", children=["a"])
    with pytest.raises(PlanDefinitionError, match=r"render\.gate\.a.*outside its group"):
        builder.build("render")


@pytest.mark.parametrize(("action", "rule"), [("missing", "unknown"), ("input", "port")])
def test_string_require_valid_checks_the_action_port(action, rule):
    builder = PlanBuilder().transform(
        "render", using=Adapter(), source="input", require_valid=action
    )
    with pytest.raises(PlanDefinitionError, match=rf"render\.gate\.{action}.*action.*{rule}"):
        builder.build("render")


def test_derived_gate_id_collision_wins_before_unknown_references():
    adapter = Adapter()
    builder = PlanBuilder().transform("render", using=adapter, source="input")
    builder.validate("a", using=adapter, source="input")
    builder.gate("render.gate.a", action="missing", transform="render")
    with pytest.raises(PlanDefinitionError, match=r"render\.gate\.a.*duplicate"):
        builder.build("missing")


def test_authored_gates_are_added_alongside_derived_gates():
    adapter = Adapter()
    builder = PlanBuilder()
    assert builder.gate("z", action="a", transform="render") is builder
    assert builder.gate("b", action="a", transform="render") is builder
    builder.transform("render", using=adapter, source="input")
    builder.validate("a", using=adapter, source="input")
    plan = builder.build("render")
    assert set(plan.nodes["render"].gates) == {"render.gate.a", "z", "b"}
    assert plan.nodes["z"] == GateNode("z", "a")


@pytest.mark.parametrize(
    ("target", "rule"), [("missing", "unknown"), ("a", "port"), ("input", "port")]
)
def test_authored_gate_target_is_a_checked_transform_port(target, rule):
    builder = PlanBuilder().gate("gate", action="a", transform=target)
    builder.validate("a", using=Adapter(), source="input")
    with pytest.raises(PlanDefinitionError, match=rf"gate.*transform.*{rule}"):
        builder.build("a")


def test_authored_gate_action_obeys_group_ownership():
    adapter = Adapter()
    builder = PlanBuilder().gate("gate", action="a", transform="render")
    builder.validate("a", using=adapter, source="input").all("group", children=["a"])
    builder.transform("render", using=adapter, source="input", require_valid=False)
    with pytest.raises(PlanDefinitionError, match=r"gate.*a.*outside its group"):
        builder.build("render")


@pytest.mark.parametrize("adapter", [object(), Adapter(""), Adapter(42)])
def test_adapter_id_is_required_and_must_be_a_nonempty_string(adapter):
    with pytest.raises(PlanDefinitionError, match=r"check.*adapter_id"):
        PlanBuilder().validate("check", source="input", using=adapter).build("check")


@pytest.mark.parametrize("digest", [42, b"digest"])
def test_present_config_digest_must_be_a_string(digest):
    selector = ConfiguredAdapter("xpath", digest)
    with pytest.raises(PlanDefinitionError, match=r"pick.*config_digest"):
        ProcessingPlan({"pick": SelectNode("pick", "input", selector)}, "pick")


def test_validate_plan_identity_treats_explicit_none_as_an_absent_digest():
    def build(adapter):
        return PlanBuilder().validate("check", source="input", using=adapter).build("check")

    assert build(ConfiguredAdapter("test", None)).identity == build(Adapter()).identity


def test_select_plan_identity_treats_explicit_none_as_an_absent_digest():
    def build(selector):
        return ProcessingPlan({"pick": SelectNode("pick", "input", selector)}, "pick")

    assert build(ConfiguredAdapter("xpath", None)).identity == build(Adapter("xpath")).identity


def test_plan_identity_uses_the_underlying_text_of_a_digest_subclass():
    class Digest(str):
        def __str__(self):
            return "different"

    def build(digest):
        selector = ConfiguredAdapter("xpath", digest)
        return ProcessingPlan({"pick": SelectNode("pick", "input", selector)}, "pick")

    assert build(Digest("digest")).identity == build("digest").identity
    assert build(Digest("digest")).identity != build("different").identity


def test_direct_plan_snapshots_mapping_and_computes_identity_once():
    adapter = Adapter()
    nodes = {"check": ValidateNode("check", "input", adapter)}
    plan = ProcessingPlan(nodes, "check")
    identity = plan.identity
    nodes.clear()
    adapter.adapter_id = "different"
    assert plan.nodes["check"].adapter is adapter
    assert plan.identity == identity
    assert plan.identity != ProcessingPlan(plan.nodes, "check").identity
    assert len(bytes.fromhex(identity)) == 32


def test_equivalent_builds_have_the_same_identity_in_any_declaration_order():
    def build(order):
        builder = PlanBuilder()
        for name in order:
            builder.validate(name, using=Adapter(), source="input")
        return builder.transform("render", using=Adapter(), source="input").build("render")

    first, second = build(["a", "b"]), build(["b", "a"])
    assert first.nodes["a"].adapter is not second.nodes["a"].adapter
    assert first.identity == second.identity


def test_node_table_is_sorted_in_builder_and_direct_plans():
    plan = (
        PlanBuilder()
        .validate("z", source="input", using=Adapter())
        .validate("a", source="z", using=Adapter())
        .build("a")
    )
    direct = ProcessingPlan({"z": plan.nodes["z"], "a": plan.nodes["a"]}, "a")
    for graph in (plan, direct):
        assert list(graph.nodes) == list(dict(graph.nodes)) == ["a", "z"]
    assert plan.identity == direct.identity


def test_first_unknown_reference_is_independent_of_node_insertion_order():
    nodes = [ValidateNode("z", "missing-z", Adapter()), ValidateNode("a", "missing-a", Adapter())]
    for order in (nodes, nodes[::-1]):
        with pytest.raises(
            PlanDefinitionError, match=r"^'a': source references unknown node 'missing-a'$"
        ):
            ProcessingPlan({node.id: node for node in order}, "a")
        builder = PlanBuilder()
        for node in order:
            builder.validate(node.id, source=node.source, using=node.adapter)
        with pytest.raises(
            PlanDefinitionError, match=r"^'a': source references unknown node 'missing-a'$"
        ):
            builder.build("a")


def test_first_invalid_authored_gate_target_is_canonical():
    for order in (("z", "a"), ("a", "z")):
        builder = PlanBuilder().validate("check", source="input", using=Adapter())
        for name in order:
            builder.gate(name, action="check", transform=f"missing-{name}")
        with pytest.raises(
            PlanDefinitionError, match=r"^'a': transform references unknown node 'missing-a'$"
        ):
            builder.build("check")


def test_first_duplicate_id_and_first_key_mismatch_are_canonical():
    a = ValidateNode("a", "input", Adapter())
    z = ValidateNode("z", "input", Adapter())
    entries = [("alias-z", z), ("z", z), ("alias-a", a), ("a", a)]
    for order in (entries, entries[::-1]):
        with pytest.raises(PlanDefinitionError, match=r"^'a': duplicate node ID$"):
            ProcessingPlan(dict(order), "missing")
    aliases = entries[::2]
    for order in (aliases, aliases[::-1]):
        with pytest.raises(PlanDefinitionError, match=r"node table key 'alias-a' .* node ID 'a'"):
            ProcessingPlan(dict(order), "missing")


def test_wrong_node_type_is_reported_independently_of_insertion_order():
    entries = [("z", object()), ("a", object())]
    for order in (entries, entries[::-1]):
        with pytest.raises(TypeError, match=r"^'a': expected a processing plan node$"):
            ProcessingPlan(dict(order), "missing")


def test_derived_gate_collisions_report_the_same_first_id_in_either_transform_order():
    adapter = Adapter()
    for order in (("z", "a"), ("a", "z")):
        builder = PlanBuilder().validate("check", source="input", using=adapter)
        for name in order:
            builder.transform(name, source="input", using=adapter)
            builder.gate(f"{name}.gate.check", action="check", transform=name)
        with pytest.raises(PlanDefinitionError, match=r"^'a\.gate\.check': duplicate node ID$"):
            builder.build("missing")


def test_named_transform_inputs_use_plain_names_and_have_set_identity():
    adapter = Adapter()
    node = TransformNode(
        Name.RENDER, Name.INPUT, adapter, bindings=(Name.CHECK,), views=(Name.AUTHORED,)
    )
    assert node.bindings == ("check",)
    assert node.views == ("authored",)
    assert all(type(name) is str for name in (*node.bindings, *node.views))

    def build(bindings, views):
        base = {
            "va": ValidateNode("va", "input", adapter),
            "vb": ValidateNode("vb", "input", adapter),
            "ba": BindNode("ba", "va", adapter),
            "bb": BindNode("bb", "vb", adapter),
            "sa": SinkNode("sa", "ba", adapter, "out-a"),
            "sb": SinkNode("sb", "bb", adapter, "out-b"),
        }
        transform = replace(node, bindings=bindings, views=views)
        return ProcessingPlan(base | {"render": transform}, "render").identity

    reference = build(("ba", "bb"), ("va", "vb"))
    assert reference == build(("bb", "ba"), ("va", "vb"))
    assert reference == build(("ba", "bb"), ("vb", "va"))
    assert reference != build(("ba",), ("va", "vb"))
    assert reference != build(("ba", "bb"), ("va",))


def test_identity_is_independent_of_python_hash_seed():
    script = dedent(
        """
        import sys
        from pyxsd.pipeline import PlanBuilder

        assert not any(
            name.startswith("pyxsd.") and not name.startswith("pyxsd.pipeline")
            and name != "pyxsd.exceptions" for name in sys.modules
        )
        assert {name for name in sys.modules if name.startswith("pyxsd.pipeline.")} == {
            "pyxsd.pipeline.errors", "pyxsd.pipeline.plans",
        }

        class Adapter:
            adapter_id = "engine"

        builder = PlanBuilder()
        for action in {"first", "second", "third"}:
            builder.validate(action, source="input", using=Adapter())
        builder.transform("render", source="input", using=Adapter())
        print(builder.build("render").identity)
        """
    )
    identities = [
        subprocess.check_output(
            [sys.executable, "-c", script],
            env=os.environ | {"PYTHONHASHSEED": seed},
            text=True,
        ).strip()
        for seed in ("1", "2")
    ]
    assert identities[0] == identities[1]
    assert len(bytes.fromhex(identities[0])) == 32


@pytest.mark.parametrize("field", ["adapter_id", "config_digest"])
def test_identity_includes_selector_and_adapter_configuration(field):
    def build(selector, adapter):
        return (
            PlanBuilder()
            .select("pick", source="input", selector=selector)
            .validate("check", source="pick", using=adapter)
            .build("check")
            .identity
        )

    same = ConfiguredAdapter("same", "original")
    changed = ConfiguredAdapter("same", "original")
    setattr(changed, field, "changed")
    assert build(same, same) != build(changed, same)
    assert build(same, same) != build(same, changed)


def test_identity_preserves_child_and_alternative_order():
    def build(children, alternatives):
        adapter = Adapter()
        return (
            PlanBuilder()
            .validate("a", source="input", using=adapter)
            .validate("b", source="input", using=adapter)
            .validate("c", source="input", using=adapter)
            .first_valid("choice", children=children)
            .capability_fallback(
                "fallback", alternatives=alternatives, codes=["code"], capabilities=["cap"]
            )
            .build("fallback")
            .identity
        )

    original = build(["a", "b"], ["choice", "c"])
    assert original != build(["b", "a"], ["choice", "c"])
    assert original != build(["a", "b"], ["c", "choice"])


def test_identity_ignores_order_of_gates_codes_and_capabilities():
    def build(gates, codes, capabilities):
        adapter = Adapter()
        builder = PlanBuilder().transform(
            "render", source="input", using=adapter, require_valid=False
        )
        builder.validate("a", source="input", using=adapter)
        for gate in gates:
            builder.gate(gate, action="a", transform="render")
        builder.validate("b", source="render", using=adapter)
        return builder.capability_fallback(
            "fallback", alternatives=["b"], codes=codes, capabilities=capabilities
        ).build("fallback")

    first = build(["one", "two"], ["z", "a"], ["y", "b"])
    second = build(["two", "one"], ["a", "z"], ["b", "y"])
    assert set(first.nodes["render"].gates) == set(second.nodes["render"].gates) == {"one", "two"}
    assert first.identity == second.identity


def test_repeated_gate_references_have_the_same_set_identity():
    adapter = Adapter()
    nodes = {"gate": GateNode("gate", "check"), "check": ValidateNode("check", "input", adapter)}
    plain = TransformNode("render", "input", adapter, ("gate",))
    repeated = replace(plain, gates=("gate", "gate"))
    assert (
        ProcessingPlan(nodes | {"render": plain}, "render").identity
        == ProcessingPlan(nodes | {"render": repeated}, "render").identity
    )


def test_identity_distinguishes_astral_ids_from_surrogate_pairs():
    def identity(node_id):
        return (
            PlanBuilder().validate(node_id, source="input", using=Adapter()).build(node_id).identity
        )

    assert identity("\U0001f600") != identity("\ud83d\ude00")


def test_identity_includes_terminal_in_documented_canonical_payload():
    plan = (
        PlanBuilder()
        .validate("z", source="input", using=ConfiguredAdapter("configured", "\U0001f600"))
        .validate("a", source="input", using=Adapter("basic"))
        .first_valid("result", children=["z", "a"])
        .build("result")
    )
    without_terminal = {
        "nodes": [
            {"kind": "validate", "id": "a", "source": "input", "adapter": ["basic", None]},
            {"kind": "group", "id": "result", "mode": "first_valid", "children": ["z", "a"]},
            {
                "kind": "validate",
                "id": "z",
                "source": "input",
                "adapter": ["configured", "\U0001f600"],
            },
        ],
    }

    def digest(payload):
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()

    assert plan.identity == digest({**without_terminal, "terminal": "result"})
    assert plan.identity != digest(without_terminal)
