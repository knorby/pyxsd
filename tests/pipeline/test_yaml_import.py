"""Pipeline import of selected YAML text and retention of native YAML documents."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import FrozenInstanceError
from datetime import date
from textwrap import dedent

import pytest

from pyxsd import schemaless
from pyxsd.pipeline import (
    AdapterContext,
    AdapterExecutionError,
    DocumentProvenance,
    FormatRef,
    ImportAdapter,
    ImportedOccurrence,
    ImportOutcome,
    JsonTextImporter,
    Occurrence,
    PipelineDocument,
    PlanBuilder,
    SourceRef,
    XPathSelector,
)
from pyxsd.pipeline.executor import execute_plan
from pyxsd.pipeline.yaml import YAML_FORMAT, YamlImportAdapter
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xsd_data_types import Date

XSD_NS = "http://www.w3.org/2001/XMLSchema"


def _occurrence(item, *, action_id="select", source_id="source"):
    provenance = DocumentProvenance(SourceRef(source_id))
    node_id = 1 if isinstance(item, XdmNode) else None
    return Occurrence(item, action_id, provenance, 0, node_id, None)


def _import(occurrence, adapter=None):
    context = AdapterContext("import-yaml")
    if adapter is None:
        adapter = YamlImportAdapter()
    return adapter.import_occurrence(occurrence, context)


def _pipeline_document(xml: bytes):
    return PipelineDocument(
        (XdmDocument.parse(xml),),
        FormatRef("text/xml"),
        provenance=DocumentProvenance(SourceRef("input.xml")),
    )


def test_adapter_fields_protocol_and_defaults():
    adapter = YamlImportAdapter()
    assert isinstance(adapter, ImportAdapter)
    assert adapter.adapter_id == "import.yaml.document"
    assert adapter.config_digest is None
    assert FormatRef("application/yaml", representation="xdm-sequence") == YAML_FORMAT
    assert not hasattr(adapter, "__dict__")
    with pytest.raises(FrozenInstanceError):
        adapter.adapter_id = "other"
    custom = YamlImportAdapter("custom.yaml", "a" * 64)
    assert custom.adapter_id == "custom.yaml"
    assert custom.config_digest == "a" * 64
    assert custom == YamlImportAdapter(adapter_id="custom.yaml", config_digest="a" * 64)


def test_import_string_atomic_keeps_native_yaml_and_converts_to_xdm():
    occurrence = _occurrence(
        XdmAtomic.string("a: 1\nitems: [2, null]\nday: 2001-12-14\n"),
        source_id="doc.xml",
    )
    context = AdapterContext("import-yaml")
    result = YamlImportAdapter().import_occurrence(occurrence, context)

    assert type(result) is ImportOutcome
    assert isinstance(result.native, schemaless.YamlDocument)
    assert result.native.source == "<memory>"
    assert result.native.to_data() == {
        "a": 1,
        "items": [2, None],
        "day": date(2001, 12, 14),
    }
    assert type(result.document) is PipelineDocument
    assert result.document.format == FormatRef("application/yaml", representation="xdm-sequence")
    assert result.document.format == YAML_FORMAT
    assert result.document.resources is None
    assert len(result.document.xdm) == 1
    root = result.document.xdm[0]
    assert isinstance(root, XdmMap)
    assert root.get(XdmAtomic.string("a")) == (XdmAtomic.integer(1),)
    items = root.get(XdmAtomic.string("items"))[0]
    assert isinstance(items, XdmArray)
    assert items.get(1) == (XdmAtomic.integer(2),)
    assert items.get(2) == ()
    [day] = root.get(XdmAtomic.string("day"))
    assert day.type_name == f"{{{XSD_NS}}}date"
    assert day.datatype is Date
    assert day.lexical == "2001-12-14"

    provenance = result.document.provenance
    assert provenance.action_id == context.action_id
    assert len(provenance.parents) == 1
    assert provenance.parents[0] is occurrence.origin
    assert provenance.source is occurrence.origin.source


def test_import_untyped_atomic_and_text_node_occurrences():
    for item in (
        XdmAtomic.untyped_atomic("value: yes\n"),
        XdmAtomic.string("value: yes\n"),
    ):
        outcome = _import(_occurrence(item))
        assert outcome.native.to_data() == {"value": True}
        [value] = outcome.document.xdm[0].get(XdmAtomic.string("value"))
        assert value == XdmAtomic.boolean(True)

    document = _pipeline_document(b"<root><payload>value: no</payload></root>")
    (selected,) = XPathSelector("/root/payload/text()").evaluate(document, action_id="pick")
    context = AdapterContext("import-yaml")
    outcome = YamlImportAdapter().import_occurrence(selected, context)
    assert outcome.native.to_data() == {"value": False}
    provenance = outcome.document.provenance
    assert provenance.action_id == context.action_id
    assert provenance.parents == (document.provenance,)
    assert provenance.parents[0] is document.provenance
    assert provenance.source is document.provenance.source


def test_import_null_root_produces_an_empty_xdm_sequence_with_yaml_format():
    outcome = _import(_occurrence(XdmAtomic.string("null\n")))
    assert outcome.native.to_data() is None
    assert outcome.document.xdm == ()
    assert outcome.document.format == FormatRef("application/yaml", representation="xdm-sequence")


def test_import_malformed_yaml_is_operational_and_keeps_parse_evidence():
    with pytest.raises(schemaless.YamlParseError, match="expected the node content") as caught:
        _import(_occurrence(XdmAtomic.string("a: ]\n")))
    error = caught.value
    assert error.source == "<memory>"
    assert (error.line, error.column) == (1, 4)


def test_import_passes_through_engine_errors_and_native_kind_errors(monkeypatch):
    failure = schemaless.YamlParseError("original parse exception")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(schemaless, "from_yaml", fail)
    with pytest.raises(schemaless.YamlParseError) as error:
        _import(_occurrence(XdmAtomic.string("a: 1")))
    assert error.value is failure

    monkeypatch.undo()
    with pytest.raises(TypeError, match=r"null.*XDM map key") as native_error:
        _import(_occurrence(XdmAtomic.string("null: value\n")))
    assert "pointer ''" in str(native_error.value)


def test_import_does_not_convert_json_or_toml_implicitly(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("JSON/TOML parsers must not be invoked by YAML import")

    monkeypatch.setattr(schemaless, "from_json", reject)
    monkeypatch.setattr(schemaless, "from_toml", reject)
    outcome = _import(_occurrence(XdmAtomic.string('{"a": [1, true]}')))
    assert outcome.native.to_data() == {"a": [1, True]}
    with pytest.raises(schemaless.YamlParseError):
        _import(_occurrence(XdmAtomic.string("a: [\n")))
    assert isinstance(JsonTextImporter(), ImportAdapter)


@pytest.mark.parametrize(
    ("expression", "kind"),
    [
        ("/root", "element"),
        ("/", "document"),
        ("/root/@id", "attribute"),
        ("/root/comment()", "comment"),
        ("/root/processing-instruction()", "processing-instruction"),
        ("map{}", "map"),
        ("[]", "array"),
        ("function() { 1 }", "function"),
    ],
)
def test_import_rejects_non_text_node_occurrence_kinds(expression, kind):
    source = _pipeline_document(b'<root id="1"><!--comment--><?test value?></root>')
    (selected,) = XPathSelector(expression).evaluate(source, action_id="select")
    with pytest.raises(AdapterExecutionError, match=f"import-yaml.*{kind}") as error:
        _import(selected)
    assert error.value.reason == "shape"
    assert error.value.adapter_id == "import.yaml.document"


@pytest.mark.parametrize(
    "item",
    [
        XdmAtomic.integer(1),
        XdmAtomic.boolean(True),
        XdmAtomic.any_uri("urn:x"),
        XdmMap.empty(),
        XdmArray(),
    ],
    ids=["integer", "boolean", "anyURI", "map", "array"],
)
def test_import_rejects_non_string_atomics_and_other_items(item):
    with pytest.raises(AdapterExecutionError, match="import-yaml") as error:
        _import(_occurrence(item))
    assert error.value.reason == "shape"
    assert error.value.adapter_id == "import.yaml.document"


class _Occurrence(Occurrence):
    pass


class _Context(AdapterContext):
    pass


def test_import_rejects_invalid_call_argument_types():
    importer = YamlImportAdapter()
    occurrence = _occurrence(XdmAtomic.string("a: 1"))
    context = AdapterContext("import-yaml")
    document = importer.import_occurrence(occurrence, context).document
    imported = ImportedOccurrence.from_occurrence(occurrence, document, action_id="import-yaml")
    with pytest.raises(TypeError, match="occurrence"):
        importer.import_occurrence(imported, context)
    with pytest.raises(TypeError, match="occurrence"):
        importer.import_occurrence(object(), context)
    with pytest.raises(TypeError, match="context"):
        importer.import_occurrence(occurrence, object())
    with pytest.raises(TypeError, match="context"):
        importer.import_occurrence(occurrence, _Context("import-yaml"))
    assert document.format == YAML_FORMAT


def test_pipeline_execution_imports_selected_yaml_occurrences():
    source = _pipeline_document(
        b"<root><payload>a: 1</payload><payload>b: [2, null]</payload></root>"
    )
    selector = XPathSelector("/root/payload/text()")
    builder = PlanBuilder()
    builder.select("picked", source="input", selector=selector)
    builder.import_occurrences("parse", source="picked", using=YamlImportAdapter())
    result = execute_plan(builder.build("parse"), source)

    imported = result.actions["parse"].occurrences
    assert len(imported) == 2
    expected = [{"a": 1}, {"b": [2, None]}]
    for position, occurrence in enumerate(imported):
        assert type(occurrence) is ImportedOccurrence
        assert isinstance(occurrence.native, schemaless.YamlDocument)
        assert occurrence.native.to_data() == expected[position]
        assert occurrence.document.format == FormatRef(
            "application/yaml", representation="xdm-sequence"
        )
        assert occurrence.document.provenance.action_id == "parse"
        assert occurrence.document.provenance.parents == (source.provenance,)
    assert "import.yaml.document" in result.provenance.adapter_ids


def test_import_adapter_is_exported_lazily_from_pyxsd_pipeline():
    script = dedent(
        """
        import sys
        import pyxsd.pipeline as pipeline

        assert "pyxsd.pipeline.yaml" not in sys.modules
        assert "pyxsd.schemaless" not in sys.modules
        assert "yaml" not in sys.modules
        assert "YamlImportAdapter" in pipeline.__all__
        adapter_type = pipeline.YamlImportAdapter
        assert adapter_type.__module__ == "pyxsd.pipeline.yaml"
        adapter = adapter_type()
        assert adapter.adapter_id == "import.yaml.document"
        assert "pyxsd.schemaless" not in sys.modules
        assert "yaml" not in sys.modules

        from pyxsd.pipeline import (
            AdapterContext,
            DocumentProvenance,
            Occurrence,
            SourceRef,
        )
        from pyxsd.xdm import XdmAtomic

        occurrence = Occurrence(
            XdmAtomic.string("a: 1"),
            "select",
            DocumentProvenance(SourceRef("source")),
            0,
            None,
            None,
        )
        outcome = adapter.import_occurrence(occurrence, AdapterContext("import-yaml"))
        assert "pyxsd.schemaless" in sys.modules
        assert "yaml" in sys.modules
        assert outcome.native.to_data() == {"a": 1}
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
