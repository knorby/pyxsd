"""Authoritative-profile precedence, action-ID collisions, and non-execution."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO

import pytest

from pyxsd.associations.compiler import AssociationCompiler
from pyxsd.associations.errors import AssociationError
from pyxsd.associations.model import (
    AssociationSettings,
    HintMode,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.catalog.overlays import ProfileOverlay
from pyxsd.catalog.records import ActionSpec, ProfileRecord
from pyxsd.namespaces import parse_with_namespaces
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlParserPolicy

XSD_NS = "http://www.w3.org/2001/XMLSchema"
MAIN = "https://example.test/docs/main.xsd"
XSLT_URL = "https://example.test/docs/styles/main.xsl"
XSD_DOC = (
    f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:example">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
).encode()
XSLT_DOC = b'<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"/>'

SCHEMA_XML = (
    f'<?xml-model href="{MAIN}" schematypens="{XSD_NS}"?>'
    f'<?xml-stylesheet href="{XSLT_URL}" type="text/xsl"?>'
    "<root/>"
)
DUPLICATE_XML = (
    f'<?xml-model href="{MAIN}" schematypens="{XSD_NS}"?>'
    f'<root xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    f'xsi:schemaLocation="urn:example {MAIN}"/>'
)


class CountingPolicy:
    """A fake resource policy recording every read."""

    def __init__(self, resources=None):
        self.resources = dict(resources or {})
        self.reads = []
        self.scopes = []

    def authorize(self, source, *, base, purpose):
        return source

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        try:
            content = self.resources[source]
        except KeyError:
            raise ResourcePolicyError(f"fake policy has no resource {source}") from None
        return ResourceData(source, content)

    def parse(self, data, context):
        return parse_with_namespaces(
            BytesIO(data.content), context, policy=XmlParserPolicy.strict()
        )

    @contextmanager
    def _pyxsd_compilation_scope(self, *, root_read):
        self.scopes.append(root_read)
        yield


class FakeXsltCompiler:
    """Records any invocation; association compilation must never call it."""

    def __init__(self):
        self.calls = []

    def compile(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("association compilation must not compile XSLT")


@pytest.fixture
def xslt_compiler():
    return FakeXsltCompiler()


def make_profile(*actions):
    record = ProfileRecord(
        "demo", "invoice", "1", source_format="format/doc", actions=list(actions)
    )
    return ProfileOverlay(str(record.id), (), overlay_id="test-overlay").apply(record)


def validate_action(action_id, schema="schema/invoice@1"):
    return ActionSpec(action_id, "validate", {"schema": schema})


def profile_with_id(action_id):
    return make_profile(validate_action(action_id))


def counting_compiler():
    policy = CountingPolicy({MAIN: XSD_DOC, XSLT_URL: XSLT_DOC})
    return AssociationCompiler(resource_policy=policy), policy  # type: ignore[arg-type]


ADDITIVE = AssociationSettings(hints=HintMode.ADDITIVE)


def test_profile_is_unchanged_and_stylesheet_is_only_a_candidate(xml_document, xslt_compiler):
    compiler, _ = counting_compiler()
    profile = make_profile(validate_action("profile-validate"))
    before = profile.actions
    program = compiler.compile(xml_document(SCHEMA_XML), profile=profile, settings=ADDITIVE)
    assert program.profile is profile
    assert program.profile.actions == before
    assert profile.actions == before
    assert program.validations[0].id == "association-0001"
    assert program.stylesheets[0].enabled is True
    assert xslt_compiler.calls == []


def test_association_id_cannot_replace_profile_action(xml_document):
    compiler, _ = counting_compiler()
    with pytest.raises(AssociationError, match="association-0001"):
        compiler.compile(
            xml_document(SCHEMA_XML), profile=profile_with_id("association-0001"), settings=ADDITIVE
        )


def test_stylesheet_id_collision_is_also_rejected(xml_document):
    compiler, _ = counting_compiler()
    with pytest.raises(AssociationError, match="association-0002"):
        compiler.compile(
            xml_document(SCHEMA_XML), profile=profile_with_id("association-0002"), settings=ADDITIVE
        )


def test_nested_profile_action_id_collision_is_rejected(xml_document):
    compiler, _ = counting_compiler()
    group = ActionSpec("group", "group", {"actions": (validate_action("association-0001"),)})
    profile = make_profile(group)
    with pytest.raises(AssociationError, match="association-0001"):
        compiler.compile(xml_document(SCHEMA_XML), profile=profile, settings=ADDITIVE)


@pytest.mark.parametrize("mode", [HintMode.INSPECT, HintMode.DOCUMENT])
def test_id_collision_is_rejected_in_inspect_and_document(xml_document, mode):
    compiler, _ = counting_compiler()
    with pytest.raises(AssociationError, match="association-0001"):
        compiler.compile(
            xml_document(SCHEMA_XML),
            profile=profile_with_id("association-0001"),
            settings=AssociationSettings(hints=mode),
        )


def test_off_has_no_ids_so_no_collision_can_occur(xml_document):
    compiler, policy = counting_compiler()
    program = compiler.compile(
        xml_document(SCHEMA_XML),
        profile=profile_with_id("association-0001"),
        settings=AssociationSettings(hints=HintMode.OFF),
    )
    assert program.validations == ()
    assert program.stylesheets == ()
    assert policy.reads == []


def test_conflicting_profile_xsd_remains_authoritative(xml_document):
    compiler, _ = counting_compiler()
    profile = make_profile(validate_action("profile-validate", schema="schema/invoice@1"))
    program = compiler.compile(xml_document(SCHEMA_XML), profile=profile, settings=ADDITIVE)
    assert program.profile is profile
    assert [action.values["schema"] for action in program.profile.actions] == ["schema/invoice@1"]
    # The document schema is appended as a separate validation, never an overlay.
    assert [v.resolved_uri for v in program.validations] == [MAIN]
    assert program.validations[0].namespace == "urn:example"


def test_document_with_profile_never_replaces_it(xml_document):
    compiler, _ = counting_compiler()
    profile = make_profile(validate_action("profile-validate"))
    program = compiler.compile(
        xml_document(SCHEMA_XML),
        profile=profile,
        settings=AssociationSettings(hints=HintMode.DOCUMENT),
    )
    assert program.profile is profile
    assert [action.id for action in program.profile.actions] == ["profile-validate"]
    assert len(program.validations) == 1


def test_exact_duplicates_collapse_and_retain_every_occurrence(xml_document):
    compiler, policy = counting_compiler()
    program = compiler.compile(xml_document(DUPLICATE_XML), settings=ADDITIVE)
    assert len(program.validations) == 1
    validation = program.validations[0]
    assert validation.id == "association-0001"
    assert validation.language == "xsd"
    assert validation.resolved_uri == MAIN
    assert validation.namespace == "urn:example"
    occurrences = validation.provenance.occurrences
    assert len(occurrences) == 2
    assert isinstance(occurrences[0], XmlModelAssociation)
    assert isinstance(occurrences[1], XsdAssociation)
    assert validation.provenance.content_sha256 == sha256(XSD_DOC).hexdigest()
    # Every occurrence reauthorizes through the policy within the call.
    assert [read[0] for read in policy.reads] == [MAIN, MAIN]


def test_stylesheet_only_document_has_route_candidates_but_no_validation_plan(
    xml_document, xslt_compiler
):
    compiler, _ = counting_compiler()
    doc = xml_document(f'<?xml-stylesheet href="{XSLT_URL}" type="text/xsl"?><root/>')
    program = compiler.compile(doc, settings=ADDITIVE)
    assert program.profile is None
    assert program.validations == ()
    assert len(program.stylesheets) == 1
    candidate = program.stylesheets[0]
    assert isinstance(candidate.association, StylesheetAssociation)
    assert candidate.enabled is True
    assert candidate.supported is True
    assert candidate.content_sha256 == sha256(XSLT_DOC).hexdigest()
    assert xslt_compiler.calls == []


def test_unsupported_stylesheet_remains_a_disabled_candidate(xml_document):
    compiler, policy = counting_compiler()
    doc = xml_document('<?xml-stylesheet href="book.css" type="text/css"?><root/>')
    program = compiler.compile(doc, settings=ADDITIVE)
    assert program.validations == ()
    assert program.stylesheets[0].supported is False
    assert program.stylesheets[0].enabled is False
    assert policy.reads == []


def test_compilation_touches_no_output_or_destination(
    xml_document, tmp_path, monkeypatch, xslt_compiler
):
    compiler, _ = counting_compiler()
    sentinel = tmp_path / "output.xml"
    sentinel.write_text("sentinel", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    program = compiler.compile(xml_document(SCHEMA_XML), settings=ADDITIVE)
    assert len(program.validations) == 1
    assert sentinel.read_text(encoding="utf-8") == "sentinel"
    assert [path.name for path in tmp_path.iterdir()] == ["output.xml"]
    assert xslt_compiler.calls == []
