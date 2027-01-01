"""Catalog action compilation and the resulting D2 graph."""

from __future__ import annotations

from hashlib import sha256

import pytest

from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode
from pyxsd.catalog import Catalog, CatalogResourcePolicy, FileCatalogSource, ResourceCache
from pyxsd.catalog.overlays import ProfileOverlay
from pyxsd.catalog.records import ActionSpec, ProfileRecord
from pyxsd.catalog.resources import VerifiedResourceStore
from pyxsd.pipeline import BinaryFileSink, CallableTransform, JsonTextImporter, XsdBinding
from pyxsd.pipeline.actions import ActionAdapterRegistry, AssociationPlanCompiler, ProfileCompiler
from pyxsd.pipeline.errors import PlanDefinitionError
from pyxsd.pipeline.executor import execute_plan
from pyxsd.pipeline.plans import BindNode, CapabilityFallbackNode, GateNode, GroupNode, SinkNode
from pyxsd.pipeline.values import Validity
from pyxsd.remote import RemoteResourcePolicy

XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
    <xs:element name="root" type="xs:string"/>
</xs:schema>"""
RNG = b"""<element xmlns="http://relaxng.org/ns/structure/1.0" name="root"><text/></element>"""
RNC = b"element root { text }"
SCH = b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron">
  <phase id="chosen"><active pattern="extra"/></phase>
  <pattern id="extra"><rule context="root"><assert test="false()">extra</assert></rule></pattern>
</schema>"""
NVDL = b"""<rules xmlns="http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0">
  <anyNamespace><validate schema="base.xsd"/></anyNamespace>
</rules>"""
SOURCES = {
    "dtd": ("base.dtd", b"<!ELEMENT root EMPTY>"),
    "xsd": ("base.xsd", XSD),
    "rng": ("base.rng", RNG),
    "rnc": ("base.rnc", RNC),
    "schematron": ("base.sch", SCH),
    "nvdl": ("base.nvdl", NVDL),
    "json-schema": ("base.json", b'{"type": "object"}'),
}


@pytest.fixture
def action_policy(tmp_path):
    manifest = tmp_path / "catalog.toml"
    entries = []
    for language, (filename, contents) in SOURCES.items():
        (tmp_path / filename).write_bytes(contents)
        entries.append(f"""
[resources.{language}]
revision = "1"
path = "{filename}"
media_type = "application/octet-stream"
sha256 = "{sha256(contents).hexdigest()}"

[schemas.{language}]
revision = "1"
language = "{language}"
resource = "resource/{language}@1"
""")
    manifest.write_text(
        """
catalog_version = 1
manifest_id = "pipeline/test_actions/1"
namespace = "demo"
manifest_revision = "1"

[formats.doc]
revision = "1"
representation = "xdm-document"
media_type = "text/xml"

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[providers.direct]
revision = "1"
kind = "python"
distribution = "never-import-this"
entry_point = "never-import-this"
capabilities = ["render"]

[transforms.render]
revision = "1"
input = "format/doc@1"
output = "format/pdf@1"
provider = "provider/direct@1"
capability = "render"
required_bindings = ["typed"]
settings = {required_views = ["root-check"]}

[transforms.plain]
revision = "1"
input = "format/doc@1"
output = "format/pdf@1"
provider = "provider/direct@1"
capability = "render"
"""
        + "".join(entries),
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    return CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
    )


def profile(*actions, bindings=(), outputs=()):
    record = ProfileRecord(
        "demo",
        "invoice",
        "1",
        source_format="format/doc@1",
        actions=actions,
        bindings=bindings,
        outputs=outputs,
    )
    return ProfileOverlay(str(record.id), (), overlay_id="task-two").apply(record)


def validate(id="root-check", language="xsd", **options):
    return ActionSpec(id, "validate", {"schema": f"schema/{language}@1", **options})


def transform(id="render", record="render", **options):
    return ActionSpec(id, "transform", {"transform": f"transform/{record}@1", **options})


def test_standalone_profile_can_end_with_a_gate(action_policy, document_from_xml):
    document = document_from_xml(b"<root/>")
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(validate(), ActionSpec("ready", "gate", {"require": ["root-check"]})),
        document=document,
    )
    assert plan.terminal == "root-check"
    assert tuple(plan.nodes) == ("root-check",)


def test_profile_preserves_provenance_and_compiles_every_action_kind(
    action_policy, document_from_xml
):
    calls = []

    def importer(*, action):
        assert action.values["options"] == {"example": "data"}
        return JsonTextImporter()

    def binding(*, action, selector):
        assert selector is None and action.values["name"] == "typed"
        return XsdBinding()

    def provider(*, action, record, provider, settings, resource_policy):
        assert action.id == record.name == "render"
        assert provider.name == "direct"
        assert resource_policy is action_policy
        assert settings == {"required_views": ("root-check",), "format": "test"}
        return CallableTransform(lambda *args: pytest.fail("transform ran while compiling"))

    def sink(*, action, format, overwrite):
        calls.append((action.values["destination"], overwrite, format.media_type))
        return BinaryFileSink()

    plan = ProfileCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(
            importers={"json": importer},
            bindings={"typed-xsd": binding},
            transforms={"catalog:demo/provider/direct@1": provider},
            sinks={"binary": sink},
        ),
    ).compile(
        resolved := profile(
            ActionSpec(
                "read",
                "import",
                {"importer": "json", "select": "/root/data", "options": {"example": "data"}},
            ),
            validate("payload", "json-schema"),
            validate(),
            ActionSpec(
                "binding", "bind", {"from": "root-check", "adapter": "typed-xsd", "name": "typed"}
            ),
            ActionSpec("checks", "group", {"actions": (validate("second"),), "mode": "all"}),
            ActionSpec("ready", "gate", {"require": ["checks", "payload"]}),
            transform(output="pdf", settings={"format": "test"}, require_valid=False),
            ActionSpec(
                "deliver", "sink", {"input": "pdf", "destination": "file", "overwrite": False}
            ),
            bindings=("typed",),
            outputs=("pdf",),
        ),
        document=document_from_xml(b"<root><data>{}</data></root>"),
    )
    assert plan.terminal == "render"
    assert plan.nodes["payload"].source == "read"
    assert isinstance(plan.nodes["binding"], BindNode)
    assert plan.nodes["render"].bindings == ("binding",)
    assert plan.nodes["render"].views == ("root-check",)
    assert plan.nodes["checks"].children == ("second",)
    assert isinstance(plan.nodes["ready"], GateNode)
    assert tuple(plan.nodes[g].action for g in plan.nodes["render"].gates) == ("checks", "payload")
    assert isinstance(plan.nodes["deliver"], SinkNode)
    assert plan.nodes["deliver"].source == "render"
    assert calls == [("file", False, "application/pdf")]
    adapter = plan.nodes["root-check"].adapter
    assert adapter.profile is resolved and adapter.action is resolved.actions[2]
    assert str(adapter.record_id) == "catalog:demo/schema/xsd@1"
    assert str(adapter.resource_id) == "catalog:demo/resource/xsd@1"
    assert adapter.content_sha256 == sha256(XSD).hexdigest()


@pytest.mark.parametrize(
    ("language", "xml", "options", "validity"),
    [
        ("xsd", b"<root/>", {}, Validity.VALID),
        ("dtd", b"<root/>", {}, Validity.VALID),
        ("dtd", b"<root/>", {"root": "other"}, Validity.INVALID),
        ("dtd", b"<wrong/>", {}, Validity.INVALID),
        ("xsd", b"<root/>", {"xsd_version": "1.0"}, Validity.VALID),
        ("rng", b"<wrong/>", {}, Validity.INVALID),
        ("rnc", b"<root/>", {}, Validity.VALID),
        ("schematron", b"<root/>", {"phase": "chosen"}, Validity.INVALID),
        ("nvdl", b"<root/>", {}, Validity.VALID),
        ("nvdl", b"<wrong/>", {}, Validity.INVALID),
    ],
)
def test_built_in_schema_factories(
    action_policy, document_from_xml, language, xml, options, validity
):
    document = document_from_xml(xml)
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(validate(language=language, options=options)),
        document=document,
    )
    result = execute_plan(plan, document)
    assert result.validity is validity
    if language == "nvdl":
        assert result.native_reports["root-check"][0].native_reports


def test_dtd_profile_rejects_unknown_options(action_policy, document_from_xml):
    with pytest.raises(PlanDefinitionError, match=r"dtd.*unsupported"):
        ProfileCompiler(resource_policy=action_policy).compile(
            profile(validate(language="dtd", options={"unsafe": True})),
            document=document_from_xml(b"<root/>"),
        )


def test_dtd_factory_rejects_extensions(action_policy, document_from_xml):
    from pyxsd import Extensions
    from pyxsd.resource_policy import ResourceData

    factory = ActionAdapterRegistry().schemas["dtd"]
    inputs = {
        "resource": ResourceData("base.dtd", SOURCES["dtd"][1]),
        "options": {},
        "resource_policy": action_policy,
        "document": document_from_xml(b"<root/>"),
    }
    with pytest.raises(PlanDefinitionError, match="extensions"):
        factory(**inputs, extensions=Extensions())
    assert factory(**inputs).adapter_id == "pyxsd:validate/dtd"


def test_nvdl_dispatch_bound_to_compile_document(action_policy, document_from_xml):
    document = document_from_xml(b"<root/>")
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(validate(language="nvdl")),
        document=document,
    )
    from pyxsd.pipeline.errors import AdapterExecutionError, PipelineExecutionError

    with pytest.raises(PipelineExecutionError) as error:
        execute_plan(plan, document_from_xml(b"<root/>"))
    assert isinstance(error.value.cause, AdapterExecutionError)
    assert error.value.cause.reason == "document"


def test_fallback_uses_ordered_children_and_explicit_capabilities(action_policy, document_from_xml):
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(
            ActionSpec(
                "choose",
                "group",
                {
                    "actions": (validate("first"), validate("second")),
                    "mode": "capability_fallback",
                    "capability_fallback": {
                        "codes": ["unavailable"],
                        "capabilities": ["validate.xsd"],
                    },
                },
            )
        ),
        document=document_from_xml(b"<root/>"),
    )
    fallback = plan.nodes[plan.terminal]
    assert isinstance(fallback, CapabilityFallbackNode)
    assert fallback.alternatives == ("first", "second")
    assert fallback.codes == ("unavailable",)
    assert fallback.capabilities == ("validate.xsd",)


@pytest.mark.parametrize("mode", ["all", "any", "first_valid"])
def test_group_modes_preserve_declared_order(action_policy, document_from_xml, mode):
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(
            ActionSpec("checks", "group", {"mode": mode, "actions": (validate("z"), validate("a"))})
        ),
        document=document_from_xml(b"<root/>"),
    )
    group = plan.nodes["checks"]
    assert isinstance(group, GroupNode)
    assert group.mode.name.lower() == mode
    assert group.children == ("z", "a")


@pytest.mark.parametrize(
    ("actions", "match"),
    [
        ((validate(language="missing"),), "schema/missing"),
        ((ActionSpec("i", "import", {"importer": "missing"}),), "importer.*missing"),
        (
            (validate(), ActionSpec("b", "bind", {"from": "root-check", "adapter": "missing"})),
            "binding adapter.*missing",
        ),
        ((transform(record="plain"),), "provider.*direct"),
        (
            (ActionSpec("s", "sink", {"input": "input", "destination": "file"}),),
            "sink.*xdm-document",
        ),
        ((ActionSpec("b", "bind", {"from": "absent"}),), "absent"),
        ((transform("one", "plain", input="two"), transform("two", "plain", input="one")), "cycle"),
        (
            (
                ActionSpec("g", "group", {"actions": (validate(),)}),
                ActionSpec("b", "bind", {"from": "root-check"}),
            ),
            "outside its group",
        ),
        (
            (
                ActionSpec(
                    "g",
                    "group",
                    {
                        "actions": (validate(),),
                        "mode": "capability_fallback",
                        "capability_fallback": {"codes": "unavailable"},
                    },
                ),
            ),
            "capability_fallback",
        ),
        (
            (
                ActionSpec(
                    "g",
                    "group",
                    {
                        "actions": (validate(),),
                        "capability_fallback": {
                            "codes": "unavailable",
                            "capabilities": ["xsd"],
                        },
                    },
                ),
            ),
            "fallback.codes must be a list",
        ),
        (
            (
                ActionSpec(
                    "g",
                    "group",
                    {"actions": (validate(),), "mode": "all", "capability_fallback": {}},
                ),
            ),
            "incompatible group",
        ),
        ((ActionSpec("g", "gate", {"require": ["absent"]}), transform(record="plain")), "absent"),
        (
            (ActionSpec("g", "gate", {"require": []}), transform(record="plain")),
            "at least one name",
        ),
        ((transform(record="plain", require_valid="auto"),), "require_valid"),
        ((transform(),), "binding.*typed"),
        (
            (
                ActionSpec("binding", "bind", {"from": "check", "name": "typed"}),
                validate("check"),
                transform(),
            ),
            "view.*root-check",
        ),
        (
            (validate("check"), ActionSpec("s", "sink", {"input": "check", "destination": "file"})),
            "sink.*check",
        ),
        ((validate(language="nvdl", select="/root"),), "nvdl.*select"),
        ((validate(options={"xsd_version": "9.0"}),), "xsd_version"),
        ((validate(options={"xsd_version": False}),), "mistyped schema option"),
        ((validate(options={"overlay": "inject.py"}),), "unsupported.*overlay"),
        ((ActionSpec("bad", "validate", {"schema": "format/doc@1"}),), "not a SchemaRecord"),
        (
            (validate(language="schematron"), ActionSpec("bound", "bind", {"from": "root-check"})),
            "binding adapter.*schematron",
        ),
        (
            (validate(), ActionSpec("bound", "bind", {"from": "root-check", "select": "/root"})),
            "native binding does not accept select",
        ),
        (
            (
                validate(),
                ActionSpec("one", "bind", {"from": "root-check", "name": "dup"}),
                ActionSpec("two", "bind", {"from": "root-check", "name": "dup"}),
            ),
            "duplicate binding",
        ),
        ((transform(record="plain", output="input"),), "duplicate output"),
        (
            (transform(record="plain", output="pdf"), transform("second", "plain", output="pdf")),
            "duplicate output",
        ),
        ((transform(record="plain", output="root-check"), validate()), "duplicate output"),
        (
            (transform(record="plain", output="pdf"), transform("second", "plain", input="pdf")),
            "input format.*does not match",
        ),
        ((ActionSpec("read", "import", {"importer": "json"}), validate()), "independent actions"),
    ],
)
def test_invalid_profile_references(action_policy, document_from_xml, actions, match):
    transforms = (
        {}
        if match == "provider.*direct"
        else {
            "catalog:demo/provider/direct@1": lambda **_: CallableTransform(
                lambda *args: pytest.fail("compile must not execute a transform"),
            ),
        }
    )
    compiler = ProfileCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(
            importers={"json": lambda **_: JsonTextImporter()}, transforms=transforms
        ),
    )
    with pytest.raises(PlanDefinitionError, match=match):
        compiler.compile(profile(*actions), document=document_from_xml(b"<root/>"))


def test_output_names_must_be_declared_and_destinations_are_unique(
    action_policy, document_from_xml
):
    def provider(**kwargs):
        return CallableTransform(lambda *args: pytest.fail("compile must not execute a transform"))

    def sink(**kwargs):
        return BinaryFileSink()

    compiler = ProfileCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(
            transforms={"catalog:demo/provider/direct@1": provider},
            sinks={"binary": sink},
        ),
    )
    document = document_from_xml(b"<root/>")
    with pytest.raises(PlanDefinitionError, match=r"undeclared.*other"):
        compiler.compile(
            profile(transform(record="plain", output="other"), outputs=("pdf",)), document=document
        )
    with pytest.raises(PlanDefinitionError, match="share destination key 'file'"):
        action = transform(record="plain", output="pdf")
        sinks = [
            ActionSpec(id, "sink", {"input": "pdf", "destination": "file"})
            for id in ("first", "second")
        ]
        compiler.compile(profile(action, *sinks), document=document)


@pytest.mark.parametrize(
    ("declared", "match"),
    [
        ({"outputs": ("missing",)}, "output 'missing' has no transform"),
        ({"bindings": ("missing",)}, "binding 'missing' has no bind action"),
    ],
)
def test_declared_ports_require_a_producer(action_policy, document_from_xml, declared, match):
    with pytest.raises(PlanDefinitionError, match=match):
        ProfileCompiler(resource_policy=action_policy).compile(
            profile(validate(), **declared),
            document=document_from_xml(b"<root/>"),
        )


@pytest.mark.parametrize(
    "format_kwargs",
    [
        {"catalog_id": "catalog:demo/format/pdf@1"},
        {"representation": "binary"},
    ],
)
def test_explicit_runtime_format_must_match_profile(
    action_policy, document_from_xml, format_kwargs
):
    from pyxsd.pipeline import FormatRef, PipelineDocument

    original = document_from_xml(b"<root/>")
    document = PipelineDocument(
        original.xdm, FormatRef("text/xml", **format_kwargs), provenance=original.provenance
    )
    with pytest.raises(PlanDefinitionError, match="document format does not match"):
        ProfileCompiler(resource_policy=action_policy).compile(
            profile(validate()), document=document
        )


@pytest.mark.parametrize("gate", [True, "root-check"])
def test_default_or_named_gate_does_not_consume_optional_validation(
    action_policy,
    document_from_xml,
    gate,
):
    def provider(*, action, **kwargs):
        return CallableTransform(
            lambda value: value.document.replace_xdm(
                value.document.xdm,
                action_id=action.id,
            )
        )

    document = document_from_xml(b"<root/>")
    compiler = ProfileCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(transforms={"catalog:demo/provider/direct@1": provider}),
    )
    plan = compiler.compile(
        profile(
            validate(),
            validate("optional", "schematron", required=False),
            transform(record="plain", require_valid=gate),
        ),
        document=document,
    )
    assert plan.nodes["render"].gates == ("render.gate.root-check",)
    assert plan.nodes[plan.terminal].children == ("optional", "render.completion")
    result = execute_plan(plan, document)
    assert result.final_document.provenance.action_id == "render"
    assert result.validity is Validity.INVALID


def test_transform_receives_typed_binding_by_declared_name(action_policy, document_from_xml):
    def provider(*, action, **kwargs):
        def run(value):
            assert tuple(value.bindings) == ("typed",)
            assert value.bindings["typed"].name == "typed"
            assert value.bindings["typed"].source_action == "root-check"
            assert value.validated_views["root-check"].source is value.document.provenance
            return value.document.replace_xdm(value.document.xdm, action_id=action.id)

        return CallableTransform(run)

    document = document_from_xml(b"<root/>")
    plan = ProfileCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(transforms={"catalog:demo/provider/direct@1": provider}),
    ).compile(
        profile(
            validate(),
            ActionSpec("bound", "bind", {"from": "root-check", "name": "typed"}),
            transform(),
        ),
        document=document,
    )
    assert execute_plan(plan, document).final_document.provenance.action_id == "render"


@pytest.mark.parametrize(
    ("checks", "xml", "count", "validity", "executed"),
    [
        ((), b"<root/>", 2, Validity.NOT_EVALUATED, ("preview", "publish")),
        ((validate(),), b"<root/>", 2, Validity.VALID, ("root-check", "preview", "publish")),
        ((validate(),), b"<wrong/>", 2, Validity.INVALID, ("root-check",)),
        ((), b"<root/>", 1, Validity.NOT_EVALUATED, ("preview",)),
    ],
)
def test_profile_transform_completion_does_not_invent_validation(
    action_policy, document_from_xml, checks, xml, count, validity, executed
):
    def provider(*, action, **kwargs):
        return CallableTransform(
            lambda value: value.document.replace_xdm(value.document.xdm, action_id=action.id)
        )

    document = document_from_xml(xml)
    transforms = (transform("preview", "plain"), transform("publish", "plain"))[:count]
    plan = ProfileCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(transforms={"catalog:demo/provider/direct@1": provider}),
    ).compile(profile(*checks, *transforms), document=document)

    result = execute_plan(plan, document)
    assert result.validity is validity
    authored = {action.id for action in (*checks, *transforms)}
    assert tuple(action for action in result.execution_order if action in authored) == executed
    if count == 2:
        assert result.actions[plan.terminal].validity is Validity.NOT_EVALUATED


@pytest.mark.parametrize(
    ("schema", "validity"), [("base.xsd", Validity.VALID), ("base.sch", Validity.INVALID)]
)
def test_association_validation_determines_validity_with_independent_profile_transforms(
    action_policy, document_from_xml, tmp_path, schema, validity
):
    def provider(*, action, **kwargs):
        return CallableTransform(
            lambda value: value.document.replace_xdm(value.document.xdm, action_id=action.id)
        )

    uri = (tmp_path / schema).as_uri()
    document = document_from_xml(f'<?xml-model href="{uri}"?><root/>'.encode())
    program = AssociationCompiler(resource_policy=action_policy).compile(
        document,
        profile=profile(transform("preview", "plain"), transform("publish", "plain")),
        settings=AssociationSettings(hints=HintMode.ADDITIVE),
    )
    (validation,) = program.validations
    plan = AssociationPlanCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(transforms={"catalog:demo/provider/direct@1": provider}),
    ).compile(program, document=document)

    result = execute_plan(plan, document)
    assert result.validity is validity
    assert result.actions[validation.id].validity is validity
    assert "preview" in result.execution_order and "publish" in result.execution_order


def test_relaxng_binding_uses_default_adapter(action_policy, document_from_xml):
    document = document_from_xml(b"<root/>")
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(
            validate(language="rng"),
            ActionSpec("bound", "bind", {"from": "root-check"}),
        ),
        document=document,
    )
    assert execute_plan(plan, document).bindings["bound"].source_action == "root-check"


def test_profile_with_independent_validations_and_bind_compiles_and_runs(
    action_policy, document_from_xml
):
    document = document_from_xml(b"<root/>")
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(
            validate(),
            validate("second-check"),
            ActionSpec("bound", "bind", {"from": "root-check", "name": "typed"}),
            bindings=("typed",),
        ),
        document=document,
    )
    assert plan.terminal == "profile.actions"
    assert isinstance(plan.nodes[plan.terminal], GroupNode)
    assert plan.nodes[plan.terminal].children == ("second-check", "bound")

    result = execute_plan(plan, document)
    assert result.validity is Validity.VALID
    assert result.actions["root-check"].validity is Validity.VALID
    assert result.actions["second-check"].validity is Validity.VALID
    assert result.bindings["bound"].source_action == "root-check"

    invalid_plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(
            validate(),
            validate("second-check", language="schematron"),
            ActionSpec("bound", "bind", {"from": "root-check", "name": "typed"}),
            bindings=("typed",),
        ),
        document=document,
    )
    invalid = execute_plan(invalid_plan, document)
    assert invalid.validity is Validity.INVALID
    assert invalid.actions["second-check"].validity is Validity.INVALID
    assert invalid.bindings["bound"].source_action == "root-check"


def test_group_with_only_a_bind_child_keeps_overall_validity(action_policy, document_from_xml):
    document = document_from_xml(b"<root/>")
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(
            validate(),
            ActionSpec(
                "grouped",
                "group",
                {
                    "mode": "all",
                    "actions": (
                        ActionSpec("bound", "bind", {"from": "root-check", "name": "typed"}),
                    ),
                },
            ),
            bindings=("typed",),
        ),
        document=document,
    )
    result = execute_plan(plan, document)
    assert result.validity is Validity.VALID
    assert result.bindings["bound"].source_action == "root-check"


def test_schematron_factory_forwards_phase_option(action_policy, document_from_xml):
    from pyxsd.pipeline.actions import _schematron
    from pyxsd.resource_policy import ResourceData

    document = document_from_xml(b"<root/>")
    validator = _schematron(
        resource=ResourceData("base.sch", SCH),
        options={
            "phase": "chosen",
            "advisory_flags": True,
            "limits": {"execution": {"max_annotations": 5}},
        },
        resource_policy=action_policy,
        document=document,
    )
    assert validator._options == (("phase", "chosen"),)
    assert validator._advisory_flags is True
    assert validator._limits.execution.max_annotations == 5


def test_schematron_limits_table_parsing():
    from pyxsd.pipeline.actions import _schematron_limits
    from pyxsd.schematron.limits import SchematronValidationLimits
    from pyxsd.xslt.runtime.frames import ExecutionLimits

    with pytest.raises(PlanDefinitionError, match="must be a table"):
        _schematron_limits(None)
    empty = _schematron_limits({})
    assert isinstance(empty, SchematronValidationLimits)
    assert empty.max_outcomes is None and empty.execution == ExecutionLimits()
    parsed = _schematron_limits(
        {"max_outcomes": 3, "execution": {"max_annotations": 5, "max_steps": 7}}
    )
    assert parsed.max_outcomes == 3
    assert parsed.execution.max_annotations == 5
    assert parsed.execution.max_steps == 7
    for value, message in [
        ("nope", "must be a table"),
        ({"bogus": 1}, "unknown budget"),
        ({"execution": "nope"}, "execution must be a table"),
        ({"execution": {"bogus": 1}}, "unknown budget"),
        ({"max_outcomes": -1}, "non-negative integer"),
        ({"max_outcomes": None}, "non-negative integer"),
        ({"execution": None}, "execution must be a table"),
        ({"execution": {"max_annotations": True}}, "non-negative integer"),
        ({"execution": {"max_annotations": 0}}, "limits.execution"),
    ]:
        with pytest.raises(PlanDefinitionError, match=message.replace("(", r"\(")):
            _schematron_limits(value)


def test_validate_selector_and_generated_ids_do_not_replace_actions(
    action_policy, document_from_xml
):
    document = document_from_xml(b"<root/>")
    plan = ProfileCompiler(resource_policy=action_policy).compile(
        profile(
            validate("checked", select="/root"),
            validate("checked.select", select="/nothing", required=False),
        ),
        document=document,
    )
    assert plan.nodes["checked"].source == "_checked.select"
    result = execute_plan(plan, document)
    assert result.actions["checked"].validity is Validity.VALID
    assert result.actions["checked.select"].validity is Validity.NOT_EVALUATED


def test_profile_archive_schema_without_entry_pin_uses_selected_member_digest(
    tmp_path, document_from_xml
):
    import io
    import zipfile

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("dir/main.xsd", XSD)
    archive_bytes = archive.getvalue()
    (tmp_path / "schema.zip").write_bytes(archive_bytes)
    manifest = tmp_path / "archive-profile.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "pipeline/test_actions/archive"
namespace = "demo"
manifest_revision = "1"

[formats.doc]
revision = "1"
representation = "xdm-document"
media_type = "text/xml"

[resources.archive]
revision = "1"
path = "schema.zip"
media_type = "application/zip"
sha256 = "{sha256(archive_bytes).hexdigest()}"
archive_entry = "dir/main.xsd"

[schemas.archive]
revision = "1"
language = "xsd"
resource = "resource/archive@1"
""",
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
    )
    document = document_from_xml(b"<root>ok</root>")
    plan = ProfileCompiler(resource_policy=policy).compile(
        profile(ActionSpec("root-check", "validate", {"schema": "schema/archive@1"})),
        document=document,
    )
    adapter = plan.nodes["root-check"].adapter
    assert adapter.content_sha256 == sha256(XSD).hexdigest()
    assert adapter.content_sha256 != sha256(archive_bytes).hexdigest()
    assert adapter.resolved_uri == str((tmp_path / "schema.zip").resolve())
    assert execute_plan(plan, document).validity is Validity.VALID


def test_profile_remote_archive_schema_uses_member_uri_and_digest(tmp_path, document_from_xml):
    import io
    import zipfile

    from tests.test_remote_policy import FakeTransport, Resolver, response

    from pyxsd.catalog import ResourceLimits
    from pyxsd.catalog.settings import FetchMode

    origin = "https://a.example"
    url = f"{origin}/schema.zip"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("dir/main.xsd", XSD)
    archive_bytes = archive.getvalue()
    manifest = tmp_path / "remote-archive-profile.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "pipeline/test_actions/remote-archive"
namespace = "demo"
manifest_revision = "1"

[formats.doc]
revision = "1"
representation = "xdm-document"
media_type = "text/xml"

[resources.archive]
revision = "1"
url = "{url}"
media_type = "application/zip"
sha256 = "{sha256(archive_bytes).hexdigest()}"
archive_entry = "dir/main.xsd"

[schemas.archive]
revision = "1"
language = "xsd"
resource = "resource/archive@1"
""",
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "remote-cache"), ResourceLimits())
    transport = FakeTransport({url: response(url, archive_bytes)})
    seed = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(
            transport=transport,
            resolver=Resolver(),
            allowed_origins=[origin],
        ),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
    )
    catalog.fetch(["catalog:demo/resource/archive@1"], store, seed)
    policy = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )
    document = document_from_xml(b"<root>ok</root>")
    plan = ProfileCompiler(resource_policy=policy).compile(
        profile(ActionSpec("root-check", "validate", {"schema": "schema/archive@1"})),
        document=document,
    )
    adapter = plan.nodes["root-check"].adapter
    assert adapter.content_sha256 == sha256(XSD).hexdigest()
    assert adapter.resolved_uri == f"{origin}/dir/main.xsd#catalog:demo/resource/archive@1"
    assert execute_plan(plan, document).validity is Validity.VALID


def test_schema_overrides_use_verified_bytes_and_effective_options(
    action_policy, document_from_xml
):
    from pyxsd.pipeline import XsdValidator
    from pyxsd.schema import Schema

    def schema(*, resource, options, resource_policy, document):
        assert resource.content == XSD
        assert options == {"xsd_version": "1.0"}
        return XsdValidator(
            Schema.compile(
                str(action_policy.catalog.get("catalog:demo/resource/xsd@1").id),
                resource_policy=resource_policy,
            )
        )

    document = document_from_xml(b"<root/>")
    compiler = ProfileCompiler(
        resource_policy=action_policy,
        actions=ActionAdapterRegistry(schemas={"xsd": schema}),
    )
    plan = compiler.compile(profile(validate(options={"xsd_version": "1.0"})), document=document)
    assert execute_plan(plan, document).validity is Validity.VALID


def test_effective_schema_options_change_plan_identity(action_policy, document_from_xml):
    compiler = ProfileCompiler(resource_policy=action_policy)
    document = document_from_xml(b"<root/>")
    default = compiler.compile(profile(validate()), document=document)
    override = compiler.compile(
        profile(validate(options={"xsd_version": "1.0"})), document=document
    )
    assert default.identity != override.identity
