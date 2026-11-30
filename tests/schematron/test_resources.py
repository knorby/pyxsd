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
from pyxsd.resource_refs import classify_resource
from pyxsd.schematron.errors import (
    SchematronCompileError,
    SchematronError,
    SchematronEvaluationError,
    SchematronLimitError,
)
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import (
    ASSERT_NAME,
    EXTENDS_NAME,
    GROUP_NAME,
    INCLUDE_NAME,
    LET_NAME,
    PARAM_NAME,
    PATTERN_NAME,
    PHASE_NAME,
    REPORT_NAME,
    RULES_NAME,
    SCHEMATRON_NS,
    SourceElement,
    SourceSchema,
)
from pyxsd.schematron.limits import (
    SchematronBudgetCounter,
    SchematronCompileLimits,
    SchematronValidationLimits,
)
from pyxsd.schematron.resources import load_schema_source, resolve_resources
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

_GRAMMAR_2025 = Path(__file__).parent / "fixtures" / "schematron-2025.rnc"
_GRAMMAR_2025_LICENSE = Path(__file__).parent / "fixtures" / "schematron-2025.LICENSE"
_GRAMMAR_2025_SOURCE = Path(__file__).parent / "fixtures" / "schematron-2025.SOURCE.md"
_GRAMMAR_2025_SHA256 = "8ddfb4721602b4e3996b61e5414c61b69304f620998d83f3ed20cc4af05b76d5"

RECOGNITION_SCHEMA = f"""<?xml version="1.0"?>
<s:schema xmlns:s="{SCHEMATRON_NS}"
          xmlns:e="urn:example"
          schematronEdition="2025">
  <s:title>2025 constructs</s:title>
  <s:ns prefix="e" uri="urn:example"/>
  <s:p>A paragraph.</s:p>
  <s:param name="external" value="1"/>
  <s:let name="v" as="xs:string" value="'x'"/>
  <s:phase id="ph" when="true()" from="/">
    <s:active pattern="p"/>
  </s:phase>
  <s:rules id="defs">
    <s:rule abstract="true" id="base">
      <s:assert test="true()">base</s:assert>
    </s:rule>
  </s:rules>
  <s:group id="grp">
    <s:rule context="/">
      <s:report test="true()" severity="info">reported</s:report>
    </s:rule>
  </s:group>
  <s:pattern id="p">
    <s:rule context="/" visit-each=".">
      <s:assert test="true()" severity="warning">ok</s:assert>
    </s:rule>
  </s:pattern>
</s:schema>
"""

LIBRARY = f"""<?xml version="1.0"?>
<s:library xmlns:s="{SCHEMATRON_NS}"
           xmlns:e="urn:example"
           xml:lang="en">
  <s:title>Shared definitions</s:title>
  <s:rules id="defs">
    <s:rule abstract="true" id="base">
      <s:assert test="@id">ok</s:assert>
    </s:rule>
  </s:rules>
  <s:pattern id="shared">
    <s:rule context="e:item">
      <s:assert test="@id">ok</s:assert>
    </s:rule>
  </s:pattern>
</s:library>
"""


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
        ("<root/>", "root", "expected a Schematron schema"),
        ('<schema xmlns="urn:other"/>', clark("urn:other", "schema"), "expected a Schematron"),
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


# -- Pinned ISO/IEC 19757-3:2025 grammar -------------------------------------


def test_pinned_2025_grammar_matches_the_upstream_digest() -> None:
    assert hashlib.sha256(_GRAMMAR_2025.read_bytes()).hexdigest() == _GRAMMAR_2025_SHA256


def test_pinned_2025_grammar_provenance_records_the_upstream_revision() -> None:
    source = _GRAMMAR_2025_SOURCE.read_text(encoding="utf-8")
    license_text = _GRAMMAR_2025_LICENSE.read_text(encoding="utf-8")

    assert "https://github.com/Schematron/schema.git" in source
    assert "f12483d056f97feac7630dea1949449d72741271" in source
    assert _GRAMMAR_2025_SHA256 in source
    assert "unofficial working copy" in source
    assert "Permission is hereby granted" in license_text
    assert "WARRANTY OF ANY KIND" in license_text
    assert "THIS SCHEMA HAS BEEN MODIFIED" in license_text
    assert "SHOULD NOT BE INTERPRETED AS COMPLYING WITH THAT STANDARD" in license_text


def test_pinned_2025_grammar_validates_a_schema_and_a_library_offline() -> None:
    grammar = RelaxNGSchema.compile(_GRAMMAR_2025)

    for label, source in (("schema", RECOGNITION_SCHEMA), ("library", LIBRARY)):
        document = grammar.parse(io.StringIO(source), typed=False)
        assert not document.report.has_errors, (
            label,
            [issue.format() for issue in document.report.errors],
        )


def test_pinned_2025_grammar_rejects_an_unknown_schematron_element() -> None:
    grammar = RelaxNGSchema.compile(_GRAMMAR_2025)

    document = grammar.parse(
        io.StringIO(f'<schema xmlns="{SCHEMATRON_NS}"><bogus/></schema>'),
        typed=False,
    )

    assert document.report.has_errors


def test_library_root_is_admitted_for_later_inclusion(tmp_path: Path) -> None:
    path = tmp_path / "library.sch"
    path.write_text(LIBRARY, encoding="utf-8")

    schema = load_schema_source(path)

    root = schema.root
    assert root.element.name == LIBRARY_NAME
    assert root.origin == IssueLocation(str(path), (PathStep(LIBRARY_NAME, 1),))
    assert root.language == "en"
    assert [child.element.local_name for child in root.children] == ["title", "rules", "pattern"]
    assert schema.resources[0].source_index.content == path.read_bytes()


def test_foreign_content_of_a_library_is_preserved_for_later_use() -> None:
    note = clark("urn:foreign", "note")
    child = clark("urn:foreign", "child")
    source = (
        f'<library xmlns="{SCHEMATRON_NS}" xmlns:f="urn:foreign">'
        '<f:note id="n"><f:child/></f:note></library>'
    )

    schema = load_schema_source(io.StringIO(source))

    wrapper = schema.root.children[0]
    assert wrapper.element.name == note
    assert wrapper.origin == IssueLocation(
        "<memory>", (PathStep(LIBRARY_NAME, 1), PathStep(note, 1))
    )
    assert wrapper.children[0].element.name == child


def test_a_library_document_can_supply_an_included_fragment(tmp_path: Path) -> None:
    library_path = tmp_path / "library.sch"
    library_path.write_text(LIBRARY, encoding="utf-8")
    root_path = tmp_path / "root.sch"
    root_path.write_text(_schema('<s:include href="library.sch#shared"/>'), encoding="utf-8")

    resolved = resolve_resources(load_schema_source(root_path))

    assert tuple(_identifier(child) for child in resolved.root.children) == ("shared",)
    included = resolved.root.children[0]
    assert included.origin is not None
    assert included.origin.source == str(library_path.resolve())


def test_source_model_recognizes_2025_constructs_with_their_origins() -> None:
    schema = load_schema_source(io.StringIO(RECOGNITION_SCHEMA))
    title, ns, paragraph, param, let, phase, rules, group, pattern = schema.root.children
    root_step = PathStep(ROOT_NAME, 1)

    assert title.element.local_name == "title"
    assert ns.element.local_name == "ns"
    assert paragraph.element.local_name == "p"

    assert param.element.name == PARAM_NAME
    assert (param.attribute("name"), param.attribute("value")) == ("external", "1")
    assert param.origin == IssueLocation("<memory>", (root_step, PathStep(PARAM_NAME, 1)))

    assert let.element.name == LET_NAME
    assert let.attribute("as") == "xs:string"
    assert let.origin == IssueLocation("<memory>", (root_step, PathStep(LET_NAME, 1)))

    assert phase.element.name == PHASE_NAME
    assert (phase.attribute("when"), phase.attribute("from")) == ("true()", "/")
    assert phase.origin == IssueLocation("<memory>", (root_step, PathStep(PHASE_NAME, 1)))

    assert rules.element.name == RULES_NAME
    assert rules.origin == IssueLocation("<memory>", (root_step, PathStep(RULES_NAME, 1)))

    assert group.element.name == GROUP_NAME
    assert group.origin == IssueLocation("<memory>", (root_step, PathStep(GROUP_NAME, 1)))
    group_report = group.children[0].children[0]
    assert group_report.element.name == REPORT_NAME
    assert group_report.attribute("severity") == "info"

    assert pattern.element.name == PATTERN_NAME
    rule = pattern.children[0]
    assert rule.attribute("visit-each") == "."
    assert rule.origin == IssueLocation(
        "<memory>",
        (root_step, PathStep(PATTERN_NAME, 1), PathStep(clark(SCHEMATRON_NS, "rule"), 1)),
    )
    assertion = rule.children[0]
    assert assertion.element.name == ASSERT_NAME
    assert assertion.attribute("severity") == "warning"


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


@pytest.mark.parametrize("extra", ["xml_policy", "xml_limits"])
def test_resolver_rejects_parser_options_with_a_resource_policy(extra: str) -> None:
    option = XmlParserPolicy.default() if extra == "xml_policy" else XmlLimits(max_bytes=10)
    policy = RecordingPolicy(MINIMAL.encode("utf-8"))

    with pytest.raises(ValueError) as source_error:
        resolve_resources(
            load_schema_source(io.StringIO(MINIMAL)),
            resource_policy=policy,
            **{extra: option},
        )
    with pytest.raises(ValueError) as relaxng_error:
        RelaxNGSchema.compile("schema.sch", resource_policy=policy, **{extra: option})

    assert str(source_error.value) == str(relaxng_error.value)
    assert policy.reads == []


def test_resolver_applies_root_xml_limits_to_dependencies(tmp_path: Path) -> None:
    deep = _write_xml(
        tmp_path / "deep.sch",
        _pattern(
            "deep",
            '<s:rule context="a"><s:assert test="@a"><x xmlns="urn:x"><y/></x></s:assert></s:rule>',
        ),
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:include href="deep.sch"/>'))
    _write_xml(
        tmp_path / "shared.sch",
        f'<s:rule xmlns:s="{SCHEMATRON_NS}" id="shared">'
        '<s:assert test="@a"><s:emph><x xmlns="urn:x"><y/></x></s:emph></s:assert></s:rule>',
    )
    extends_path = _write_xml(
        tmp_path / "extends.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:extends href="shared.sch#shared"/>'
            "</s:rule></s:pattern>"
        ),
    )

    # Both dependencies nest five levels; each root is shallower, so a bound of
    # five admits the whole closure and one of four fails only the dependency.
    assert len(deep.read_bytes()) > len(root_path.read_bytes())
    assert resolve_resources(load_schema_source(root_path), xml_limits=XmlLimits(max_depth=5))
    assert resolve_resources(load_schema_source(root_path), xml_limits=XmlLimits(max_elements=5))
    assert resolve_resources(
        load_schema_source(root_path), xml_limits=XmlLimits(max_bytes=len(deep.read_bytes()))
    )
    assert resolve_resources(load_schema_source(extends_path), xml_limits=XmlLimits(max_depth=5))

    with pytest.raises(ResourcePolicyError, match="max_depth=4"):
        resolve_resources(load_schema_source(root_path), xml_limits=XmlLimits(max_depth=4))
    with pytest.raises(ResourcePolicyError, match="max_elements=4"):
        resolve_resources(load_schema_source(root_path), xml_limits=XmlLimits(max_elements=4))
    with pytest.raises(ResourcePolicyError, match="max_bytes"):
        resolve_resources(
            load_schema_source(root_path),
            xml_limits=XmlLimits(max_bytes=len(deep.read_bytes()) - 1),
        )
    with pytest.raises(ResourcePolicyError, match="max_depth=4"):
        resolve_resources(load_schema_source(extends_path), xml_limits=XmlLimits(max_depth=4))


def test_resolver_applies_root_parser_policy_to_dependencies(tmp_path: Path) -> None:
    _write_xml(
        tmp_path / "dtd.sch",
        '<!DOCTYPE pattern [<!ENTITY e "x">]>'
        f'<pattern xmlns="{SCHEMATRON_NS}" id="d">'
        '<rule context="a"><assert test="@a">&e;</assert></rule></pattern>',
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:include href="dtd.sch"/>'))

    assert resolve_resources(load_schema_source(root_path))
    with pytest.raises(ResourcePolicyError, match="DOCTYPE"):
        resolve_resources(load_schema_source(root_path), xml_policy=XmlParserPolicy.strict())


def test_resolver_leaves_dependency_parsing_to_the_resource_policy(tmp_path: Path) -> None:
    """A policy's parse is the only parser applied to the bytes it admitted."""
    root_path = tmp_path / "root.sch"
    nested_path = tmp_path / "nested.sch"
    policy = FileSetPolicy(
        {
            str(root_path): _schema('<s:include href="nested.sch"/>').encode(),
            str(nested_path): _pattern("nested", "").encode(),
        }
    )

    resolved = resolve_resources(
        load_schema_source(str(root_path), resource_policy=policy),
        resource_policy=policy,
    )

    assert _identifier(resolved.root.children[0]) == "nested"
    assert policy.reads == [
        (str(root_path.resolve()), None, "schema"),
        (str(nested_path.resolve()), str(root_path.resolve()), "schema"),
    ]
    assert policy.parsed == [str(root_path.resolve()), str(nested_path.resolve())]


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


# --- Include / external-extends resource closure ---------------------------


class FileSetPolicy:
    """A policy over named in-memory resources.

    The first ``deny_after`` reads succeed; later reads are refused without
    touching a filesystem, so a resolver that bypasses the policy is caught.
    """

    def __init__(
        self,
        files: dict[str, bytes],
        *,
        deny_after: int | None = None,
        source_ids: dict[str, str] | None = None,
    ) -> None:
        self.files = {
            name if classify_resource(name).kind != "local" else str(Path(name).resolve()): content
            for name, content in files.items()
        }
        self.source_ids = {
            name
            if classify_resource(name).kind != "local"
            else str(Path(name).resolve()): canonical
            for name, canonical in (source_ids or {}).items()
        }
        self.deny_after = deny_after
        self.reads: list[tuple[str, str | None, str]] = []
        self.parsed: list[str] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        reference = classify_resource(source)
        key = str(Path(source).resolve()) if reference.kind == "local" else source
        self.reads.append((key, base, purpose))
        if self.deny_after is not None and len(self.reads) > self.deny_after:
            raise ResourcePolicyError(f"the nested resource {key!r} is denied")
        try:
            content = self.files[key]
        except KeyError:
            raise ResourcePolicyError(f"no such resource {key!r}") from None
        return ResourceData(self.source_ids.get(key, key), content)

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        self.parsed.append(data.source_id)
        return parse_with_namespaces(io.BytesIO(data.content), context)


def _write_xml(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _schema(body: str, *, attrs: str = "") -> str:
    return f'<s:schema xmlns:s="{SCHEMATRON_NS}"{attrs}>{body}</s:schema>'


def _pattern(identifier: str, body: str, *, attrs: str = "") -> str:
    return f'<s:pattern xmlns:s="{SCHEMATRON_NS}" id="{identifier}"{attrs}>{body}</s:pattern>'


def _assert(test: str, text: str, *, attrs: str = "") -> str:
    return f'<s:assert xmlns:s="{SCHEMATRON_NS}" test="{test}"{attrs}>{text}</s:assert>'


def _local_names(wrappers: tuple[SourceElement, ...]) -> tuple[str, ...]:
    return tuple(wrapper.element.local_name for wrapper in wrappers)


def _identifier(wrapper: SourceElement) -> str | None:
    attribute = wrapper.element.attribute("id")
    return None if attribute is None else attribute.string_value


def test_resolve_without_references_preserves_the_source_schema() -> None:
    source = _schema(
        '<s:pattern id="p"><s:rule context="item"><s:assert test="@id">ok</s:assert></s:rule>'
        "</s:pattern>",
        attrs=' xml:lang="en"',
    )
    schema = load_schema_source(io.StringIO(source))

    resolved = resolve_resources(schema)

    assert resolved.root.element is schema.root.element
    assert resolved.root.base_uri == schema.root.base_uri
    assert resolved.root.language == "en"
    assert resolved.root.origin == schema.root.origin
    assert _local_names(resolved.root.children) == ("pattern",)
    assert _identifier(resolved.root.children[0]) == "p"
    assert resolved.resources == schema.resources


def test_include_splices_the_referenced_element_in_place(tmp_path: Path) -> None:
    included_path = _write_xml(
        tmp_path / "parts" / "included.sch",
        _pattern(
            "included",
            '<s:rule context="b"><s:assert test="@b">b</s:assert></s:rule>',
            attrs=' xml:base="nested/"',
        ),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="first"><s:rule context="a">'
            '<s:assert test="@a">a</s:assert></s:rule></s:pattern>'
            '<s:include href="parts/included.sch"/>'
            '<s:pattern id="last"><s:rule context="z">'
            '<s:assert test="@z">z</s:assert></s:rule></s:pattern>',
            attrs=' xml:lang="en"',
        ),
    )

    schema = load_schema_source(root_path)
    resolved = resolve_resources(schema)

    assert _local_names(resolved.root.children) == ("pattern", "pattern", "pattern")
    assert all(child.element.name != INCLUDE_NAME for child in resolved.root.children)
    assert tuple(_identifier(child) for child in resolved.root.children) == (
        "first",
        "included",
        "last",
    )
    included = resolved.root.children[1]
    assert included.origin is not None
    assert included.origin.source == str(included_path.resolve())
    assert included.base_uri == (included_path.parent / "nested").resolve().as_uri() + "/"
    assert included.language is None

    assert len(resolved.resources) == 2
    assert resolved.resources[0] is schema.resources[0]
    included_document = resolved.resources[1]
    assert included.element is included_document.root_element
    assert included_document.source_name == str(included_path.resolve())
    assert included_document.document_uri == included_path.resolve().as_uri()
    assert included_document.source_index.content == included_path.read_bytes()

    rule = included.children[0]
    assert rule.base_uri == included.base_uri
    assert rule.language is None

    # Resolution rebuilds wrappers only: the admitted XDM and source wrapper
    # still contain the original include element.
    assert any(child.element.name == INCLUDE_NAME for child in schema.root.children)


def test_nested_include_resolves_against_its_containing_resource_and_xml_base(
    tmp_path: Path,
) -> None:
    one_path = _write_xml(
        tmp_path / "base" / "parts" / "one.sch",
        _pattern(
            "one",
            '<s:rule context="x"><s:include href="two.sch"/></s:rule>',
            attrs=' xml:base="deep/"',
        ),
    )
    two_path = _write_xml(
        tmp_path / "base" / "parts" / "deep" / "two.sch",
        _assert("@ok", "nested"),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="parts/one.sch"/>', attrs=' xml:base="base/" xml:lang="en"'),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    pattern = resolved.root.children[0]
    assert _identifier(pattern) == "one"
    assert pattern.origin is not None and pattern.origin.source == str(one_path.resolve())
    assert pattern.base_uri == (one_path.parent / "deep").resolve().as_uri() + "/"
    # A fragment include keeps its own source language; the inclusion point's
    # xml:lang="en" does not apply.
    assert pattern.language is None

    rule = pattern.children[0]
    assert rule.base_uri == pattern.base_uri
    assert _local_names(rule.children) == ("assert",)
    nested = rule.children[0]
    assert nested.origin is not None and nested.origin.source == str(two_path.resolve())
    assert nested.origin.path == (PathStep(clark(SCHEMATRON_NS, "assert"), 1),)
    assert nested.element.attribute("test").string_value == "@ok"
    assert nested.language is None
    assert tuple(document.source_name for document in resolved.resources) == (
        str(root_path.resolve()),
        str(one_path.resolve()),
        str(two_path.resolve()),
    )


def test_fragment_include_language_comes_from_the_included_source(
    tmp_path: Path,
) -> None:
    _write_xml(
        tmp_path / "plain.sch",
        _pattern(
            "plain",
            '<s:rule context="a"><s:assert test="@a">a</s:assert></s:rule>',
        ),
    )
    _write_xml(
        tmp_path / "inherited.sch",
        _schema(
            '<s:pattern id="inherited"><s:rule context="a">'
            '<s:assert test="@a">a</s:assert></s:rule></s:pattern>',
            attrs=' xml:lang="fr"',
        ),
    )
    _write_xml(
        tmp_path / "explicit.sch",
        _pattern(
            "explicit",
            '<s:rule context="a"><s:assert test="@a">a</s:assert></s:rule>',
            attrs=' xml:lang="it"',
        ),
    )
    _write_xml(
        tmp_path / "empty.sch",
        _pattern(
            "empty",
            '<s:rule context="a"><s:assert test="@a">a</s:assert></s:rule>',
            attrs=' xml:lang=""',
        ),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:include href="plain.sch"/>'
            '<s:include href="inherited.sch#inherited"/>'
            '<s:include href="explicit.sch"/>'
            '<s:include href="empty.sch"/>',
            attrs=' xml:lang="en"',
        ),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    plain, inherited, explicit, empty = resolved.root.children
    # No language in the source: the inclusion point's xml:lang="en" is not
    # inherited (XInclude computes each included element's language from its
    # own source ancestors).
    assert plain.language is None
    assert plain.children[0].language is None
    assert plain.children[0].children[0].language is None
    # Inherited from the included element's source ancestor.
    assert inherited.language == "fr"
    assert inherited.children[0].language == "fr"
    # Its own declaration wins.
    assert explicit.language == "it"
    assert explicit.children[0].language == "it"
    # An explicit empty value is a reset, not a fallback.
    assert empty.language is None
    assert empty.children[0].language is None
    assert empty.children[0].children[0].language is None


def test_external_extends_splices_rule_contents_without_the_rule_wrapper(
    tmp_path: Path,
) -> None:
    shared_path = _write_xml(
        tmp_path / "shared.sch",
        f'<s:rule xmlns:s="{SCHEMATRON_NS}" id="shared" xml:lang="fr">'
        '<s:let name="v" value="\'x\'"/>'
        '<s:assert test="@shared">shared</s:assert>'
        '<s:assert test="@de" xml:lang="de">de</s:assert>'
        "</s:rule>",
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item" xml:lang="en">'
            '<s:extends href="shared.sch#shared"/>'
            '<s:assert test="@local">local</s:assert>'
            "</s:rule></s:pattern>",
        ),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    rule = resolved.root.children[0].children[0]
    assert _local_names(rule.children) == ("let", "assert", "assert", "assert")
    assert all(child.element.name != clark(SCHEMATRON_NS, "rule") for child in rule.children)

    imported_let, imported_assert, german_assert, local_assert = rule.children
    for imported in (imported_let, imported_assert, german_assert):
        assert imported.origin is not None
        assert imported.origin.source == str(shared_path.resolve())
    assert imported_let.language == "fr"
    assert imported_assert.language == "fr"
    assert german_assert.language == "de"
    assert local_assert.language == "en"
    assert local_assert.origin is not None
    assert local_assert.origin.source == str(root_path.resolve())

    assert len(resolved.resources) == 2
    assert resolved.resources[1].source_name == str(shared_path.resolve())
    assert resolved.resources[1].root_element.local_name == "rule"


def test_external_extends_contents_resolve_nested_includes(tmp_path: Path) -> None:
    extra_path = _write_xml(tmp_path / "extra.sch", _assert("@extra", "extra"))
    _write_xml(
        tmp_path / "shared.sch",
        f'<s:rule xmlns:s="{SCHEMATRON_NS}" id="shared">'
        '<s:include href="extra.sch"/>'
        '<s:assert test="@shared">shared</s:assert>'
        "</s:rule>",
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:extends href="shared.sch#shared"/>'
            "</s:rule></s:pattern>"
        ),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    rule = resolved.root.children[0].children[0]
    assert _local_names(rule.children) == ("assert", "assert")
    assert rule.children[0].origin is not None
    assert rule.children[0].origin.source == str(extra_path.resolve())
    assert rule.children[1].origin is not None
    assert rule.children[1].origin.source == str((tmp_path / "shared.sch").resolve())


def test_external_extends_without_fragment_uses_the_document_rule(tmp_path: Path) -> None:
    shared_path = _write_xml(
        tmp_path / "shared.sch",
        f'<s:rule xmlns:s="{SCHEMATRON_NS}" id="only">'
        '<s:assert test="@shared">shared</s:assert></s:rule>',
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:extends href="shared.sch"/>'
            "</s:rule></s:pattern>",
        ),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    rule = resolved.root.children[0].children[0]
    assert _local_names(rule.children) == ("assert",)
    assert rule.children[0].element.attribute("test").string_value == "@shared"
    assert rule.children[0].origin is not None
    assert rule.children[0].origin.source == str(shared_path.resolve())


def test_include_fragments_select_elements_in_the_same_and_another_document(
    tmp_path: Path,
) -> None:
    other_path = _write_xml(
        tmp_path / "other.sch",
        _schema(
            '<other xmlns="urn:other" id="two"/>'
            '<s:pattern id="one"><s:rule context="a">'
            '<s:assert test="@a">a</s:assert></s:rule></s:pattern>'
            '<s:pattern id="two"><s:rule context="b">'
            '<s:assert test="@b">b</s:assert></s:rule></s:pattern>'
        ),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="orig"><s:rule context="o">'
            '<s:assert test="@o">o</s:assert></s:rule></s:pattern>'
            '<s:include href="#orig"/>'
            f'<s:include href="{other_path.name}#two"/>'
        ),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    assert tuple(_identifier(child) for child in resolved.root.children) == ("orig", "orig", "two")
    first, second, external = resolved.root.children
    assert second.element is first.element
    assert second.origin == first.origin
    assert first.children[0].element is second.children[0].element
    assert external.origin is not None and external.origin.source == str(other_path.resolve())
    assert len(resolved.resources) == 2


def test_include_of_a_whole_schema_at_schema_position_is_a_compile_error(
    tmp_path: Path,
) -> None:
    _write_xml(
        tmp_path / "whole.sch",
        _schema('<s:pattern id="inside"><s:rule context="a"/></s:pattern>'),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="whole.sch"/>'),
    )

    with pytest.raises(SchematronCompileError, match="whole schema") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())
    assert info.value.location.path == (
        PathStep(ROOT_NAME, 1),
        PathStep(INCLUDE_NAME, 1),
    )


def test_include_of_a_whole_schema_outside_schema_position_is_a_compile_error(
    tmp_path: Path,
) -> None:
    _write_xml(
        tmp_path / "whole.sch",
        _schema('<s:pattern id="inside"><s:rule context="a"/></s:pattern>'),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:include href="whole.sch"/>'
            "</s:rule></s:pattern>"
        ),
    )

    with pytest.raises(SchematronCompileError, match="whole schema"):
        resolve_resources(load_schema_source(root_path))


def test_include_target_must_be_a_schematron_element(tmp_path: Path) -> None:
    _write_xml(tmp_path / "foreign.sch", '<other xmlns="urn:other"/>')
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="foreign.sch"/>'),
    )

    with pytest.raises(SchematronCompileError, match="Schematron element"):
        resolve_resources(load_schema_source(root_path))


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ("<s:include/>", "href"),
        ("<s:include href=''/>", "href"),
        ("<s:include href='#'/>", "href"),
        ("<s:extends href='#'/>", "resource"),
    ],
)
def test_unusable_include_or_extends_is_a_compile_error(
    tmp_path: Path, body: str, fragment: str
) -> None:
    root_path = _write_xml(tmp_path / f"{fragment}.sch", _schema(body))

    with pytest.raises(SchematronCompileError, match=fragment):
        resolve_resources(load_schema_source(root_path))


def test_extends_with_both_rule_and_href_is_a_compile_error(tmp_path: Path) -> None:
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:extends rule="base" href="shared.sch"/>'
            "</s:rule></s:pattern>"
        ),
    )

    with pytest.raises(SchematronCompileError, match="both"):
        resolve_resources(load_schema_source(root_path))


def test_a_top_level_extends_with_both_rule_and_href_is_a_compile_error(
    tmp_path: Path,
) -> None:
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:extends rule="base" href="library.sch"/>'),
    )

    with pytest.raises(SchematronCompileError, match="both") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())


def test_a_rule_level_extends_requires_a_resource(tmp_path: Path) -> None:
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item"><s:extends href="#"/></s:rule></s:pattern>'
        ),
    )

    with pytest.raises(SchematronCompileError, match="resource") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())


def test_internal_extends_is_left_for_abstract_expansion() -> None:
    source = _schema(
        '<s:pattern id="p"><s:rule context="item"><s:extends rule="base"/></s:rule></s:pattern>'
    )

    resolved = resolve_resources(load_schema_source(io.StringIO(source)))

    rule = resolved.root.children[0].children[0]
    assert _local_names(rule.children) == ("extends",)
    assert rule.children[0].element.name == EXTENDS_NAME


def test_external_extends_target_must_be_a_rule(tmp_path: Path) -> None:
    _write_xml(tmp_path / "shared.sch", _assert("@shared", "shared"))
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:extends href="shared.sch"/>'
            "</s:rule></s:pattern>"
        ),
    )

    with pytest.raises(SchematronCompileError, match="rule"):
        resolve_resources(load_schema_source(root_path))


# --- Whole-library inclusion and top-level extension -----------------------


def test_include_of_a_whole_library_splices_its_definitions(tmp_path: Path) -> None:
    library_path = _write_xml(
        tmp_path / "lib" / "shared.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">'
        "<s:title>Shared</s:title>"
        '<s:rules id="defs"><s:rule abstract="true" id="base">'
        '<s:assert test="@id">ok</s:assert></s:rule></s:rules>'
        '<s:pattern id="shared"><s:rule context="e:item">'
        '<s:assert test="@id">ok</s:assert></s:rule></s:pattern>'
        "</s:library>",
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:include href="lib/shared.sch"/>',
            attrs=' xml:lang="en" xmlns:e="urn:example"',
        ),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    assert _local_names(resolved.root.children) == ("rules", "pattern")
    for child in resolved.root.children:
        assert child.origin is not None
        assert child.origin.source == str(library_path.resolve())
        assert child.language is None
        assert all(grandchild.language is None for grandchild in child.children)
    assert resolved.root.children[0].children[0].attribute("abstract") == "true"
    assert len(resolved.resources) == 2


def test_whole_library_language_comes_from_the_library_and_keeps_resets(
    tmp_path: Path,
) -> None:
    library_path = _write_xml(
        tmp_path / "shared.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}" xml:lang="fr">'
        "<s:title>Shared</s:title>"
        '<s:pattern id="inherited"><s:rule context="item">'
        '<s:assert test="@id">ok</s:assert></s:rule></s:pattern>'
        '<s:pattern id="reset" xml:lang=""><s:rule context="item">'
        '<s:assert test="@id">ok</s:assert></s:rule></s:pattern>'
        "</s:library>",
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="shared.sch"/>', attrs=' xml:lang="en"'),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    inherited, reset = resolved.root.children
    assert inherited.origin is not None
    assert inherited.origin.source == str(library_path.resolve())
    assert inherited.language == "fr"
    assert inherited.children[0].language == "fr"
    assert inherited.children[0].children[0].language == "fr"
    assert reset.language is None
    assert reset.children[0].language is None
    assert reset.children[0].children[0].language is None


def test_a_rule_level_extends_uses_the_target_rule_language(tmp_path: Path) -> None:
    _write_xml(
        tmp_path / "plain.sch",
        f'<s:rule xmlns:s="{SCHEMATRON_NS}" id="plain">'
        '<s:assert test="@plain">plain</s:assert></s:rule>',
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item" xml:lang="en">'
            '<s:extends href="plain.sch#plain"/>'
            "</s:rule></s:pattern>"
        ),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    imported = resolved.root.children[0].children[0].children[0]
    assert imported.language is None


def test_nested_library_includes_and_extends_expand_recursively(tmp_path: Path) -> None:
    base_path = _write_xml(
        tmp_path / "base.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">'
        + _pattern("base", '<s:rule context="b"><s:assert test="@b">b</s:assert></s:rule>')
        + "</s:library>",
    )
    inner_path = _write_xml(
        tmp_path / "inner.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">'
        + _pattern("inner", '<s:rule context="i"><s:assert test="@i">i</s:assert></s:rule>')
        + "</s:library>",
    )
    outer_path = _write_xml(
        tmp_path / "outer.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">'
        '<s:include href="inner.sch"/>'
        '<s:extends href="base.sch"/>'
        "</s:library>",
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:extends href="outer.sch"/>'))

    resolved = resolve_resources(load_schema_source(root_path))

    assert tuple(_identifier(child) for child in resolved.root.children) == ("inner", "base")
    inner, base = resolved.root.children
    assert inner.origin is not None and inner.origin.source == str(inner_path.resolve())
    assert base.origin is not None and base.origin.source == str(base_path.resolve())
    assert [document.source_name for document in resolved.resources] == [
        str(root_path.resolve()),
        str(outer_path.resolve()),
        str(inner_path.resolve()),
        str(base_path.resolve()),
    ]


def test_library_diamond_reads_one_canonical_resource(tmp_path: Path) -> None:
    library_path = tmp_path / "lib.sch"
    root_path = tmp_path / "root.sch"
    policy = FileSetPolicy(
        {
            str(root_path): _schema(
                '<s:include href="lib.sch"/><s:include href="lib.sch"/>'
            ).encode(),
            str(library_path): (
                f'<s:library xmlns:s="{SCHEMATRON_NS}">' + _pattern("shared", "") + "</s:library>"
            ).encode(),
        }
    )

    schema = load_schema_source(str(root_path), resource_policy=policy)
    resolved = resolve_resources(
        schema,
        resource_policy=policy,
        limits=SchematronCompileLimits(max_resources=2),
    )

    assert [read[0] for read in policy.reads] == [
        str(root_path.resolve()),
        str(library_path.resolve()),
    ]
    left, right = resolved.root.children
    assert left.element is right.element
    assert left.origin == right.origin
    assert len(resolved.resources) == 2


def test_nested_library_include_cycle_is_a_compile_error(tmp_path: Path) -> None:
    _write_xml(
        tmp_path / "a.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}"><s:include href="b.sch"/></s:library>',
    )
    b_path = _write_xml(
        tmp_path / "b.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}"><s:include href="a.sch"/></s:library>',
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:extends href="a.sch"/>'))

    with pytest.raises(SchematronCompileError, match="cycle") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(b_path.resolve())


def test_top_level_extends_imports_schema_definitions_with_fixup(tmp_path: Path) -> None:
    part_path = _write_xml(tmp_path / "lib" / "parts" / "assert.sch", _assert("@part", "part"))
    base_path = _write_xml(
        tmp_path / "lib" / "base.sch",
        _schema(
            '<s:pattern id="base"><s:rule context="item">'
            '<s:include href="parts/assert.sch"/>'
            "</s:rule></s:pattern>"
        ),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:extends href="lib/base.sch"/>', attrs=' xml:lang="en"'),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    pattern = resolved.root.children[0]
    assert _identifier(pattern) == "base"
    assert pattern.origin is not None and pattern.origin.source == str(base_path.resolve())
    assert pattern.language is None
    rule = pattern.children[0]
    assert rule.language is None
    imported = rule.children[0]
    assert imported.origin is not None and imported.origin.source == str(part_path.resolve())
    assert imported.language is None
    assert tuple(document.source_name for document in resolved.resources) == (
        str(root_path.resolve()),
        str(base_path.resolve()),
        str(part_path.resolve()),
    )


def test_top_level_extends_preserves_the_referenced_schema_language(tmp_path: Path) -> None:
    base_path = _write_xml(
        tmp_path / "base.sch",
        _schema(
            '<s:pattern id="base"><s:rule context="item">'
            '<s:assert test="@id">ok</s:assert></s:rule></s:pattern>',
            attrs=' xml:lang="fr"',
        ),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:extends href="base.sch"/>', attrs=' xml:lang="en"'),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    pattern = resolved.root.children[0]
    assert pattern.origin is not None and pattern.origin.source == str(base_path.resolve())
    assert pattern.language == "fr"
    assert pattern.children[0].language == "fr"
    assert pattern.children[0].children[0].language == "fr"


def test_top_level_extends_accepts_a_schema_or_library_fragment(tmp_path: Path) -> None:
    library_path = _write_xml(
        tmp_path / "library.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}" id="lib">'
        '<s:pattern id="shared"><s:rule context="item">'
        '<s:assert test="@id">ok</s:assert></s:rule></s:pattern>'
        "</s:library>",
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:extends href="library.sch#lib"/>'),
    )

    resolved = resolve_resources(load_schema_source(root_path))

    assert tuple(_identifier(child) for child in resolved.root.children) == ("shared",)
    pattern = resolved.root.children[0]
    assert pattern.origin is not None and pattern.origin.source == str(library_path.resolve())


def test_a_library_may_extend_another_library(tmp_path: Path) -> None:
    inner_path = _write_xml(
        tmp_path / "inner.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">' + _pattern("inner", "") + "</s:library>",
    )
    outer_path = _write_xml(
        tmp_path / "outer.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}"><s:extends href="inner.sch"/></s:library>',
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:extends href="outer.sch"/>'))

    resolved = resolve_resources(load_schema_source(root_path))

    assert tuple(_identifier(child) for child in resolved.root.children) == ("inner",)
    pattern = resolved.root.children[0]
    assert pattern.origin is not None and pattern.origin.source == str(inner_path.resolve())
    assert str(outer_path.resolve()) in [document.source_name for document in resolved.resources]


def test_a_library_cannot_extend_a_schema(tmp_path: Path) -> None:
    _write_xml(
        tmp_path / "schema.sch",
        _schema(_pattern("schema-only", "")),
    )
    outer_path = _write_xml(
        tmp_path / "outer.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}"><s:extends href="schema.sch"/></s:library>',
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:extends href="outer.sch"/>'))

    with pytest.raises(SchematronCompileError, match="library extends") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(outer_path.resolve())


@pytest.mark.parametrize(
    "body",
    [
        _pattern("only", ""),
        _assert("@only", "only"),
    ],
)
def test_top_level_extends_requires_a_schema_or_library_declaration(
    tmp_path: Path, body: str
) -> None:
    _write_xml(tmp_path / "target.sch", body)
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:extends href="target.sch"/>'))

    with pytest.raises(SchematronCompileError, match="schema or library") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())


def test_whole_library_include_outside_definition_position_is_a_compile_error(
    tmp_path: Path,
) -> None:
    _write_xml(
        tmp_path / "lib.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">' + _pattern("shared", "") + "</s:library>",
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:include href="lib.sch"/>'
            "</s:rule></s:pattern>"
        ),
    )

    with pytest.raises(SchematronCompileError, match="library") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())


def test_library_extends_uses_the_policy_and_denial_is_a_resource_error(
    tmp_path: Path,
) -> None:
    library_path = tmp_path / "lib.sch"
    root_path = tmp_path / "root.sch"
    policy = FileSetPolicy(
        {
            str(root_path): _schema('<s:extends href="lib.sch"/>').encode(),
            str(library_path): (
                f'<s:library xmlns:s="{SCHEMATRON_NS}">' + _pattern("shared", "") + "</s:library>"
            ).encode(),
        },
        deny_after=1,
    )

    schema = load_schema_source(str(root_path), resource_policy=policy)

    with pytest.raises(ResourcePolicyError, match="denied"):
        resolve_resources(schema, resource_policy=policy)
    assert policy.reads == [
        (str(root_path.resolve()), None, "schema"),
        (str(library_path.resolve()), str(root_path.resolve()), "schema"),
    ]


def test_library_aliases_share_one_canonical_resource(tmp_path: Path) -> None:
    root_path = tmp_path / "root.sch"
    left_path = tmp_path / "left.sch"
    right_path = tmp_path / "right.sch"
    canonical = "/virtual/library.sch"
    policy = FileSetPolicy(
        {
            str(root_path): _schema(
                '<s:extends href="left.sch"/><s:extends href="right.sch"/>'
            ).encode(),
            str(left_path): (
                f'<s:library xmlns:s="{SCHEMATRON_NS}">' + _pattern("shared", "") + "</s:library>"
            ).encode(),
            str(right_path): (
                f'<s:library xmlns:s="{SCHEMATRON_NS}">' + _pattern("shared", "") + "</s:library>"
            ).encode(),
        },
        source_ids={str(left_path): canonical, str(right_path): canonical},
    )

    schema = load_schema_source(str(root_path), resource_policy=policy)
    resolved = resolve_resources(
        schema,
        resource_policy=policy,
        limits=SchematronCompileLimits(max_resources=2),
    )

    assert [read[0] for read in policy.reads] == [
        str(root_path.resolve()),
        str(left_path.resolve()),
        str(right_path.resolve()),
    ]
    left, right = resolved.root.children
    assert left.element is right.element
    assert len(resolved.resources) == 2
    assert resolved.resources[1].source_name == canonical


@pytest.mark.parametrize(
    ("limit", "observed"),
    [(2, None), (1, 2), (0, 1)],
)
def test_the_resource_budget_counts_the_root_and_a_library(
    tmp_path: Path, limit: int, observed: int | None
) -> None:
    _write_xml(
        tmp_path / "lib.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">' + _pattern("shared", "") + "</s:library>",
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:extends href="lib.sch"/>'))
    limits = SchematronCompileLimits(max_resources=limit)

    if observed is None:
        resolve_resources(load_schema_source(root_path), limits=limits)
        return
    with pytest.raises(SchematronLimitError) as info:
        resolve_resources(load_schema_source(root_path), limits=limits)
    assert (info.value.budget, info.value.configured, info.value.observed) == (
        "max_resources",
        limit,
        observed,
    )


@pytest.mark.parametrize(
    ("limit", "observed"),
    [(1, None), (0, 1)],
)
def test_a_one_element_library_graph_fits_or_exhausts_the_element_budget(
    tmp_path: Path, limit: int, observed: int | None
) -> None:
    _write_xml(
        tmp_path / "lib.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}"><s:pattern/></s:library>',
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:extends href="lib.sch"/>'))
    limits = SchematronCompileLimits(max_expanded_elements=limit)

    if observed is None:
        resolved = resolve_resources(load_schema_source(root_path), limits=limits)
        assert _local_names(resolved.root.children) == ("pattern",)
        return
    with pytest.raises(SchematronLimitError) as info:
        resolve_resources(load_schema_source(root_path), limits=limits)
    assert (info.value.budget, info.value.configured, info.value.observed) == (
        "max_expanded_elements",
        limit,
        observed,
    )


def test_library_closure_and_expansion_share_one_element_budget(tmp_path: Path) -> None:
    _write_xml(
        tmp_path / "lib.sch",
        f'<s:library xmlns:s="{SCHEMATRON_NS}">'
        + _pattern("included", '<s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>')
        + "</s:library>",
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema(
            '<s:extends href="lib.sch"/>'
            '<s:pattern abstract="true" id="abs">'
            '<s:rule context="$ctx"><s:assert test="true()">ok</s:assert></s:rule>'
            "</s:pattern>"
            '<s:pattern is-a="abs"><s:param name="ctx" value="/"/></s:pattern>'
        ),
    )
    limits = SchematronCompileLimits(max_expanded_elements=6)

    resolved = resolve_resources(load_schema_source(root_path), limits=limits)
    expanded = expand_abstract(resolved, limits=limits)
    assert len(expanded.root.children) == 2

    shared = SchematronBudgetCounter("compile", SchematronCompileLimits(max_expanded_elements=5))
    resolved = resolve_resources(load_schema_source(root_path), counter=shared)
    with pytest.raises(SchematronLimitError) as info:
        expand_abstract(resolved, counter=shared)
    assert (info.value.budget, info.value.configured, info.value.observed) == (
        "max_expanded_elements",
        5,
        6,
    )


def test_missing_include_fragment_is_a_compile_error(tmp_path: Path) -> None:
    _write_xml(
        tmp_path / "other.sch",
        _schema('<s:pattern id="one"><s:rule context="a"/></s:pattern>'),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="other.sch#missing"/>'),
    )

    with pytest.raises(SchematronCompileError, match="missing"):
        resolve_resources(load_schema_source(root_path))


def test_missing_included_file_is_a_compile_error_with_include_location(
    tmp_path: Path,
) -> None:
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="absent.sch"/>'),
    )

    with pytest.raises(SchematronCompileError, match="could not be opened") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())


def test_malformed_included_resource_is_a_compile_error(tmp_path: Path) -> None:
    _write_xml(tmp_path / "broken.sch", _schema("<s:pattern>"))
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="broken.sch"/>'),
    )

    with pytest.raises(SchematronCompileError, match="well-formed") as info:
        resolve_resources(load_schema_source(root_path))

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())


def test_remote_include_without_a_policy_is_a_resource_denial() -> None:
    source = _schema('<s:include href="https://example.test/rules.sch"/>')

    with pytest.raises(ResourcePolicyError, match="remote"):
        resolve_resources(load_schema_source(io.StringIO(source)))


def test_remote_include_from_a_local_schema_is_a_resource_denial(tmp_path: Path) -> None:
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="https://example.test/rules.sch"/>'),
    )

    with pytest.raises(ResourcePolicyError, match="remote"):
        resolve_resources(load_schema_source(root_path))


def test_local_schema_can_authorize_a_remote_dependency_through_a_policy(
    tmp_path: Path,
) -> None:
    root_path = tmp_path / "root.sch"
    remote = "https://example.test/rules/child.sch"
    policy = FileSetPolicy(
        {
            str(root_path): _schema(f'<s:include href="{remote}"/>').encode(),
            remote: _pattern("remote", "").encode(),
        }
    )

    schema = load_schema_source(str(root_path), resource_policy=policy)
    resolved = resolve_resources(schema, resource_policy=policy)

    assert tuple(_identifier(child) for child in resolved.root.children) == ("remote",)
    assert [read[0] for read in policy.reads] == [str(root_path.resolve()), remote]
    assert resolved.resources[1].source_name == remote
    assert resolved.resources[1].document_uri == remote


def test_remote_relative_include_uses_uri_semantics_through_the_policy() -> None:
    root_url = "https://example.test/schemas/root.sch"
    child_url = "https://example.test/schemas/child.sch"
    policy = FileSetPolicy(
        {
            root_url: _schema('<s:include href="child.sch"/>').encode(),
            child_url: _pattern("child", "").encode(),
        }
    )

    schema = load_schema_source(root_url, resource_policy=policy)
    resolved = resolve_resources(schema, resource_policy=policy)

    assert tuple(_identifier(child) for child in resolved.root.children) == ("child",)
    assert [read[0] for read in policy.reads] == [root_url, child_url]
    assert resolved.resources[1].source_name == child_url
    assert resolved.resources[1].document_uri == child_url


def test_direct_and_mutual_include_cycles_are_compile_errors(tmp_path: Path) -> None:
    self_path = _write_xml(
        tmp_path / "self.sch",
        _pattern("p", '<s:include href="self.sch"/>'),
    )
    root_path = _write_xml(tmp_path / "root.sch", _schema('<s:include href="self.sch"/>'))

    with pytest.raises(SchematronCompileError, match="cycle") as self_info:
        resolve_resources(load_schema_source(root_path))
    assert self_info.value.location is not None
    assert self_info.value.location.source == str(self_path.resolve())

    a_path = _write_xml(
        tmp_path / "a.sch",
        _schema('<s:pattern id="a"><s:include href="b.sch"/></s:pattern>'),
    )
    _write_xml(
        tmp_path / "b.sch",
        _pattern("b", '<s:include href="a.sch#a"/>'),
    )

    with pytest.raises(SchematronCompileError, match="cycle") as mutual_info:
        resolve_resources(load_schema_source(a_path))
    assert mutual_info.value.location is not None
    assert mutual_info.value.location.source == str(a_path.resolve())


def test_same_document_fragment_cycle_is_detected_at_the_element(tmp_path: Path) -> None:
    path = _write_xml(
        tmp_path / "fragment.sch",
        _schema('<s:pattern id="p"><s:include href="#p"/></s:pattern>'),
    )

    with pytest.raises(SchematronCompileError, match="cycle"):
        resolve_resources(load_schema_source(path))


def test_nested_reads_pass_through_the_policy_and_are_cached_by_identity(
    tmp_path: Path,
) -> None:
    root_path = tmp_path / "root.sch"
    left_path = tmp_path / "left.sch"
    right_path = tmp_path / "right.sch"
    common_path = tmp_path / "common.sch"
    files = {
        str(root_path): _schema(
            '<s:include href="left.sch"/><s:include href="right.sch"/>'
        ).encode(),
        str(left_path): _pattern(
            "left", '<s:rule context="l"><s:include href="common.sch"/></s:rule>'
        ).encode(),
        str(right_path): _pattern(
            "right", '<s:rule context="r"><s:include href="common.sch"/></s:rule>'
        ).encode(),
        str(common_path): _assert("@c", "c").encode(),
    }
    policy = FileSetPolicy(files)

    schema = load_schema_source(str(root_path), resource_policy=policy)
    resolved = resolve_resources(schema, resource_policy=policy)

    assert tuple(_identifier(child) for child in resolved.root.children) == ("left", "right")
    left_assert = resolved.root.children[0].children[0].children[0]
    right_assert = resolved.root.children[1].children[0].children[0]
    assert left_assert.element is right_assert.element
    assert left_assert.origin == right_assert.origin

    canonical = [str(path.resolve()) for path in (root_path, left_path, common_path, right_path)]
    assert [read[0] for read in policy.reads] == canonical
    assert [read[2] for read in policy.reads] == ["schema"] * 4
    # Only the root is read without a base. Every dependency names the
    # canonical identity of the document that referenced it, so a policy sees
    # it as a dependency of that resource rather than as a fresh root.
    root_identity = str(root_path.resolve())
    assert [read[1] for read in policy.reads] == [
        None,
        root_identity,
        str(left_path.resolve()),
        root_identity,
    ]
    assert tuple(document.source_name for document in resolved.resources) == tuple(canonical)


def test_policy_aliases_share_one_canonical_resource_and_charge_once(
    tmp_path: Path,
) -> None:
    root_path = tmp_path / "root.sch"
    left_path = tmp_path / "left.sch"
    right_path = tmp_path / "right.sch"
    canonical = "/virtual/common.sch"
    files = {
        str(root_path): _schema(
            '<s:include href="left.sch"/><s:include href="right.sch"/>'
        ).encode(),
        str(left_path): _pattern("common", "").encode(),
        str(right_path): _pattern("common", "").encode(),
    }
    source_ids = {
        str(left_path): canonical,
        str(right_path): canonical,
    }

    policy = FileSetPolicy(files, source_ids=source_ids)
    schema = load_schema_source(str(root_path), resource_policy=policy)
    resolved = resolve_resources(
        schema,
        resource_policy=policy,
        limits=SchematronCompileLimits(max_resources=2),
    )

    assert [read[0] for read in policy.reads] == [
        str(root_path.resolve()),
        str(left_path.resolve()),
        str(right_path.resolve()),
    ]
    assert len(resolved.resources) == 2
    assert resolved.resources[1].source_name == canonical
    left, right = resolved.root.children
    assert left.element is right.element
    assert left.origin == right.origin

    tight_policy = FileSetPolicy(files, source_ids=source_ids)
    tight_schema = load_schema_source(str(root_path), resource_policy=tight_policy)
    with pytest.raises(SchematronLimitError) as over:
        resolve_resources(
            tight_schema,
            resource_policy=tight_policy,
            limits=SchematronCompileLimits(max_resources=1),
        )
    assert (over.value.budget, over.value.configured, over.value.observed) == (
        "max_resources",
        1,
        2,
    )


def test_a_denying_policy_blocks_nested_reads_after_root_admission(tmp_path: Path) -> None:
    root_path = tmp_path / "root.sch"
    nested_path = tmp_path / "nested.sch"
    policy = FileSetPolicy(
        {
            str(root_path): _schema('<s:include href="nested.sch"/>').encode(),
            str(nested_path): _pattern("nested", "").encode(),
        },
        deny_after=1,
    )

    schema = load_schema_source(str(root_path), resource_policy=policy)
    assert len(policy.reads) == 1

    with pytest.raises(ResourcePolicyError, match="denied"):
        resolve_resources(schema, resource_policy=policy)
    assert [read[0] for read in policy.reads] == [
        str(root_path.resolve()),
        str(nested_path.resolve()),
    ]


def test_policy_parse_failure_for_an_included_resource_is_a_compile_error(
    tmp_path: Path,
) -> None:
    root_path = tmp_path / "root.sch"
    nested_path = tmp_path / "nested.sch"
    policy = FileSetPolicy(
        {
            str(root_path): _schema('<s:include href="nested.sch"/>').encode(),
            str(nested_path): b"<s:schema",
        }
    )

    schema = load_schema_source(str(root_path), resource_policy=policy)
    with pytest.raises(SchematronCompileError, match="well-formed") as info:
        resolve_resources(schema, resource_policy=policy)

    assert info.value.location is not None
    assert info.value.location.source == str(root_path.resolve())


def test_resource_budget_counts_the_root_and_each_included_resource(tmp_path: Path) -> None:
    plain_path = _write_xml(
        tmp_path / "plain.sch",
        _schema('<s:pattern id="p"><s:rule context="item"/></s:pattern>'),
    )
    _write_xml(tmp_path / "included.sch", _pattern("included", ""))
    include_path = _write_xml(
        tmp_path / "include.sch",
        _schema('<s:include href="included.sch"/>'),
    )

    with pytest.raises(SchematronLimitError) as zero:
        resolve_resources(
            load_schema_source(plain_path),
            limits=SchematronCompileLimits(max_resources=0),
        )
    assert (zero.value.budget, zero.value.configured, zero.value.observed) == (
        "max_resources",
        0,
        1,
    )

    assert resolve_resources(
        load_schema_source(plain_path),
        limits=SchematronCompileLimits(max_resources=1),
    )

    with pytest.raises(SchematronLimitError) as over:
        resolve_resources(
            load_schema_source(include_path),
            limits=SchematronCompileLimits(max_resources=1),
        )
    assert (over.value.budget, over.value.configured, over.value.observed) == (
        "max_resources",
        1,
        2,
    )
    assert not isinstance(over.value, SchematronCompileError)

    assert resolve_resources(
        load_schema_source(include_path),
        limits=SchematronCompileLimits(max_resources=2),
    )


def test_expanded_element_budget_counts_only_spliced_elements(tmp_path: Path) -> None:
    plain_path = _write_xml(
        tmp_path / "plain.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:assert test="@id">ok</s:assert></s:rule></s:pattern>'
        ),
    )
    assert resolve_resources(
        load_schema_source(plain_path),
        limits=SchematronCompileLimits(max_expanded_elements=0),
    )

    _write_xml(
        tmp_path / "included.sch",
        _pattern(
            "included",
            '<s:rule context="b"><s:assert test="@b">b</s:assert></s:rule>',
        ),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="included.sch"/>'),
    )

    with pytest.raises(SchematronLimitError) as over:
        resolve_resources(
            load_schema_source(root_path),
            limits=SchematronCompileLimits(max_expanded_elements=2),
        )
    assert (over.value.budget, over.value.configured, over.value.observed) == (
        "max_expanded_elements",
        2,
        3,
    )
    assert not isinstance(over.value, SchematronCompileError)

    assert resolve_resources(
        load_schema_source(root_path),
        limits=SchematronCompileLimits(max_expanded_elements=3),
    )

    _write_xml(
        tmp_path / "shared.sch",
        f'<s:rule xmlns:s="{SCHEMATRON_NS}" id="shared">'
        '<s:let name="v" value="\'x\'"/>'
        '<s:assert test="@shared">shared</s:assert>'
        "</s:rule>",
    )
    extends_path = _write_xml(
        tmp_path / "extends.sch",
        _schema(
            '<s:pattern id="p"><s:rule context="item">'
            '<s:extends href="shared.sch#shared"/>'
            "</s:rule></s:pattern>"
        ),
    )

    with pytest.raises(SchematronLimitError) as extends_over:
        resolve_resources(
            load_schema_source(extends_path),
            limits=SchematronCompileLimits(max_expanded_elements=1),
        )
    assert extends_over.value.observed == 2


def test_resolving_an_already_resolved_schema_is_stable(tmp_path: Path) -> None:
    included_path = _write_xml(
        tmp_path / "included.sch",
        _pattern(
            "included",
            '<s:rule context="b"><s:assert test="@b">b</s:assert></s:rule>',
            attrs=' xml:lang="fr"',
        ),
    )
    root_path = _write_xml(
        tmp_path / "root.sch",
        _schema('<s:include href="included.sch"/>'),
    )

    once = resolve_resources(load_schema_source(root_path))
    twice = resolve_resources(once)

    assert _local_names(once.root.children) == _local_names(twice.root.children)
    assert tuple(_identifier(child) for child in once.root.children) == tuple(
        _identifier(child) for child in twice.root.children
    )
    assert once.root.children[0].origin == twice.root.children[0].origin
    assert once.root.children[0].language == twice.root.children[0].language == "fr"
    assert once.root.children[0].base_uri == twice.root.children[0].base_uri
    assert tuple(document.source_name for document in once.resources) == tuple(
        document.source_name for document in twice.resources
    )
    assert len(once.resources) == 2
    assert _identifier(once.root.children[0]) == "included"
    assert twice.resources[1].source_name == str(included_path.resolve())
