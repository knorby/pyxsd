"""Source loading, provenance, error, and budget contracts for Schematron.

The loader is the only path by which an ISO Schematron schema becomes an
immutable source model.  It admits bytes once, builds one ``SourceIndex`` and
one XDM tree from those same bytes, and preserves the exact source occurrence,
base URI, language, and namespace context on immutable wrappers.  Compile
diagnostics and budget exhaustion stay distinct from instance invalidity.
"""

from __future__ import annotations

import hashlib
import io
import pickle
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation, PathStep, SourceTextSpan
from pyxsd.namespaces import XML_NS, NamespaceContext, clark, parse_with_namespaces
from pyxsd.relaxng.schema import RelaxNGSchema
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schematron.errors import (
    SchematronCompileError,
    SchematronError,
    SchematronEvaluationError,
    SchematronLimitError,
)
from pyxsd.schematron.ir import SCHEMATRON_NS, SourceElement, SourceSchema
from pyxsd.schematron.limits import (
    SchematronBudgetCounter,
    SchematronCompileLimits,
    SchematronValidationLimits,
)
from pyxsd.schematron.resources import load_schema_source
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy
from pyxsd.xslt.runtime.frames import ExecutionLimits

SCHEMA = f"""<?xml version="1.0"?>
<s:schema xmlns:s="{SCHEMATRON_NS}"
          xmlns:ex="urn:example"
          xmlns="urn:default"
          xml:lang="en"
          xml:base="rules/">
  <s:pattern id="p">
    <s:rule context="ex:item" xml:lang="fr">
      <s:assert test="@id">ok</s:assert>
    </s:rule>
    <s:rule context="ex:other" xml:lang="">
      <s:assert test="@id">ok</s:assert>
    </s:rule>
  </s:pattern>
</s:schema>
"""

MINIMAL = f'<schema xmlns="{SCHEMATRON_NS}"><pattern/></schema>'

ROOT_NAME = clark(SCHEMATRON_NS, "schema")
LIBRARY_NAME = clark(SCHEMATRON_NS, "library")


class NamedStream(io.BytesIO):
    """A binary stream that carries a source name, like an open file."""

    def __init__(self, data: bytes, name: str) -> None:
        super().__init__(data)
        self.name = name


class RecordingPolicy:
    """A resource policy that records every admission and parse."""

    def __init__(
        self,
        content: bytes,
        *,
        source_id: str = "<memory>",
        parse_error: Exception | None = None,
    ) -> None:
        self.content = content
        self.source_id = source_id
        self.parse_error = parse_error
        self.reads: list[tuple[str, str | None, str]] = []
        self.parsed: list[str] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        return ResourceData(self.source_id, self.content)

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        self.parsed.append(data.source_id)
        if self.parse_error is not None:
            raise self.parse_error
        return parse_with_namespaces(io.BytesIO(data.content), context)


def test_loads_schema_root_with_exact_provenance(tmp_path: Path) -> None:
    path = tmp_path / "schema.sch"
    path.write_text(SCHEMA, encoding="utf-8")

    schema = load_schema_source(path)

    root = schema.root
    assert root.element.kind is NodeKind.ELEMENT
    assert root.element.name == ROOT_NAME
    assert root.origin == IssueLocation(str(path), (PathStep(ROOT_NAME, 1),))
    assert root.origin is not None and root.origin.span is None
    assert root.base_uri == (tmp_path / "rules").resolve().as_uri() + "/"
    assert root.language == "en"
    assert dict(root.namespaces) == {
        "": "urn:default",
        "ex": "urn:example",
        "s": SCHEMATRON_NS,
        "xml": XML_NS,
    }

    assert len(schema.resources) == 1
    document = schema.resources[0]
    assert document is root.element.document
    assert document.source_name == str(path)
    assert document.document_uri == path.resolve().as_uri()
    assert document.source_index.content == path.read_bytes()
    assert document.source_index.digest == hashlib.sha256(path.read_bytes()).hexdigest()

    assert len(root.children) == 1
    pattern = root.children[0]
    assert pattern.element is next(
        child for child in root.element.children if child.kind is NodeKind.ELEMENT
    )
    assert pattern.element.name == clark(SCHEMATRON_NS, "pattern")
    assert pattern.base_uri == root.base_uri
    assert pattern.language == "en"
    assert pattern.namespaces == root.namespaces

    rules = [child for child in pattern.children if child.element.local_name == "rule"]
    assert len(rules) == 2
    assert rules[0].language == "fr"
    assert rules[1].language is None


def test_source_wrappers_are_immutable_and_do_not_mutate_the_xdm() -> None:
    schema = load_schema_source(io.StringIO(SCHEMA))
    root = schema.root

    element = root.element
    reference = XdmDocument.parse(SCHEMA.encode("utf-8"), source_name="<memory>")
    expected = reference.root_element
    assert [attribute.name for attribute in element.attributes] == [
        attribute.name for attribute in expected.attributes
    ]
    assert [child.kind for child in element.children] == [child.kind for child in expected.children]
    assert [child.name for child in element.children] == [child.name for child in expected.children]
    assert element.string_value == expected.string_value
    assert element.attribute(f"{{{XML_NS}}}lang") is not None
    assert element.attribute("base_uri") is None

    with pytest.raises(FrozenInstanceError):
        root.base_uri = "urn:changed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        schema.resources = ()  # type: ignore[misc]
    with pytest.raises(TypeError):
        root.namespaces["x"] = "urn:changed"  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        root.children = ()  # type: ignore[misc]

    rebuilt = SourceElement(
        element=root.element,
        base_uri=root.base_uri,
        language=root.language,
        namespaces=dict(root.namespaces),
        children=list(root.children),
        origin=root.origin,
    )
    assert rebuilt.namespaces == root.namespaces
    assert isinstance(rebuilt.children, tuple)
    assert rebuilt.children == root.children
    with pytest.raises(TypeError):
        rebuilt.namespaces["x"] = "urn:changed"  # type: ignore[index]


def test_anonymous_stream_has_no_base_and_retains_its_bytes() -> None:
    schema = load_schema_source(io.StringIO(MINIMAL))
    root = schema.root

    assert root.base_uri is None
    assert root.language is None
    assert root.origin == IssueLocation("<memory>", (PathStep(ROOT_NAME, 1),))
    assert root.children[0].base_uri is None
    assert dict(root.namespaces) == {"": SCHEMATRON_NS, "xml": XML_NS}

    document = schema.resources[0]
    assert document.source_name == "<memory>"
    assert document.document_uri is None
    assert document.source_index.content == MINIMAL.encode("utf-8")


def test_named_stream_keeps_its_name_and_document_uri(tmp_path: Path) -> None:
    path = tmp_path / "stream.sch"
    schema = load_schema_source(NamedStream(MINIMAL.encode("utf-8"), str(path)))

    assert schema.resources[0].source_name == str(path)
    assert schema.resources[0].document_uri == path.resolve().as_uri()
    assert schema.root.base_uri == path.resolve().as_uri()


def test_text_stream_is_encoded_once_for_index_and_xdm() -> None:
    source = f'<schema xmlns="{SCHEMATRON_NS}" xml:lang="fr-CA"><pattern/></schema>'
    schema = load_schema_source(io.StringIO(source))

    document = schema.resources[0]
    assert document.source_index.content == source.encode("utf-8")
    assert schema.root.language == "fr-CA"
    assert document.source_index.content.decode("utf-8") == source


@pytest.mark.parametrize(
    ("source_id", "document_uri"),
    [
        ("https://example.test/schema.sch", "https://example.test/schema.sch"),
        ("/virtual/schema.sch", Path("/virtual/schema.sch").as_uri()),
        ("schema.sch", Path("schema.sch").resolve().as_uri()),
        ("<memory>", None),
    ],
)
def test_policy_admits_once_and_keeps_the_canonical_source(
    source_id: str, document_uri: str | None
) -> None:
    policy = RecordingPolicy(MINIMAL.encode("utf-8"), source_id=source_id)

    schema = load_schema_source("schema.sch", resource_policy=policy)

    assert policy.reads == [("schema.sch", None, "schema")]
    assert policy.parsed == [source_id]
    document = schema.resources[0]
    assert document.source_name == source_id
    assert document.document_uri == document_uri
    assert schema.root.origin == IssueLocation(source_id, (PathStep(ROOT_NAME, 1),))


def test_policy_parse_failure_is_a_compile_error() -> None:
    policy = RecordingPolicy(MINIMAL.encode("utf-8"), parse_error=ET.ParseError("not well-formed"))

    with pytest.raises(SchematronCompileError, match="not well-formed"):
        load_schema_source("schema.sch", resource_policy=policy)


def test_malformed_xml_is_a_compile_error_with_provenance() -> None:
    with pytest.raises(SchematronCompileError) as info:
        load_schema_source(io.StringIO(f'<schema xmlns="{SCHEMATRON_NS}">'))

    error = info.value
    assert isinstance(error, PyXSDError)
    assert "malformed XML" in str(error)
    assert "<memory>" in str(error)


@pytest.mark.parametrize(
    ("source", "name", "fragment"),
    [
        ("<root/>", "root", "expected a Schematron schema root"),
        ('<schema xmlns="urn:other"/>', clark("urn:other", "schema"), "expected a Schematron"),
        (
            f'<library xmlns="{SCHEMATRON_NS}"/>',
            LIBRARY_NAME,
            "2025 library root is not supported",
        ),
    ],
)
def test_unsupported_root_is_a_compile_error_with_location(
    source: str, name: str, fragment: str
) -> None:
    with pytest.raises(SchematronCompileError) as info:
        load_schema_source(io.StringIO(source))

    error = info.value
    assert error.location == IssueLocation("<memory>", (PathStep(name, 1),))
    assert fragment in str(error)
    assert str(error).startswith("<memory>: ")


def test_missing_schema_file_is_a_compile_error(tmp_path: Path) -> None:
    path = tmp_path / "absent.sch"

    with pytest.raises(SchematronCompileError, match="could not be opened") as info:
        load_schema_source(path)

    assert str(path) in str(info.value)


def test_remote_schema_needs_a_policy() -> None:
    with pytest.raises(ResourcePolicyError, match="remote"):
        load_schema_source("https://example.test/schema.sch")


_SPAN = SourceTextSpan(0, 1, 3, 4, 3, 5)


@pytest.mark.parametrize(
    ("location", "message"),
    [
        (None, "boom"),
        (IssueLocation(None, ()), "boom"),
        (IssueLocation("src.sch", ()), "src.sch: boom"),
        (IssueLocation(None, (), span=_SPAN), "3:4: boom"),
        (IssueLocation("src.sch", (), span=_SPAN), "src.sch:3:4: boom"),
    ],
)
def test_compile_error_renders_available_provenance(
    location: IssueLocation | None, message: str
) -> None:
    error = SchematronCompileError("boom", location=location)

    assert str(error) == message
    assert error.location == location


def test_error_hierarchy_shares_the_pyxsd_root() -> None:
    assert issubclass(SchematronError, PyXSDError)
    assert issubclass(SchematronCompileError, SchematronError)
    assert issubclass(SchematronEvaluationError, SchematronError)
    assert issubclass(SchematronLimitError, SchematronError)


@pytest.mark.parametrize(
    ("factory", "field_names"),
    [
        (
            SchematronCompileLimits,
            ("max_resources", "max_expanded_elements", "max_expressions"),
        ),
        (SchematronValidationLimits, ("max_outcomes",)),
    ],
)
def test_budgets_reject_negative_boolean_and_non_integer_values(
    factory: type[SchematronCompileLimits] | type[SchematronValidationLimits],
    field_names: tuple[str, ...],
) -> None:
    assert tuple(field.name for field in fields(factory))[: len(field_names)] == field_names
    for field_name in field_names:
        for value in (-1, True, False, "1", 1.5):
            with pytest.raises(ValueError, match=field_name):
                factory(**{field_name: value})  # type: ignore[arg-type]


def test_zero_is_a_valid_inclusive_budget() -> None:
    compile_limits = SchematronCompileLimits(
        max_resources=0, max_expanded_elements=0, max_expressions=0
    )
    validation_limits = SchematronValidationLimits(max_outcomes=0, execution=ExecutionLimits())

    assert compile_limits.max_resources == 0
    assert compile_limits.max_expanded_elements == 0
    assert compile_limits.max_expressions == 0
    assert validation_limits.max_outcomes == 0
    assert validation_limits.execution.max_frames == ExecutionLimits().max_frames


def test_zero_budget_raises_on_the_first_unit_of_work() -> None:
    counter = SchematronBudgetCounter(
        "compile", SchematronCompileLimits(max_resources=0, max_expressions=2)
    )
    assert counter.stage == "compile"

    counter.observe("max_resources", 0)
    with pytest.raises(SchematronLimitError) as zero:
        counter.consume("max_resources")

    assert (zero.value.stage, zero.value.budget, zero.value.configured) == (
        "compile",
        "max_resources",
        0,
    )
    assert zero.value.observed == 1

    counter.consume("max_expressions", 2)
    with pytest.raises(SchematronLimitError) as over:
        counter.consume("max_expressions")
    assert over.value.configured == 2
    assert over.value.observed == 3


def test_validation_budget_counter_uses_the_shared_contract() -> None:
    counter = SchematronBudgetCounter("validation", SchematronValidationLimits(max_outcomes=0))

    with pytest.raises(SchematronLimitError) as info:
        counter.consume("max_outcomes")
    assert info.value.stage == "validation"
    assert info.value.budget == "max_outcomes"

    with pytest.raises(ValueError, match="max_resources"):
        counter.consume("max_resources")


def test_observe_checks_a_high_water_mark_without_charging() -> None:
    counter = SchematronBudgetCounter("compile", SchematronCompileLimits(max_resources=1))

    counter.observe("max_resources", 1)
    with pytest.raises(SchematronLimitError) as info:
        counter.observe("max_resources", 2)
    assert info.value.observed == 2

    counter.consume("max_resources")
    with pytest.raises(SchematronLimitError):
        counter.consume("max_resources")


def test_validation_execution_must_be_an_execution_limits_value() -> None:
    with pytest.raises(TypeError, match="ExecutionLimits"):
        SchematronValidationLimits(execution=object())  # type: ignore[arg-type]


def test_unlimited_counter_never_raises() -> None:
    counter = SchematronBudgetCounter("compile")

    assert counter.consume("max_resources", 1_000_000) is None
    assert counter.observe("max_expanded_elements", 1_000_000) is None


@pytest.mark.parametrize(
    ("operation", "budget", "amount"),
    [
        ("consume", "unknown", 1),
        ("consume", "max_resources", -1),
        ("consume", "max_resources", True),
        ("observe", "unknown", 1),
        ("observe", "max_resources", -1),
        ("observe", "max_resources", True),
    ],
)
def test_counter_rejects_invalid_requests(operation: str, budget: str, amount: int) -> None:
    counter = SchematronBudgetCounter("compile", SchematronCompileLimits(max_resources=1))

    with pytest.raises(ValueError):
        if operation == "consume":
            counter.consume(budget, amount)
        else:
            counter.observe(budget, amount)


def test_limit_error_pickles_with_its_typed_fields() -> None:
    error = SchematronLimitError("compile", "max_expanded_elements", 4, 5)

    restored = pickle.loads(pickle.dumps(error))

    assert isinstance(restored, SchematronLimitError)
    assert restored.stage == "compile"
    assert restored.budget == "max_expanded_elements"
    assert restored.configured == 4
    assert restored.observed == 5
    assert str(restored) == str(error)
    assert "configured 4, observed 5" in str(restored)


@pytest.mark.parametrize("extra", ["xml_policy", "xml_limits"])
def test_parser_options_are_rejected_with_a_resource_policy(extra: str) -> None:
    option = XmlParserPolicy.default() if extra == "xml_policy" else XmlLimits(max_bytes=10)
    policy = RecordingPolicy(MINIMAL.encode("utf-8"))

    with pytest.raises(ValueError) as source_error:
        load_schema_source("schema.sch", resource_policy=policy, **{extra: option})
    with pytest.raises(ValueError) as relaxng_error:
        RelaxNGSchema.compile("schema.sch", resource_policy=policy, **{extra: option})

    assert str(source_error.value) == str(relaxng_error.value)
    assert policy.reads == []


def test_xml_policy_denial_is_an_operational_error() -> None:
    source = (
        f'<!DOCTYPE schema [<!ENTITY boom "x">]><schema xmlns="{SCHEMATRON_NS}">&boom;</schema>'
    )

    with pytest.raises(ResourcePolicyError):
        load_schema_source(io.StringIO(source), xml_policy=XmlParserPolicy.strict())


def test_xml_limits_are_enforced_before_the_source_model_exists() -> None:
    with pytest.raises(ResourcePolicyError, match="max_elements"):
        load_schema_source(io.StringIO(SCHEMA), xml_limits=XmlLimits(max_elements=1))


def test_source_schema_exposes_immutable_wrappers() -> None:
    schema = load_schema_source(io.StringIO(MINIMAL))

    assert isinstance(schema, SourceSchema)
    assert isinstance(schema.root, SourceElement)
    assert isinstance(schema.root.children, tuple)
    assert isinstance(schema.resources, tuple)
    assert all(isinstance(child, SourceElement) for child in schema.root.children)
