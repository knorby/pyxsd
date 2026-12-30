"""Extension selections bind once and gate output with the effective verdict."""

from __future__ import annotations

import tomllib
from hashlib import sha256
from io import StringIO

import pytest
from tests.catalog.test_extension_inventory import collection_entry, manifest_text

from pyxsd import ExtensionPolicy, Extensions, operation, validation_rule
from pyxsd.catalog import (
    Catalog,
    CatalogId,
    CatalogResourcePolicy,
    ExtensionGrant,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.extension_validation import ExtensionValidation
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    AdapterInput,
    BindingView,
    Destination,
    DocumentProvenance,
    FormatRef,
    JsonSchemaValidator,
    JsonTextImporter,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    PlanDefinitionError,
    RelaxNgBinding,
    RelaxNgValidator,
    SinkReceipt,
    SourceRef,
    ValidatedXdmView,
    Validity,
    XsdBinding,
    XsdValidator,
    YamlImportAdapter,
)
from pyxsd.pipeline.actions import ActionAdapterRegistry
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.schema import Schema
from pyxsd.validation import IssueSeverity, ValidationIssue
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import XdmDocument

XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:complexType name="Rect"/>
  <xs:element name="rect" type="Rect"/>
</xs:schema>"""
FORMAT = FormatRef(
    "application/octet-stream",
    catalog_id="catalog:demo/format/data@1",
    representation="xdm-document",
)
CONVERTED = FormatRef(
    "application/octet-stream",
    catalog_id="catalog:demo/format/converted@1",
    representation="xdm-document",
)
KEY = "demo:svg@1"


class Rectangle:
    @operation
    def area(self) -> int:
        """Return fixture area."""
        return 12


def _builder(*, rule_error=False):
    origin, revision = KEY.split("@")
    extensions = Extensions(collection=origin, revision=revision)
    extensions.for_type("Rect", mixin=Rectangle)

    @validation_rule("shape", requires="lexical")
    def shape(document):
        if rule_error:
            return [ValidationIssue(IssueSeverity.ERROR, "bad-shape", "Bad shape")]
        return ()

    extensions.for_document(shape)

    class Missing:
        @validation_rule("missing", requires="lexical")
        def check(self):
            return ()

    extensions.for_occurrence("/missing", mixin=Missing)
    return extensions


def _catalog(
    tmp_path,
    *,
    rule_error=False,
    extension_validation="enforce",
    selected=True,
    missing_required=False,
    policy_override=None,
):
    inventory = tomllib.loads(_builder(rule_error=rule_error).describe().to_manifest())
    collection = collection_entry(
        name="svg",
        revision="1",
        target="schema/s@1",
        binding="xsd",
        supplier="demo-dist",
        entry_point="shapes",
        inventory=inventory,
    )
    policy = {"collections": [KEY], "extension_validation": extension_validation}
    if missing_required:
        policy["rule_ids"] = ["missing"]
    if policy_override is not None:
        policy = policy_override
    payload = {
        "collections": [collection],
        "selections": (
            [{"owner": "catalog:demo/profile/p@1", "action": "check", "policy": policy}]
            if selected
            else []
        ),
    }
    text = manifest_text(payload).replace("a" * 64, sha256(XSD.encode()).hexdigest())
    text = text.replace('representation = "xdm-map"', 'representation = "xdm-document"')
    text = text.replace(
        '  { id = "gate", kind = "gate", require = ["check"] },\n]',
        '  { id = "render", kind = "transform", transform = "transform/t@1" },\n'
        '  { id = "deliver", kind = "sink", input = "render", destination = "out" },\n'
        '  { id = "write-doc", kind = "sink", input = "bind-doc", destination = "doc" },\n'
        '  { id = "gate", kind = "gate", require = ["check"] },\n]',
    )
    text = text.replace(
        'capability = "convert"\n\n[providers.p]',
        'capability = "convert"\nrequired_bindings = ["doc"]\n\n[providers.p]',
    )
    text = text.replace(
        '[formulas.f]\nrevision = "1"', '[formulas.f]\nprofile = "profile/p@1"\nrevision = "1"'
    )
    text = text.replace(
        '[formulas.f]\nprofile = "profile/p@1"\nrevision = "1"\n'
        'input = "format/data@1"\noutput = "format/data@1"',
        '[formulas.f]\nprofile = "profile/p@1"\nrevision = "1"\n'
        'input = "format/data@1"\noutput = "format/converted@1"',
    )
    text = text.replace(
        '[transforms.t]\nrevision = "1"\ninput = "format/data@1"\noutput = "format/data@1"',
        '[formats.converted]\nrevision = "1"\nrepresentation = "xdm-document"\n\n'
        '[transforms.t]\nrevision = "1"\n'
        'input = "format/data@1"\noutput = "format/converted@1"',
    )
    root = tmp_path / f"case-{len(list(tmp_path.glob('case-*')))}"
    root.mkdir()
    path = root / "catalog.toml"
    path.write_text(text, encoding="utf-8")
    (root / "schema.xsd").write_text(XSD, encoding="ascii")
    source = FileCatalogSource(path)
    catalog = Catalog.load([source])
    return Catalog.load(
        [source],
        extension_grants=(
            ExtensionGrant(catalog, KEY, factory=lambda: _builder(rule_error=rule_error)),
        ),
    )


def _policy(catalog, tmp_path):
    return CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(),
        store=VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
    )


class RecordingTransform:
    adapter_id = "test.render"
    config_digest = None

    def __init__(self):
        self.calls = []

    def transform(self, input, context):
        self.calls.append(context.action_id)
        return input.document.replace_xdm(input.document.xdm, action_id=context.action_id)


class RecordingSink:
    adapter_id = "test.write"
    config_digest = None

    def __init__(self):
        self.calls = []

    def write(self, artifact, destination, context):
        self.calls.append((artifact, destination, context.action_id))
        return SinkReceipt(context.action_id, context.destination_key)


def _pipeline(
    tmp_path,
    *,
    rule_error=False,
    selected=True,
    providers=None,
    transform=None,
    sink=None,
    **kwargs,
):
    catalog = _catalog(tmp_path, rule_error=rule_error, selected=selected, **kwargs)
    transform = transform or RecordingTransform()
    sink = sink or RecordingSink()
    actions = ActionAdapterRegistry(
        transforms={"catalog:demo/provider/p@1": lambda **_: transform},
        sinks={"xdm-document": lambda **_: sink},
    )
    pipeline = Pipeline(
        catalog=catalog,
        providers=providers,
        actions=actions,
        resource_policy=_policy(catalog, tmp_path),
    )
    return pipeline, transform, sink, catalog


def _document(xml=b"<rect/>"):
    return PipelineDocument(
        (XdmDocument.parse(xml),),
        FORMAT,
        provenance=DocumentProvenance(SourceRef("input.xml")),
    )


@pytest.mark.parametrize(
    ("binder_type", "validator_type", "fixture"),
    [
        (XsdBinding, XsdValidator, "xsd"),
        (RelaxNgBinding, RelaxNgValidator, "relaxng"),
    ],
)
def test_validate_then_bind_once(
    request, monkeypatch, binder_type, validator_type, fixture, source_document
):
    schema = request.getfixturevalue(fixture)
    bind_tree = type(schema)._bind_result_tree
    calls = []

    def count_bind(self, element, *, capture):
        calls.append(capture)
        return bind_tree(self, element, capture=capture)

    monkeypatch.setattr(type(schema), "_bind_result_tree", count_bind)
    outcome = validator_type(schema).validate(
        AdapterInput(source_document), AdapterContext("validate")
    )
    assert len(calls) == 1
    assert isinstance(outcome.validation, ExtensionValidation)
    binding = binder_type().bind(
        AdapterInput(source_document, view=outcome.validated_view), AdapterContext("bind")
    )
    assert binding.bound_document is outcome.native_document
    assert binding.value is binding.bound_document.root
    assert calls == [True]
    assert binding.validated_view is outcome.validated_view


@pytest.mark.parametrize(
    ("binder_type", "validator_type", "fixture"),
    [
        (XsdBinding, XsdValidator, "xsd"),
        (RelaxNgBinding, RelaxNgValidator, "relaxng"),
    ],
)
def test_bind_rejects_stale_foreign_wrong_schema_and_unchecked_evidence(
    request, binder_type, validator_type, fixture, source_document, invalid_document
):
    schema = request.getfixturevalue(fixture)
    outcome = validator_type(schema).validate(
        AdapterInput(source_document), AdapterContext("validate")
    )
    view = outcome.validated_view

    # Foreign view from another document.
    with pytest.raises(AdapterExecutionError) as caught:
        binder_type().bind(AdapterInput(invalid_document, view=view), AdapterContext("bind"))
    assert caught.value.reason == "view"

    # Wrong schema evidence with a matching view source and xdm.
    other_value = request.getfixturevalue("relaxng" if fixture == "xsd" else "xsd")
    with pytest.raises(AdapterExecutionError) as caught:
        binder_type().bind(
            AdapterInput(
                source_document,
                view=ValidatedXdmView("validate", view.xdm, view.source, schema_pool=other_value),
            ),
            AdapterContext("bind"),
        )
    assert caught.value.reason == "view"

    # A checked handle whose schema differs from the view schema.
    if fixture == "xsd":
        from io import BytesIO

        other_handle_schema = Schema.compile(BytesIO(XSD.encode("ascii")))
        wrong = XsdValidator(other_handle_schema).validate(
            AdapterInput(source_document), AdapterContext("validate")
        )
        tampered = ValidatedXdmView(
            view.action_id,
            view.xdm,
            view.source,
            schema_pool=view.schema_pool,
            checked_document=wrong.native_document,
        )
        with pytest.raises(AdapterExecutionError) as caught:
            binder_type().bind(AdapterInput(source_document, view=tampered), AdapterContext("bind"))
        assert caught.value.reason == "view"

    # Invalid outcome keeps its partial document and root.
    invalid = validator_type(schema).validate(
        AdapterInput(invalid_document), AdapterContext("validate")
    )
    invalid_binding = binder_type().bind(
        AdapterInput(invalid_document, view=invalid.validated_view), AdapterContext("bind")
    )
    assert invalid_binding.bound_document is invalid.native_document
    assert invalid_binding.value is invalid_binding.bound_document.root
    assert invalid_binding.validity is Validity.INVALID

    # Stale handle: replacing the attached root invalidates the capture.
    handle = outcome.native_document
    handle.root = object()
    with pytest.raises(AdapterExecutionError) as caught:
        binder_type().bind(AdapterInput(source_document, view=view), AdapterContext("bind"))
    assert caught.value.reason == "view"


def test_hand_built_view_stays_legacy_only_without_selected_behavior(document_from_xml):
    document = document_from_xml(b"<rect/>")
    schema = Schema.compile(StringIO(XSD))
    view = ValidatedXdmView("validate", document.tree, document.provenance, schema_pool=schema)
    binding = XsdBinding().bind(AdapterInput(document, view=view), AdapterContext("bind"))
    assert binding.value is not None
    assert binding.bound_document is not None
    assert binding.value is binding.bound_document.root

    selected = Schema.compile(StringIO(XSD), extensions=_builder())
    selected_view = ValidatedXdmView(
        "validate", document.tree, document.provenance, schema_pool=selected
    )
    with pytest.raises(AdapterExecutionError) as caught:
        XsdBinding().bind(AdapterInput(document, view=selected_view), AdapterContext("bind"))
    assert caught.value.reason == "view"


def test_enforced_rules_and_incomplete_checks_stop_profile_output(tmp_path):
    pipeline, transform, sink, _ = _pipeline(tmp_path, rule_error=True)
    document = _document()
    profile = CatalogId.parse("catalog:demo/profile/p@1")
    enforce = ExtensionPolicy(collections=(KEY,), extension_validation="enforce")
    plan = pipeline.compile(profile, document=document, extension_policy=enforce)
    result = pipeline.run(
        plan,
        document,
        destinations={"out": Destination(), "doc": Destination()},
    )
    assert result.validity is Validity.INVALID
    assert result.actions["check"].validity is Validity.INVALID
    assert transform.calls == []
    assert sink.calls == []
    assert result.outputs["deliver"].status == "blocked"
    assert result.outputs["write-doc"].status == "blocked"
    for action in result.actions.values():
        if action.node_id == "check":
            assert action.validations[0].base_valid is True
            assert action.validations[0].rules_valid is False
            assert action.validations[0].effective_valid is False

    # Report mode leaves output ungated but retains findings.
    report_pipeline, report_transform, report_sink, _ = _pipeline(
        tmp_path, rule_error=True, selected=False
    )
    report = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    report_plan = report_pipeline.compile(profile, document=document, extension_policy=report)
    report_result = report_pipeline.run(
        report_plan,
        document,
        destinations={"out": Destination(), "doc": Destination()},
    )
    assert report_result.actions["check"].validity is Validity.VALID
    assert report_transform.calls == ["render"]
    assert len(report_sink.calls) == 2

    # Missing mandatory occurrence is an operational gate failure, not invalidity.
    missing_pipeline, missing_transform, missing_sink, _ = _pipeline(
        tmp_path, missing_required=True
    )
    missing_plan = missing_pipeline.compile(profile, document=document)
    with pytest.raises(PipelineExecutionError) as caught:
        missing_pipeline.run(
            missing_plan,
            document,
            destinations={"out": Destination(), "doc": Destination()},
        )
    assert caught.value.action_id in {"render", "write-doc"}
    assert missing_transform.calls == []
    assert missing_sink.calls == []


def test_custom_factory_opts_into_selection_separately_from_native_options(tmp_path):
    catalog = _catalog(tmp_path, selected=False)
    document = _document()
    policy = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    seen = []

    def unprepared(*, resource, options, resource_policy, document):
        pytest.fail("unprepared factory must not run")

    from pyxsd.pipeline import ProfileCompiler

    compiler = ProfileCompiler(
        resource_policy=_policy(catalog, tmp_path),
        actions=ActionAdapterRegistry(schemas={"xsd": unprepared}),
    )
    from pyxsd.catalog.formulas import _profile_extensions
    from pyxsd.catalog.overlays import ProfileOverlay

    profile = catalog.get(CatalogId.parse("catalog:demo/profile/p@1"))
    resolved = ProfileOverlay(str(profile.id), (), overlay_id="pipeline").apply(profile)
    rows = _profile_extensions(catalog, resolved, policy)
    with pytest.raises(PlanDefinitionError, match="extension selection"):
        compiler.compile(resolved, document=document, extensions=rows)

    def prepared(*, resource, options, resource_policy, document, extensions=None):
        from io import BytesIO

        if extensions is not None:
            seen.append((extensions, options))
        from pyxsd.pipeline import XsdValidator
        from pyxsd.schema import Schema

        extra = {} if extensions is None else {"extensions": extensions}
        schema = Schema.compile(BytesIO(resource.content), **extra)
        return XsdValidator(schema)

    plan = ProfileCompiler(
        resource_policy=_policy(catalog, tmp_path),
        actions=ActionAdapterRegistry(
            schemas={"xsd": prepared},
            transforms={"catalog:demo/provider/p@1": lambda **_: RecordingTransform()},
            sinks={"xdm-document": lambda **_: RecordingSink()},
        ),
    ).compile(resolved, document=document, extensions=rows)
    assert plan.nodes["check"].adapter is not None
    assert seen
    assert seen[0][1] == {}
    assert isinstance(seen[0][0], Extensions)


def test_json_schema_attaches_selection_to_new_native_document(valid_occurrence):
    imported = JsonTextImporter().import_occurrence(valid_occurrence, AdapterContext("import"))
    extensions = Extensions(collection="demo", revision="1")

    @extensions.for_pointer("")
    class Root:
        @validation_rule("shape", requires="lexical")
        def check(self):
            return [ValidationIssue(IssueSeverity.ERROR, "bad-json", "Bad JSON")]

    from pyxsd.pipeline import ImportedOccurrence

    occurrence = ImportedOccurrence.from_occurrence(
        valid_occurrence, imported.document, action_id="import", native=imported.native
    )
    outcome = JsonSchemaValidator(
        {"type": "object"},
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce"),
    ).validate(
        AdapterInput(imported.document, occurrence=occurrence),
        AdapterContext("validate-json"),
    )
    assert outcome.validity is Validity.VALID
    assert outcome.native_document is not occurrence.native
    assert outcome.occurrence is occurrence
    assert occurrence.native is imported.native
    assert outcome.validation is outcome.native_document.validation
    assert outcome.validation.evaluated_count == 1
    assert outcome.validation.rules_valid is False
    assert (
        JsonSchemaValidator({"type": "object"}, extensions=extensions).config_digest
        != JsonSchemaValidator({"type": "object"}).config_digest
    )


def test_yaml_import_retains_selection_and_rule_report(valid_occurrence):
    extensions = Extensions(collection="demo", revision="1")

    @extensions.for_pointer("")
    class Root:
        @validation_rule("shape", requires="lexical")
        def check(self):
            return [ValidationIssue(IssueSeverity.ERROR, "bad-yaml", "Bad YAML")]

    from pyxsd.pipeline import Occurrence

    occurrence = Occurrence(
        XdmAtomic.string("a: 1\n"),
        "select",
        DocumentProvenance(SourceRef("input.xml")),
        0,
        None,
        None,
    )
    adapter = YamlImportAdapter(
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce"),
    )
    outcome = adapter.import_occurrence(occurrence, AdapterContext("import-yaml"))
    assert outcome.native.validation.evaluated_count == 1
    assert outcome.native.validation.rules_valid is False
    assert adapter.config_digest != YamlImportAdapter().config_digest

    json_adapter = JsonTextImporter(
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="report"),
    )
    json_occurrence = Occurrence(
        XdmAtomic.string('{"a": 1}'),
        "select",
        DocumentProvenance(SourceRef("input.xml")),
        0,
        None,
        None,
    )
    json_outcome = json_adapter.import_occurrence(json_occurrence, AdapterContext("import-json"))
    assert json_outcome.native.validation.evaluated_count == 1
    assert json_adapter.config_digest != JsonTextImporter().config_digest


def test_standards_profile_does_not_require_optional_suppliers(tmp_path):
    catalog = _catalog(tmp_path, selected=False)
    document = _document()
    pipeline = Pipeline(
        catalog=catalog,
        actions=ActionAdapterRegistry(
            transforms={"catalog:demo/provider/p@1": lambda **_: RecordingTransform()},
            sinks={"xdm-document": lambda **_: RecordingSink()},
        ),
        resource_policy=_policy(catalog, tmp_path),
    )
    plan = pipeline.compile(CatalogId.parse("catalog:demo/profile/p@1"), document=document)
    result = pipeline.run(
        plan,
        document,
        destinations={"out": Destination(), "doc": Destination()},
    )
    assert result.validity is Validity.VALID


class RouteProvider:
    def __init__(self, calls):
        self.calls = calls

    def probe(self, context):
        return ProviderProbe(
            context.provider_id, True, frozenset({"convert"}), "test", "1", {}, None
        )

    def supports_transport(self, transport, policy):
        return transport == "in-process"

    def transform(self, record, *, resources, context):
        calls = self.calls

        class Adapter:
            adapter_id = "test.route"
            config_digest = None

            def transform(self, input, context):
                calls.append(context.action_id)
                return input.document.replace_xdm(input.document.xdm, action_id=context.action_id)

        return Adapter()


def test_extended_formula_route_blocks_before_renderer(tmp_path):
    catalog = _catalog(tmp_path, rule_error=True)
    calls = []
    providers = ProviderRegistry(catalog=catalog, entry_points=lambda: ())
    provider = RouteProvider(calls)
    providers.register(catalog.get(CatalogId.parse("catalog:demo/provider/p@1")), lambda: provider)
    pipeline = Pipeline(
        catalog=catalog,
        providers=providers,
        actions=ActionAdapterRegistry(
            transforms={"catalog:demo/provider/p@1": lambda **_: RecordingTransform()},
            sinks={"xdm-document": lambda **_: RecordingSink()},
        ),
        resource_policy=_policy(catalog, tmp_path),
    )
    document = _document()
    enforce = ExtensionPolicy(collections=(KEY,), extension_validation="enforce")
    (route,) = pipeline.routes(
        document,
        CONVERTED,
        source=FORMAT,
        formula="catalog:demo/formula/f@1",
        extension_policy=enforce,
    ).available
    result = pipeline.run_route(route, document, extension_policy=enforce)
    assert result.validity is Validity.INVALID
    assert calls == []


def test_evidence_values_validate_their_declared_types(document_from_xml):
    from pyxsd.pipeline import ActionResult, ActionStatus, ValidationOutcome, ValidationReport
    from pyxsd.pipeline.adapters import (
        _extension_choice_digest,
        _extension_payload,
        _freeze_extension_builder,
    )

    assert _freeze_extension_builder(None, None) is None
    assert _freeze_extension_builder(None, ExtensionPolicy("off", "off")) is not None
    assert _extension_payload(("a", ("b", 1))) == ["a", ["b", 1]]
    assert _extension_choice_digest(Extensions()) is not None
    with pytest.raises(TypeError, match="Extensions"):
        _freeze_extension_builder(object())
    assert _extension_choice_digest(None) is None
    with pytest.raises(TypeError, match="Extensions"):
        _extension_choice_digest(object())
    with pytest.raises(TypeError, match="validation"):
        ValidationOutcome(Validity.VALID, ValidationReport(), validation=object())
    document = document_from_xml(b"<rect/>")
    with pytest.raises(TypeError, match="checked_document"):
        ValidatedXdmView(
            "validate",
            document.tree,
            document.provenance,
            checked_document=object(),  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="bound_document"):
        BindingView(
            "bind",
            object(),
            Validity.VALID,
            "validate",
            bound_document=object(),  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="validations"):
        ActionResult(
            "node",
            ActionStatus.SKIPPED,
            Validity.NOT_EVALUATED,
            validations=(object(),),
            reason="skipped",
        )

    schema = Schema.compile(StringIO(XSD))
    outcome = XsdValidator(schema).validate(AdapterInput(document), AdapterContext("validate"))
    with pytest.raises(ValueError, match="root"):
        BindingView(
            "bind",
            object(),
            Validity.VALID,
            "validate",
            bound_document=outcome.native_document,
        )


def test_checked_handle_tampering_and_missing_evidence(request, source_document, document_from_xml):
    for binder_type, validator_type, fixture in (
        (XsdBinding, XsdValidator, "xsd"),
        (RelaxNgBinding, RelaxNgValidator, "relaxng"),
    ):
        schema = request.getfixturevalue(fixture)
        outcome = validator_type(schema).validate(
            AdapterInput(source_document), AdapterContext("validate")
        )
        view = outcome.validated_view
        tampered = ValidatedXdmView(
            view.action_id,
            view.xdm,
            view.source,
            schema_pool=view.schema_pool,
            checked_document=outcome.native_document,
        )
        object.__setattr__(tampered, "checked_document", object())
        with pytest.raises(AdapterExecutionError) as caught:
            binder_type().bind(AdapterInput(source_document, view=tampered), AdapterContext("bind"))
        assert caught.value.reason == "view"

        second = validator_type(schema).validate(
            AdapterInput(source_document), AdapterContext("validate")
        )
        wrong_xdm = ValidatedXdmView(
            view.action_id,
            second.validated_view.xdm,
            view.source,
            schema_pool=view.schema_pool,
            checked_document=outcome.native_document,
        )
        with pytest.raises(AdapterExecutionError) as caught:
            binder_type().bind(
                AdapterInput(source_document, view=wrong_xdm), AdapterContext("bind")
            )
        assert caught.value.reason == "view"

    relaxng = request.getfixturevalue("relaxng")
    outcome = RelaxNgValidator(relaxng).validate(
        AdapterInput(source_document), AdapterContext("validate")
    )
    outcome.native_document.root.set_attribute("version", "2")
    with pytest.raises(AdapterExecutionError) as caught:
        RelaxNgBinding().bind(
            AdapterInput(source_document, view=outcome.validated_view), AdapterContext("bind")
        )
    assert caught.value.reason == "view"

    off_schema = Schema.compile(StringIO(XSD), extensions=_builder(), extension_policy="off")
    rect = document_from_xml(b"<rect/>")
    off_view = ValidatedXdmView("validate", rect.tree, rect.provenance, schema_pool=off_schema)
    with pytest.raises(AdapterExecutionError):
        XsdBinding().bind(AdapterInput(rect, view=off_view), AdapterContext("bind"))
    empty_schema = Schema.compile(StringIO(XSD), extensions=Extensions())
    empty_view = ValidatedXdmView("validate", rect.tree, rect.provenance, schema_pool=empty_schema)
    assert (
        XsdBinding()
        .bind(AdapterInput(rect, view=empty_view), AdapterContext("bind"))
        .bound_document
        is not None
    )
    required_schema = Schema.compile(
        StringIO(XSD),
        extensions=Extensions(),
        extension_policy=ExtensionPolicy(extension_validation="enforce", rule_ids=("missing",)),
    )
    required_view = ValidatedXdmView(
        "validate", rect.tree, rect.provenance, schema_pool=required_schema
    )
    with pytest.raises(AdapterExecutionError):
        XsdBinding().bind(AdapterInput(rect, view=required_view), AdapterContext("bind"))


def test_incomplete_gates_reach_bind_and_sink_without_writing(document_from_xml):
    from pyxsd.extension_validation import ExtensionValidationIncompleteError
    from pyxsd.pipeline import (
        ActionStatus,
        BindNode,
        Destination,
        GateNode,
        ProcessingPlan,
        SinkNode,
        ValidateNode,
    )
    from pyxsd.pipeline.executor import execute_plan

    extensions = _builder()
    schema = Schema.compile(
        StringIO(XSD),
        extensions=extensions,
        extension_policy=ExtensionPolicy(
            collections=(KEY,),
            extension_validation="enforce",
            rule_ids=("missing",),
        ),
    )
    document = document_from_xml(b"<rect/>")
    outcome = XsdValidator(schema).validate(AdapterInput(document), AdapterContext("validate"))
    assert outcome.validation.required_incomplete
    sink = RecordingSink()
    validator = XsdValidator(schema)
    binder = XsdBinding()
    for gates in ((), ("gate",)):
        nodes = {
            "check": ValidateNode("check", "input", validator),
            "bound": BindNode("bound", "check", binder, gates=gates),
            "save": SinkNode("save", "bound", sink, "out"),
        }
        if gates:
            nodes["gate"] = GateNode("gate", "check")
        plan = ProcessingPlan(nodes, "save")
        with pytest.raises(PipelineExecutionError) as caught:
            execute_plan(plan, document, destinations={"out": Destination()})
        assert isinstance(caught.value.cause, ExtensionValidationIncompleteError)
        output = caught.value.partial_result.outputs.get("save")
        assert output is None or output.status is not ActionStatus.EXECUTED
    assert sink.calls == []

    # A blocking invalid bind source returns a blocked output before writing.
    invalid_schema = Schema.compile(StringIO(XSD))
    invalid = document_from_xml(b"<wrong/>")
    invalid_sink = RecordingSink()
    plan = ProcessingPlan(
        {
            "check": ValidateNode("check", "input", XsdValidator(invalid_schema)),
            "bound": BindNode("bound", "check", XsdBinding()),
            "save": SinkNode("save", "bound", invalid_sink, "out"),
        },
        "save",
    )
    result = execute_plan(plan, invalid, destinations={"out": Destination()})
    assert result.actions["save"].status is ActionStatus.BLOCKED
    assert invalid_sink.calls == []


def test_run_checks_compiled_extension_policy_and_program_requires_profile(tmp_path):
    from pyxsd.associations import AssociationCompiler
    from pyxsd.catalog.formulas import _profile_extensions
    from pyxsd.catalog.overlays import ProfileOverlay
    from pyxsd.pipeline.actions import AssociationPlanCompiler
    from pyxsd.pipeline.errors import PlanDefinitionError

    pipeline, _transform, _sink, catalog = _pipeline(tmp_path)
    document = _document()
    profile = CatalogId.parse("catalog:demo/profile/p@1")
    enforce = ExtensionPolicy(collections=(KEY,), extension_validation="enforce")
    plan = pipeline.compile(profile, document=document, extension_policy=enforce)
    destinations = {"out": Destination(), "doc": Destination()}
    assert (
        pipeline.run(plan, document, destinations=destinations, extension_policy=enforce).validity
        is Validity.VALID
    )
    with pytest.raises(PlanDefinitionError, match="differs"):
        pipeline.run(plan, document, destinations=destinations, extension_policy="off")

    direct = catalog.extension_selection(
        CatalogId.parse("catalog:demo/schema/s@1"),
        extension_policy=ExtensionPolicy(collections=(KEY,)),
    )
    program = AssociationCompiler().compile(document)
    with pytest.raises(PlanDefinitionError, match="catalog profile"):
        AssociationPlanCompiler(resource_policy=_policy(catalog, tmp_path)).compile(
            program, document=document, extensions=(direct,)
        )
    with pytest.raises(PlanDefinitionError, match="catalog profile"):
        pipeline._compile_program(program, document, extensions=(direct,))

    compiled_profile = catalog.get(profile)
    resolved = ProfileOverlay(str(compiled_profile.id), (), overlay_id="pipeline").apply(
        compiled_profile
    )
    rows = _profile_extensions(catalog, resolved, enforce)
    with pytest.raises(TypeError, match="ResolvedExtensions"):
        pipeline._compile_profile(resolved, document, extensions=(object(),))
    with pytest.raises(PlanDefinitionError, match="unknown extension action"):
        pipeline._compile_profile(
            resolved,
            document,
            extensions=tuple(__import__("dataclasses").replace(row, action="nope") for row in rows),
        )


def test_extension_row_mapping_and_rejections(tmp_path):
    from dataclasses import replace

    from pyxsd.catalog import CatalogId
    from pyxsd.catalog.formulas import _profile_extensions
    from pyxsd.catalog.overlays import AddAction, ProfileOverlay
    from pyxsd.catalog.records import ActionSpec
    from pyxsd.pipeline import ProfileCompiler
    from pyxsd.pipeline.errors import PlanDefinitionError

    catalog = _catalog(tmp_path, selected=False)
    profile = catalog.get(CatalogId.parse("catalog:demo/profile/p@1"))
    resolved = ProfileOverlay(str(profile.id), (), overlay_id="pipeline").apply(profile)
    policy = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    (row,) = _profile_extensions(catalog, resolved, policy)
    actions = ActionAdapterRegistry(
        transforms={"catalog:demo/provider/p@1": lambda **_: RecordingTransform()},
        sinks={"xdm-document": lambda **_: RecordingSink()},
    )
    compiler = ProfileCompiler(resource_policy=_policy(catalog, tmp_path), actions=actions)
    document = _document()

    compiler.compile(resolved, document=document, extensions=(replace(row, action="bind-doc"),))
    compiler.compile(resolved, document=document, extensions=(replace(row, action="doc"),))
    compiler.compile(resolved, document=document, extensions=(row, row))
    with_hidden_exact = ProfileOverlay(
        str(profile.id),
        (
            AddAction(
                ActionSpec("doc", "validate", {"schema": "schema/s@1"}),
            ),
        ),
        overlay_id="pipeline",
    ).apply(profile)
    selected_exact = compiler.compile(
        with_hidden_exact,
        document=document,
        extensions=(replace(row, action="doc"),),
    )
    plain_exact = compiler.compile(with_hidden_exact, document=document)
    assert (
        selected_exact.nodes["doc"].adapter.config_digest
        != plain_exact.nodes["doc"].adapter.config_digest
    )
    assert (
        selected_exact.nodes["check"].adapter.config_digest
        == plain_exact.nodes["check"].adapter.config_digest
    )
    from pyxsd.catalog.overlays import ReplaceAction

    broken_bind = ProfileOverlay(
        str(profile.id),
        (
            ReplaceAction(
                "bind-doc",
                ActionSpec("bind-doc", "bind", {"from": "missing", "name": "doc"}),
            ),
        ),
        overlay_id="pipeline",
    ).apply(profile)
    with pytest.raises(PlanDefinitionError, match="validate source"):
        compiler.compile(
            broken_bind,
            document=document,
            extensions=(replace(row, action="bind-doc"),),
        )
    with pytest.raises(PlanDefinitionError, match="conflicting"):
        compiler.compile(
            resolved,
            document=document,
            extensions=(
                row,
                replace(
                    row,
                    policy=replace(row.policy, extension_validation="enforce"),
                ),
            ),
        )
    with pytest.raises(PlanDefinitionError, match="requires a validation action"):
        compiler.compile(resolved, document=document, extensions=(replace(row, action="render"),))
    with pytest.raises(PlanDefinitionError, match="targets"):
        compiler.compile(
            resolved,
            document=document,
            extensions=(replace(row, target=CatalogId.parse("catalog:demo/schema/other@1")),),
        )
    with pytest.raises(PlanDefinitionError, match="binding"):
        compiler.compile(resolved, document=document, extensions=(replace(row, binding="rng"),))
    direct = catalog.extension_selection(
        CatalogId.parse("catalog:demo/schema/s@1"),
        extension_policy=ExtensionPolicy(collections=(KEY,)),
    )
    assert direct.action is None and not direct.owners
    compiler.compile(resolved, document=document, extensions=(direct,))
    with pytest.raises(PlanDefinitionError, match="validation action"):
        compiler.compile(
            resolved,
            document=document,
            extensions=(replace(direct, target=CatalogId.parse("catalog:demo/schema/none@1")),),
        )

    # Unsupported schema language and incompatible workflow binding.
    with_unsupported = ProfileOverlay(
        str(profile.id),
        (
            AddAction(
                ActionSpec(
                    "check-sch",
                    "validate",
                    {"schema": "schema/schematron-schema@1"},
                )
            ),
        ),
        overlay_id="pipeline",
    ).apply(profile)
    with pytest.raises(PlanDefinitionError, match="language"):
        compiler.compile(
            with_unsupported,
            document=document,
            extensions=(
                replace(
                    row,
                    action="check-sch",
                    target=CatalogId.parse("catalog:demo/schema/schematron-schema@1"),
                ),
            ),
        )


def _native_catalog(tmp_path):
    from tests.catalog.test_extension_inventory import collection_entry, envelope_toml

    from pyxsd.catalog import CatalogId
    from pyxsd.catalog.overlays import ProfileOverlay

    native_key = "native:yaml@1"

    def build():
        extensions = Extensions(collection="native:yaml", revision="1")

        @extensions.for_pointer("")
        class Root:
            @validation_rule("shape", requires="lexical")
            def check(self):
                return ()

        return extensions

    inventory = tomllib.loads(build().describe().to_manifest())
    collection = collection_entry(
        name="yaml",
        revision="1",
        target="format/yaml@1",
        binding="yaml",
        supplier="native-dist",
        entry_point="native",
        inventory=inventory,
    )
    text = (
        envelope_toml(namespace="native", payload={"collections": [collection]})
        + """
[formats.doc]
revision = "1"
representation = "xdm-document"

[formats.yaml]
revision = "1"
representation = "xdm-sequence"
media_type = "application/yaml"

[profiles.p]
revision = "1"
source_format = "format/doc@1"
actions = [{ id = "read", kind = "import", importer = "native", select = "/root/text()" }]
"""
    )
    path = tmp_path / "native.toml"
    path.write_text(text, encoding="utf-8")
    source = FileCatalogSource(path)
    catalog = Catalog.load([source])
    granted = Catalog.load(
        [source],
        extension_grants=(ExtensionGrant(catalog, native_key, factory=build),),
    )
    profile = granted.get(CatalogId.parse("catalog:native/profile/p@1"))
    resolved = ProfileOverlay(str(profile.id), (), overlay_id="pipeline").apply(profile)
    row = granted.extension_selection(
        CatalogId.parse("catalog:native/format/yaml@1"),
        extension_policy=ExtensionPolicy(collections=(native_key,)),
    )
    import dataclasses

    return granted, resolved, dataclasses.replace(row, action="read"), native_key


def test_importer_factory_requires_native_document_retention(tmp_path):
    from pyxsd.pipeline import ImportOutcome, ProfileCompiler
    from pyxsd.pipeline.actions import _ExtensionImportGuard
    from pyxsd.pipeline.errors import PlanDefinitionError
    from pyxsd.pipeline.executor import execute_plan

    adapter = YamlImportAdapter()
    guard = _ExtensionImportGuard(adapter)
    assert guard.adapter_id == adapter.adapter_id
    assert guard.config_digest == adapter.config_digest
    occurrence = __import__("pyxsd.pipeline", fromlist=["Occurrence"]).Occurrence(
        XdmAtomic.string("a: 1"),
        "select",
        DocumentProvenance(SourceRef("input.xml")),
        0,
        None,
        None,
    )

    class Empty:
        adapter_id = "test.empty"
        config_digest = None

        def import_occurrence(self, occurrence, context):
            return ImportOutcome(
                PipelineDocument((), FORMAT, provenance=DocumentProvenance(SourceRef("x")))
            )

    with pytest.raises(AdapterExecutionError, match="native document"):
        _ExtensionImportGuard(Empty()).import_occurrence(occurrence, AdapterContext("import"))
    assert guard.import_occurrence(occurrence, AdapterContext("import")).native is not None

    class WrongOutcome:
        adapter_id = "test.wrong"
        config_digest = None

        def import_occurrence(self, occurrence, context):
            return object()

    assert (
        type(
            _ExtensionImportGuard(WrongOutcome()).import_occurrence(
                occurrence, AdapterContext("import")
            )
        )
        is object
    )
    from types import SimpleNamespace

    mismatched_format = SimpleNamespace(media_type="application/json", representation="xdm-map")
    with pytest.raises(AdapterExecutionError, match="target format"):
        _ExtensionImportGuard(YamlImportAdapter(), format=mismatched_format).import_occurrence(
            occurrence, AdapterContext("import")
        )

    catalog, resolved, row, _native_key = _native_catalog(tmp_path)
    policy = _policy(catalog, tmp_path)
    document = PipelineDocument(
        (XdmDocument.parse(b"<root>a: 1</root>"),),
        FormatRef("text/xml"),
        provenance=DocumentProvenance(SourceRef("input.xml")),
    )

    def unprepared(*, action):
        pytest.fail("unprepared importer must not run")

    with pytest.raises(PlanDefinitionError, match="extension selection"):
        ProfileCompiler(
            resource_policy=policy,
            actions=ActionAdapterRegistry(importers={"native": unprepared}),
        ).compile(resolved, document=document, extensions=(row,))

    seen = []

    def prepared(*, action, extensions, extension_policy=None):
        seen.append((extensions, extension_policy))
        return YamlImportAdapter(extensions=extensions)

    plan = ProfileCompiler(
        resource_policy=policy,
        actions=ActionAdapterRegistry(importers={"native": prepared}),
    ).compile(resolved, document=document, extensions=(row,))
    assert seen and isinstance(seen[0][0], Extensions)
    result = execute_plan(plan, document)
    imported = result.actions["read"].occurrences
    assert imported is not None and len(imported) == 1
    assert type(imported[0].native).__name__ == "YamlDocument"
    assert imported[0].native.validation.evaluated_count == 1
    assert isinstance(plan.nodes["read"].adapter, _ExtensionImportGuard)

    def ignored(*, action, extensions, extension_policy=None):
        return YamlImportAdapter()

    ignored_plan = ProfileCompiler(
        resource_policy=policy,
        actions=ActionAdapterRegistry(importers={"native": ignored}),
    ).compile(resolved, document=document, extensions=(row,))
    with pytest.raises(PipelineExecutionError) as caught:
        execute_plan(ignored_plan, document)
    assert isinstance(caught.value.cause, AdapterExecutionError)
    assert "extension selection" in str(caught.value.cause)

    # Import selections require a format target and resolve native binding.
    demo_catalog = _catalog(tmp_path, selected=False)
    demo_profile = demo_catalog.get(CatalogId.parse("catalog:demo/profile/p@1"))
    from pyxsd.catalog.overlays import AddAction, ProfileOverlay
    from pyxsd.catalog.records import ActionSpec

    with_import = ProfileOverlay(
        str(demo_profile.id),
        (AddAction(ActionSpec("read", "import", {"importer": "native"}), before="check"),),
        overlay_id="pipeline",
    ).apply(demo_profile)
    demo_row = demo_catalog.extension_selection(
        CatalogId.parse("catalog:demo/schema/s@1"),
        extension_policy=ExtensionPolicy(collections=(KEY,)),
    )
    import dataclasses

    import_row = dataclasses.replace(demo_row, action="read", binding="yaml")
    demo_policy = _policy(demo_catalog, tmp_path)
    for target, message in (
        (CatalogId.parse("catalog:demo/schema/s@1"), "not a format"),
        (CatalogId.parse("catalog:demo/format/missing@1"), "unknown import extension target"),
    ):
        with pytest.raises(PlanDefinitionError, match=message):
            ProfileCompiler(
                resource_policy=demo_policy,
                actions=ActionAdapterRegistry(importers={"native": ignored}),
            ).compile(
                with_import,
                document=document,
                extensions=(dataclasses.replace(import_row, target=target),),
            )


def test_builtin_factories_accept_selection_only_where_supported(tmp_path):
    from pyxsd.pipeline.actions import (
        _call_factory,
        _json_schema,
        _nvdl,
        _relaxng,
        _schematron,
    )
    from pyxsd.pipeline.errors import PlanDefinitionError
    from pyxsd.resource_policy import ResourceData

    builder = Extensions(collection="demo", revision="1")

    @builder.for_element("rect")
    class Shape:
        __slots__ = ()

        @operation
        def area(self) -> int:
            """Area."""
            return 1

    rng = ResourceData(
        "schema.rng",
        b'<element xmlns="http://relaxng.org/ns/structure/1.0" name="rect"><empty/></element>',
    )
    validator = _relaxng("xml")(
        resource=rng,
        options={},
        resource_policy=RemoteResourcePolicy(),
        document=_document(),
        extensions=builder,
        extension_policy=ExtensionPolicy(),
    )
    assert validator.adapter_id == "pyxsd.relaxng"

    schema_resource = ResourceData("schema.json", b'{"type": "object"}')
    json_validator = _json_schema(
        resource=schema_resource,
        options={},
        resource_policy=RemoteResourcePolicy(),
        document=_document(),
        extensions=builder,
        extension_policy=ExtensionPolicy(),
    )
    assert json_validator.adapter_id == "pyxsd.json-schema"

    for factory in (_schematron, _nvdl):
        with pytest.raises(PlanDefinitionError, match="does not support extension"):
            factory(
                resource=schema_resource,
                options={},
                resource_policy=RemoteResourcePolicy(),
                document=_document(),
                extensions=builder,
                extension_policy=ExtensionPolicy(),
            )

    class BadSignature:
        @property
        def __signature__(self):
            raise ValueError("no signature")

        def __call__(self, **kwargs):
            return kwargs

    with pytest.raises(PlanDefinitionError, match="cannot accept"):
        _call_factory(BadSignature(), "act", "schema", {}, extensions=builder)
    captured = _call_factory(
        lambda **kwargs: kwargs,
        "act",
        "schema",
        {},
        extensions=builder,
        extension_policy=ExtensionPolicy(),
    )
    assert captured["extensions"] is builder
    assert captured["extension_policy"] == ExtensionPolicy()

    explicit = YamlImportAdapter("custom.yaml", "a" * 64, extensions=builder)
    assert explicit.config_digest != "a" * 64
    assert len(explicit.config_digest) == 64


def test_extension_policy_mismatch_without_catalog_error_and_import_binding(tmp_path):
    from dataclasses import replace

    from pyxsd.catalog import CatalogId
    from pyxsd.catalog.overlays import ProfileOverlay as Overlay
    from pyxsd.catalog.overlays import ProfileOverlay as _Unused  # noqa: F401
    from pyxsd.pipeline import ProfileCompiler
    from pyxsd.pipeline.errors import PlanDefinitionError

    pipeline, _transform, _sink, catalog = _pipeline(tmp_path, selected=False)
    document = _document()
    profile = CatalogId.parse("catalog:demo/profile/p@1")
    report = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    plan = pipeline.compile(profile, document=document, extension_policy=report)
    with pytest.raises(PlanDefinitionError, match="differs"):
        pipeline.run(
            plan,
            document,
            destinations={"out": Destination(), "doc": Destination()},
            extension_policy=ExtensionPolicy(collections=(KEY,), extension_validation="enforce"),
        )
    tampered = plan._with_selection(plan._extension_selection._replace(evidence="bad"))
    with pytest.raises(PlanDefinitionError, match="differs"):
        pipeline.run(tampered, document, destinations={"out": Destination(), "doc": Destination()})
    # Direct row without an explicit binding resolves the target's native binding.
    compiled_profile = catalog.get(profile)
    resolved = Overlay(str(compiled_profile.id), (), overlay_id="pipeline").apply(compiled_profile)
    empty_selection = plan._with_extension_selection(catalog, resolved, None, ())
    assert (
        pipeline.run(
            empty_selection,
            document,
            destinations={"out": Destination(), "doc": Destination()},
        ).validity
        is Validity.VALID
    )
    row = catalog.extension_selection(
        CatalogId.parse("catalog:demo/schema/s@1"),
        extension_policy=ExtensionPolicy(collections=(KEY,)),
    )
    actions = ActionAdapterRegistry(
        transforms={"catalog:demo/provider/p@1": lambda **_: RecordingTransform()},
        sinks={"xdm-document": lambda **_: RecordingSink()},
    )
    ProfileCompiler(resource_policy=_policy(catalog, tmp_path), actions=actions).compile(
        resolved, document=document, extensions=(replace(row, binding=None),)
    )

    # Native import row binding validation and implicit native binding resolution.
    native_catalog, resolved_profile, import_row, _key = _native_catalog(tmp_path)
    native_policy = _policy(native_catalog, tmp_path)
    document = PipelineDocument(
        (XdmDocument.parse(b"<root>a: 1</root>"),),
        FormatRef("text/xml"),
        provenance=DocumentProvenance(SourceRef("input.xml")),
    )
    with pytest.raises(PlanDefinitionError, match="not native"):
        ProfileCompiler(
            resource_policy=native_policy,
            actions=ActionAdapterRegistry(importers={"native": lambda **_: YamlImportAdapter()}),
        ).compile(
            resolved_profile,
            document=document,
            extensions=(replace(import_row, binding="xsd"),),
        )
    prepared_plan = ProfileCompiler(
        resource_policy=native_policy,
        actions=ActionAdapterRegistry(importers={"native": lambda **_: YamlImportAdapter()}),
    ).compile(
        resolved_profile,
        document=document,
        extensions=(replace(import_row, binding=None),),
    )
    assert prepared_plan.terminal == "read"


def test_extended_binding_exposes_selected_methods_to_transform(tmp_path):
    class BoundTransform:
        adapter_id = "test.bound"
        config_digest = None

        def __init__(self):
            self.areas = []

        def transform(self, input, context):
            binding = input.bindings["doc"]
            assert binding.bound_document is not None
            self.areas.append(binding.bound_document.root.area())
            assert binding.value is binding.bound_document.root
            return input.document.replace_xdm(input.document.xdm, action_id=context.action_id)

    transform = BoundTransform()
    pipeline, _default_transform, sink, _ = _pipeline(
        tmp_path, rule_error=True, selected=False, transform=transform
    )
    document = _document()
    policy = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    plan = pipeline.compile(
        CatalogId.parse("catalog:demo/profile/p@1"),
        document=document,
        extension_policy=policy,
    )
    result = pipeline.run(
        plan,
        document,
        destinations={"out": Destination(), "doc": Destination()},
    )
    assert result.validity is Validity.VALID
    assert transform.areas == [12]
    assert len(sink.calls) == 2
