"""Contracts for snapshots, validated views, occurrences, and pipeline imports."""

import subprocess
import sys
from collections import UserDict
from dataclasses import FrozenInstanceError, dataclass
from textwrap import dedent
from types import NoneType
from typing import get_type_hints

import pytest

from pyxsd.locations import PathStep
from pyxsd.pipeline import (
    AdapterContext,
    AdapterInput,
    BindingView,
    DocumentProvenance,
    FormatRef,
    ImportedOccurrence,
    ImportOutcome,
    JsonSchemaValidator,
    JsonTextImporter,
    Occurrence,
    OccurrenceSet,
    PipelineDocument,
    PipelineExecutionError,
    PipelineResult,
    RelaxNgBinding,
    RelaxNgValidator,
    Remediation,
    ResourceBag,
    SchematronValidator,
    SectionProvenance,
    SourceRef,
    ValidatedXdmView,
    ValidationOutcome,
    XsdBinding,
    XsdValidator,
)
from pyxsd.xdm import XdmArray, XdmItem, XdmSequence, as_xdm
from pyxsd.xdm.nodes import XdmDocument, XdmNode

_ERROR_MODULES = {"pyxsd.exceptions", "pyxsd.pipeline.errors"}
_NATIVE_MODULES = _ERROR_MODULES | {"pyxsd.pipeline.native", "pyxsd.pipeline.values"}
_ADAPTER_MODULES = {
    "pyxsd._diagnostic_encoding",
    "pyxsd.dtd_declarations",
    "pyxsd.exceptions",
    "pyxsd.locations",
    "pyxsd.namespaces",
    "pyxsd.pipeline.adapters",
    "pyxsd.pipeline.documents",
    "pyxsd.pipeline.values",
    "pyxsd.resource_policy",
    "pyxsd.source_spans",
    "pyxsd.validation",
    "pyxsd.xdm",
    "pyxsd.xdm.nodes",
    "pyxsd.xdm.values",
    "pyxsd.xml_policy",
    "pyxsd.xsd_data_types",
}
_RESULT_MODULES = _ADAPTER_MODULES | {
    "pyxsd.catalog",
    "pyxsd.catalog.errors",
    "pyxsd.catalog.ids",
    "pyxsd.pipeline.errors",
    "pyxsd.pipeline.results",
    "pyxsd.providers",
    "pyxsd.providers.base",
}


def test_public_xdm_type_hints_resolve_to_runtime_classes():
    assert get_type_hints(Occurrence)["item"] is XdmItem
    assert get_type_hints(ValidatedXdmView)["xdm"] == XdmDocument | XdmNode
    assert get_type_hints(PipelineDocument.tree.fget)["return"] == XdmDocument | XdmNode
    assert get_type_hints(PipelineDocument.xdm.fget)["return"] == XdmSequence
    assert get_type_hints(ImportedOccurrence)["item"] is XdmItem
    assert get_type_hints(ImportedOccurrence)["document"] is PipelineDocument
    assert get_type_hints(ImportOutcome)["document"] is PipelineDocument


def test_existing_native_adapter_method_hints_stay_resolvable():
    validate_hints = {
        "input": AdapterInput,
        "context": AdapterContext,
        "return": ValidationOutcome,
    }
    for adapter_type in (XsdValidator, RelaxNgValidator, SchematronValidator, JsonSchemaValidator):
        assert get_type_hints(adapter_type.validate) == validate_hints
    for binder_type in (XsdBinding, RelaxNgBinding):
        assert get_type_hints(binder_type.bind) == {
            "input": AdapterInput,
            "context": AdapterContext,
            "return": BindingView,
        }
    assert get_type_hints(JsonTextImporter.import_occurrence) == {
        "occurrence": Occurrence,
        "context": AdapterContext,
        "return": ImportOutcome,
    }
    assert get_type_hints(PipelineExecutionError.__init__) == {
        "action_id": str,
        "partial_result": PipelineResult,
        "cause": BaseException,
        "remediation": Remediation | None,
        "return": NoneType,
    }


def test_transform_provenance_preserves_original_source(xml_document):
    source = DocumentProvenance(SourceRef("invoice.xml", sha256="a" * 64))
    resources = ResourceBag()
    original = PipelineDocument(
        (xml_document,), FormatRef("application/xml"), provenance=source, resources=resources
    )
    root = xml_document.root_element
    assert root is not None
    annotation = root.annotations
    changed = original.replace_xdm((xml_document.root_element,), action_id="select")
    assert original.xdm == (xml_document,)
    assert changed.xdm == (xml_document.root_element,)
    assert changed.tree is root
    assert root.annotations is annotation
    assert changed.provenance.parents == (source,)
    assert changed.provenance.action_id == "select"
    assert changed.provenance.source is original.provenance.source
    assert changed.resources is original.resources is resources
    assert changed.format is original.format
    assert original.provenance is source
    assert source.parents == ()
    assert source.action_id is None
    assert changed is not original


def test_replace_xdm_can_change_format(xml_document, memory_provenance):
    original = PipelineDocument(
        (xml_document,), FormatRef("application/xml"), provenance=memory_provenance()
    )
    format = FormatRef("application/json")
    replacement = as_xdm({"value": 1})
    changed = original.replace_xdm(replacement, action_id="map", format=format)

    assert original.format.media_type == "application/xml"
    assert changed.format is format
    assert changed.xdm[0] is replacement[0]
    assert changed.resources is original.resources is None


@pytest.mark.parametrize(("action_id", "error"), [("", ValueError), (None, TypeError)])
def test_replace_xdm_requires_nonempty_string_action_id(memory_provenance, action_id, error):
    original = PipelineDocument((), FormatRef("application/xml"), provenance=memory_provenance())
    with pytest.raises(error, match="action_id"):
        original.replace_xdm((), action_id=action_id)


class MisleadingAction(str):
    def __len__(self):
        return 0

    def __str__(self):
        return "wrong action"


def test_actions_store_plain_underlying_text(xml_document, memory_provenance):
    source = memory_provenance()
    action = MisleadingAction("process")
    document = PipelineDocument((), FormatRef("text/xml"), provenance=source)
    replacement = document.replace_xdm((), action_id=action)
    for value in (
        replacement.provenance.action_id,
        ValidatedXdmView(action, xml_document, source).action_id,
        Occurrence(xml_document, action, source, 0, None, None).action_id,
    ):
        assert type(value) is str
        assert value == "process"


class DerivedFormat(FormatRef):
    pass


class DerivedBag(ResourceBag):
    pass


class DerivedProvenance(DocumentProvenance):
    pass


class DerivedSection(SectionProvenance):
    pass


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format", DerivedFormat("text/xml")),
        ("format", object()),
        ("resources", DerivedBag()),
        ("resources", object()),
        ("provenance", DerivedProvenance(SourceRef("source"))),
        ("provenance", object()),
    ],
)
def test_document_metadata_has_exact_pipeline_types(memory_provenance, field, value):
    fields = {"format": FormatRef("text/xml"), "provenance": memory_provenance()}
    with pytest.raises(TypeError, match=field):
        PipelineDocument((), **(fields | {field: value}))


def test_replace_xdm_rejects_derived_format(memory_provenance):
    document = PipelineDocument((), FormatRef("text/xml"), provenance=memory_provenance())
    with pytest.raises(TypeError, match="format"):
        document.replace_xdm((), action_id="replace", format=DerivedFormat("text/xml"))


def test_tree_rejects_non_tree_and_multi_item_values(memory_provenance):
    document = PipelineDocument((), FormatRef("application/json"), provenance=memory_provenance())
    with pytest.raises(TypeError, match="exactly one XDM document or node"):
        _ = document.tree


@pytest.mark.parametrize(
    "xdm",
    [as_xdm({}), (XdmArray(()),), as_xdm(1), as_xdm([1, 2])],
    ids=["map", "array", "atomic", "multi-item"],
)
def test_tree_rejects_incompatible_nonempty_sequences(memory_provenance, xdm):
    document = PipelineDocument(xdm, FormatRef("application/json"), provenance=memory_provenance())
    with pytest.raises(TypeError, match=r"^exactly one XDM document or node$"):
        _ = document.tree


def test_document_copies_sequence_but_preserves_document_and_node_identity(
    xml_document, memory_provenance
):
    nodes = [xml_document]
    source = memory_provenance()
    format = FormatRef("application/xml")
    snapshot = PipelineDocument(nodes, format, provenance=source)
    nodes.append(xml_document.root_element)

    assert snapshot.xdm == (xml_document,)
    assert snapshot.tree is xml_document
    assert PipelineDocument(iter(nodes[1:]), format, provenance=source).tree is nodes[1]
    assert PipelineDocument(iter(()), format, provenance=source).xdm == ()
    with pytest.raises(TypeError, match=r"^exactly one XDM document or node$"):
        _ = PipelineDocument(nodes, format, provenance=source).tree
    assert not hasattr(snapshot, "__dict__")
    with pytest.raises(FrozenInstanceError):
        snapshot.format = FormatRef("application/json")


@pytest.mark.parametrize("bad_item", [{}, [], "", 7, object()])
def test_document_rejects_unconverted_members_eagerly(xml_document, memory_provenance, bad_item):
    with pytest.raises(TypeError, match="position 1"):
        PipelineDocument(
            iter((xml_document, bad_item)),
            FormatRef("application/xml"),
            provenance=memory_provenance(),
        )


def test_document_rejects_noniterable_xdm_input(memory_provenance):
    with pytest.raises(TypeError, match="position 0"):
        PipelineDocument(42, FormatRef("application/xml"), provenance=memory_provenance())


@pytest.mark.parametrize(
    "xdm",
    [
        {},
        UserDict({as_xdm("key")[0]: ()}),
        "",
        "text",
        b"",
        b"text",
        bytearray(),
        bytearray(b"text"),
    ],
)
def test_document_rejects_raw_mappings_and_strings_at_boundary(memory_provenance, xdm):
    with pytest.raises(TypeError, match=r"xdm .*sequence or iterator.*position 0"):
        PipelineDocument(xdm, FormatRef("application/xml"), provenance=memory_provenance())


def test_validated_view_is_a_separate_snapshot(xml_document, memory_provenance):
    source = memory_provenance()
    snapshot = PipelineDocument((xml_document,), FormatRef("application/xml"), provenance=source)
    root = xml_document.root_element
    assert root is not None
    section = SectionProvenance("items", "validate", source.source, root.node_id)
    sections = [section]
    pool = object()
    view = ValidatedXdmView("validate", root, source, pool, sections)
    sections.clear()

    assert view.action_id == "validate"
    assert view.xdm is root
    assert view.source is snapshot.provenance is source
    assert view.schema_pool is pool
    assert view.sections == (section,)
    assert snapshot.tree is xml_document
    assert not hasattr(view, "__dict__")
    with pytest.raises(FrozenInstanceError):
        view.xdm = xml_document

    document_view = ValidatedXdmView("validate", xml_document, source)
    assert document_view.xdm is xml_document
    assert document_view.schema_pool is None
    assert document_view.sections == ()


def test_validated_view_rejects_xdm_sequences_and_non_node_items(xml_document, memory_provenance):
    for xdm in ((xml_document,), (), as_xdm(1)[0]):
        with pytest.raises(TypeError, match="exactly one XDM document or node"):
            ValidatedXdmView("validate", xdm, memory_provenance())


def test_validated_view_rejects_non_section_members(xml_document, memory_provenance):
    with pytest.raises(TypeError, match="sections"):
        ValidatedXdmView("validate", xml_document, memory_provenance(), sections=["items"])


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("source", DerivedProvenance(SourceRef("source")), TypeError),
        ("source", object(), TypeError),
        ("sections", (DerivedSection("items", "validate", SourceRef("source"), 0),), TypeError),
        ("action_id", None, TypeError),
        ("action_id", "", ValueError),
    ],
)
def test_validated_view_checks_metadata(xml_document, memory_provenance, field, value, error):
    fields = {"action_id": "validate", "xdm": xml_document, "source": memory_provenance()}
    with pytest.raises(error, match=field):
        ValidatedXdmView(**(fields | {field: value}))


def test_occurrence_retains_exact_selection_and_copies_its_path(xml_document, memory_provenance):
    source = memory_provenance()
    root = xml_document.root_element
    assert root is not None
    second = root.children[1]
    path = [PathStep("root", 1), PathStep("item", 2)]
    occurrence = Occurrence(second, "select", source, 0, second.node_id, path)
    path.clear()

    assert occurrence.item is second
    assert occurrence.origin is source
    assert occurrence.action_id == "select"
    assert occurrence.ordinal == 0
    assert occurrence.node_id == second.node_id
    assert occurrence.path == (PathStep("root", 1), PathStep("item", 2))
    assert not hasattr(occurrence, "__dict__")
    with pytest.raises(FrozenInstanceError):
        occurrence.ordinal = 1


def test_occurrence_supports_a_frozen_slotted_subclass(memory_provenance):
    @dataclass(frozen=True, slots=True)
    class NamedOccurrence(Occurrence):
        name: str

    (atomic,) = as_xdm("value")
    occurrence = NamedOccurrence(atomic, "select", memory_provenance(), 0, None, None, "label")
    assert occurrence.item is atomic
    assert occurrence.node_id is None
    assert occurrence.path is None
    assert occurrence.name == "label"
    assert not hasattr(occurrence, "__dict__")


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("item", "text", TypeError),
        ("action_id", None, TypeError),
        ("origin", SourceRef("memory"), TypeError),
        ("origin", DerivedProvenance(SourceRef("memory")), TypeError),
        ("ordinal", "0", TypeError),
        ("ordinal", True, TypeError),
        ("ordinal", -1, ValueError),
        ("node_id", "1", TypeError),
        ("node_id", True, TypeError),
        ("path", "/root/item[1]", TypeError),
        ("path", "", TypeError),
        ("path", 7, TypeError),
        ("path", (PathStep("root", 1), "item"), TypeError),
    ],
)
def test_occurrence_rejects_invalid_fields(xml_document, memory_provenance, field, value, error):
    fields = {
        "item": xml_document,
        "action_id": "select",
        "origin": memory_provenance(),
        "ordinal": 0,
        "node_id": xml_document.node_id,
        "path": None,
    }
    with pytest.raises(error, match=field):
        Occurrence(**(fields | {field: value}))


def test_occurrence_rejects_a_node_id_for_an_atomic_item(memory_provenance):
    with pytest.raises(TypeError, match="node_id"):
        Occurrence(as_xdm(42)[0], "select", memory_provenance(), 0, 1, None)


def test_occurrence_reads_plain_ordinal_before_validation_and_position_check(memory_provenance):
    class MisleadingOrdinal(int):
        def __lt__(self, other):
            return False

        def __int__(self):
            return 0

        def __index__(self):
            return 0

        def __ne__(self, other):
            return False

    item = as_xdm("value")[0]
    source = memory_provenance()
    occurrence = Occurrence(item, "select", source, MisleadingOrdinal(1), None, None)
    assert type(occurrence.ordinal) is int
    assert occurrence.ordinal == 1
    with pytest.raises(ValueError, match="position 0"):
        OccurrenceSet((occurrence,))
    with pytest.raises(ValueError, match="ordinal"):
        Occurrence(item, "select", source, MisleadingOrdinal(-1), None, None)


def test_occurrence_set_is_an_immutable_ordered_sequence(memory_provenance):
    source = memory_provenance()
    first = Occurrence(as_xdm("first")[0], "select", source, 0, None, None)
    second = Occurrence(as_xdm("second")[0], "select", source, 1, None, None)
    members = [first, second]
    selected = OccurrenceSet(members)
    members.clear()

    assert selected
    assert len(selected) == 2
    assert selected[0] is first
    assert selected[-1] is second
    assert selected[1:] == (second,)
    assert tuple(selected) == (first, second)
    assert selected == OccurrenceSet(iter((first, second)))
    assert selected != OccurrenceSet((first,))
    assert not OccurrenceSet(())
    assert not hasattr(selected, "__dict__")
    with pytest.raises(TypeError):
        selected[0] = second
    with pytest.raises(IndexError):
        _ = selected[2]


def test_occurrence_set_rejects_wrong_types_and_ordinals(memory_provenance):
    source = memory_provenance()
    (item,) = as_xdm("value")
    first = Occurrence(item, "select", source, 0, None, None)
    with pytest.raises(TypeError, match="position 1"):
        OccurrenceSet((first, item))
    with pytest.raises(ValueError, match="ordinal"):
        OccurrenceSet((first, first))


def test_pipeline_import_only_loads_the_package_until_access():
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent(
                """
                import sys
                import pyxsd

                baseline = set(sys.modules)
                import pyxsd.pipeline as pipeline

                assert set(sys.modules) - baseline == {"pyxsd.pipeline"}
                values = {"FormatRef", "SourceRef", "DocumentProvenance", "SectionProvenance",
                          "Validity"}
                documents = {"PipelineDocument", "ValidatedXdmView", "Occurrence", "OccurrenceSet"}
                resources = {"PipelineResource", "ResourceBag", "ResourceBagLimits"}
                errors = {
                    "PlanDefinitionError", "ResourceUriError", "ResourceLimitError",
                    "ResourceFormatError", "SelectionError", "AdapterExecutionError",
                    "CapabilityUnavailable", "Remediation", "PipelineExecutionError",
                    "DestinationError",
                }
                results = {
                    "ActionResult", "ActionStatus", "FallbackAttempt", "PipelineResult",
                    "RunProvenance", "OutputArtifact",
                }
                formats = {
                    "DetectionEvidence", "FormatCandidate", "FormatInspection",
                    "FormatRegistry", "FormatSelection", "Inspection",
                }
                actions = {"ActionAdapterRegistry", "AssociationPlanCompiler", "ProfileCompiler"}
                routes_exports = {
                    "RouteCandidate", "RoutePlanner", "RoutePlanningError",
                    "RoutePreferences", "RouteSet", "RouteStep",
                }
                provider_seam = {"ExecutableProviderAdapter", "PolicyResourceFetcher"}
                xslt_exports = {"XsltProvider"}
                weasyprint_exports = {"WeasyPrintProvider", "WeasyPrintTransform"}
                plans = {
                    "BindNode", "CapabilityFallbackNode", "GateNode", "GroupMode",
                    "GroupNode", "ImportNode", "PlanBuilder", "ProcessingPlan",
                    "SelectNode", "SinkNode", "TransformNode", "ValidateNode",
                }
                selectors = {"XPathSelector"}
                adapters = {
                    "AdapterContext", "AdapterInput", "ValidationLocation", "ValidationIssue",
                    "ValidationReport", "ValidationOutcome", "BindingView", "ValidatorAdapter",
                    "BindingAdapter", "ImportAdapter", "ImportedOccurrence", "ImportOutcome",
                    "TransformInput", "TransformAdapter", "CallableTransform", "SinkAdapter",
                }
                native = {
                    "XsdValidator", "RelaxNgValidator", "SchematronValidator",
                    "XsdBinding", "RelaxNgBinding", "JsonSchemaValidator", "JsonTextImporter",
                }
                sinks = {"Destination", "FileDestination", "SinkReceipt", "XmlFileSink", "BinaryFileSink"}
                exports = (
                    values | documents | resources | errors | plans | selectors | adapters
                    | native | results | sinks | formats | actions | routes_exports
                    | provider_seam | xslt_exports | weasyprint_exports | {"Pipeline"}
                )
                assert set(pipeline.__all__) == exports
                assert len(pipeline.__all__) == len(exports)
                for name in values:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.values"

                assert "pyxsd.pipeline.errors" not in sys.modules
                before_adapters = set(sys.modules)
                import pyxsd.pipeline.adapters

                for name in adapters:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.adapters"
                for name in native:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.native"
                assert pipeline.AdapterExecutionError.__module__ == "pyxsd.pipeline.errors"

                class Policy:
                    def read(self): raise AssertionError("read called")
                    def parse(self): raise AssertionError("parse called")

                pipeline.AdapterContext("validate", resource_policy=Policy())
                pipeline.XsdBinding()
                pipeline.RelaxNgBinding()
                assert {
                    name for name in set(sys.modules) - before_adapters
                    if name.startswith("pyxsd.")
                } == set(sys.argv[1:])

                assert "pyxsd.pipeline.results" not in sys.modules
                for name in results:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.results"

                for name in documents:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.documents"

                assert "pyxsd.pipeline.resources" not in sys.modules
                before_documents = set(sys.modules)
                format = pipeline.FormatRef("text/xml")
                source = pipeline.DocumentProvenance(pipeline.SourceRef("source"))
                pipeline.PipelineDocument((), format, provenance=source)
                pipeline.PipelineDocument(
                    (), format, provenance=source, resources=pipeline.ResourceBag()
                )
                assert {
                    name for name in set(sys.modules) - before_documents
                    if name.startswith("pyxsd.")
                } == {"pyxsd.pipeline.resources"}
                for name in errors:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.errors"

                assert "pyxsd.schemaless" not in sys.modules
                occurrence = pipeline.Occurrence(
                    pyxsd.xdm.XdmAtomic.string("{}"), "select", source, 0, None, None
                )
                context = pipeline.AdapterContext("import-json")
                outcome = pipeline.JsonTextImporter().import_occurrence(occurrence, context)
                assert "pyxsd.schemaless" in sys.modules
                assert "pyxsd.schemaless.json_schema" not in sys.modules
                imported = pipeline.ImportedOccurrence.from_occurrence(
                    occurrence, outcome.document, action_id=context.action_id, native=outcome.native
                )
                result = pipeline.JsonSchemaValidator(True).validate(
                    pipeline.AdapterInput(imported.document, occurrence=imported),
                    pipeline.AdapterContext("validate-json"),
                )
                assert "pyxsd.schemaless.json_schema" in sys.modules
                assert result.validity is pipeline.Validity.VALID

                for name in resources:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.resources"
                assert "pyxsd.pipeline.plans" not in sys.modules
                for name in plans:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.plans"
                assert "pyxsd.pipeline.selectors" not in sys.modules
                for name in selectors:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.selectors"
                for name in sinks:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.sinks"
                assert pipeline.Pipeline.__module__ == "pyxsd.pipeline.facade"
                for name in formats:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.formats"
                for name in actions:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.actions"
                for name in routes_exports:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.routes"
                for name in provider_seam:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.providers"
                assert pipeline.XsltProvider.__module__ == "pyxsd.pipeline.xslt"
                for name in weasyprint_exports:
                    assert getattr(pipeline, name).__module__ == "pyxsd.pipeline.weasyprint"
                """
            ),
            *sorted((_ADAPTER_MODULES | _NATIVE_MODULES) - {"pyxsd.pipeline.values"}),
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("ImportAdapter", _ADAPTER_MODULES),
        ("ImportedOccurrence", _ADAPTER_MODULES),
        ("ImportOutcome", _ADAPTER_MODULES),
        ("JsonTextImporter", _NATIVE_MODULES),
        ("JsonSchemaValidator", _NATIVE_MODULES),
        ("CapabilityUnavailable", _ERROR_MODULES),
        ("Remediation", _ERROR_MODULES),
        ("PipelineExecutionError", _ERROR_MODULES),
        ("ActionResult", _RESULT_MODULES),
        ("ActionStatus", _RESULT_MODULES),
        ("FallbackAttempt", _RESULT_MODULES),
        ("PipelineResult", _RESULT_MODULES),
        ("RunProvenance", _RESULT_MODULES),
        ("OutputArtifact", _RESULT_MODULES),
        ("TransformInput", _ADAPTER_MODULES),
        ("TransformAdapter", _ADAPTER_MODULES),
        ("CallableTransform", _ADAPTER_MODULES),
        ("SinkAdapter", _ADAPTER_MODULES),
        ("DestinationError", _ERROR_MODULES),
        ("Destination", {"pyxsd.pipeline.sinks"}),
        ("FileDestination", {"pyxsd.pipeline.sinks"}),
        ("SinkReceipt", {"pyxsd.pipeline.sinks"}),
        ("XmlFileSink", {"pyxsd.pipeline.sinks"}),
        ("BinaryFileSink", {"pyxsd.pipeline.sinks"}),
        ("Pipeline", {"pyxsd.pipeline.facade"}),
    ],
)
def test_exports_load_exact_module_sets(name, expected):
    subprocess.run(
        [
            sys.executable,
            "-c",
            dedent(
                """
                import sys
                import pyxsd.pipeline as pipeline

                name, *expected = sys.argv[1:]
                baseline = set(sys.modules)
                getattr(pipeline, name)
                actual = {m for m in set(sys.modules) - baseline if m.startswith("pyxsd.")}
                assert actual == set(expected), (name, sorted(actual), expected)
                """
            ),
            name,
            *sorted(expected),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_json_adapter_constructors_do_not_load_engines():
    subprocess.run(
        [
            sys.executable,
            "-c",
            dedent(
                """
                import sys
                import pyxsd.pipeline as pipeline

                importer = pipeline.JsonTextImporter
                validator = pipeline.JsonSchemaValidator
                before_construction = set(sys.modules)
                importer()
                validator(True)
                try:
                    importer(limits=1)
                except TypeError as error:
                    assert str(error) == "limits must be a JsonLimits or None"
                else:
                    raise AssertionError("an integer is not a JsonLimits")
                assert {m for m in set(sys.modules) - before_construction if m.startswith("pyxsd.")} == set()
                assert "pyxsd.schemaless" not in sys.modules
                assert "pyxsd.resource_policy" not in sys.modules
                assert "pyxsd.json_schema" not in sys.modules
                assert "jsonschema" not in sys.modules
                """
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_transform_sink_and_facade_construction_do_not_load_xslt():
    subprocess.run(
        [
            sys.executable,
            "-c",
            dedent(
                """
                import sys
                import pyxsd.pipeline as pipeline

                pipeline.Pipeline()
                pipeline.XmlFileSink()
                pipeline.BinaryFileSink()
                pipeline.CallableTransform(lambda input: input.document)
                assert not any(m == "pyxsd.xslt" or m.startswith("pyxsd.xslt.") for m in sys.modules)
                """
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_pipeline_unknown_attribute_raises_attribute_error():
    import pyxsd.pipeline

    with pytest.raises(AttributeError, match="missing"):
        _ = pyxsd.pipeline.missing
