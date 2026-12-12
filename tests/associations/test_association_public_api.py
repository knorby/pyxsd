"""Public ``pyxsd.associations`` surface, defaults, and immutability.

The supported import root is ``pyxsd.associations`` only.  Internal
resolver and prolog-helper types stay private to their implementation
modules; this contract pins the exact export list so an accidental
addition is a deliberate, reviewed change.
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from io import BytesIO
from types import MappingProxyType

import pytest

import pyxsd.associations as associations
from pyxsd.associations.compiler import AssociationCompiler as CompilerImpl
from pyxsd.associations.discovery import discover as discover_impl
from pyxsd.associations.errors import AssociationError as ErrorImpl
from pyxsd.associations.model import AssociationProgram as ProgramImpl
from pyxsd.associations.resolution import (
    AssociationProvenance as ProvenanceImpl,
)
from pyxsd.catalog.overlays import ProfileOverlay
from pyxsd.catalog.records import ActionSpec, ProfileRecord
from pyxsd.namespaces import parse_with_namespaces
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlParserPolicy

EXPECTED_ALL = [
    "AssociationCompiler",
    "AssociationError",
    "AssociationIssue",
    "AssociationLimitError",
    "AssociationLimits",
    "AssociationProgram",
    "AssociationProvenance",
    "AssociationReport",
    "AssociationResolutionError",
    "AssociationResolutionProvenance",
    "AssociationSettings",
    "AssociationValidation",
    "CatalogAssociation",
    "GroupDecision",
    "HintMode",
    "PseudoAttribute",
    "PseudoAttributeSet",
    "ResolvedCatalogAssociation",
    "SchemaLanguage",
    "StylesheetAssociation",
    "StylesheetCandidate",
    "StylesheetProvenance",
    "XmlModelAssociation",
    "XsdAssociation",
    "XsdHintSource",
    "discover",
]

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


class CountingPolicy:
    """A fake resource policy recording every interaction."""

    def __init__(self, resources=None):
        self.resources = dict(resources or {})
        self.authorizations = []
        self.reads = []
        self.parses = []
        self.scopes = []

    def authorize(self, source, *, base, purpose):
        self.authorizations.append((source, base, purpose))
        return source

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        self.authorize(source, base=base, purpose=purpose)
        try:
            content = self.resources[source]
        except KeyError:
            raise ResourcePolicyError(f"fake policy has no resource {source}") from None
        return ResourceData(source, content)

    def parse(self, data, context):
        self.parses.append(data)
        return parse_with_namespaces(
            BytesIO(data.content), context, policy=XmlParserPolicy.strict()
        )

    @contextmanager
    def _pyxsd_compilation_scope(self, *, root_read):
        self.scopes.append(root_read)
        yield


def make_profile(*actions):
    record = ProfileRecord(
        "demo", "invoice", "1", source_format="format/doc", actions=list(actions)
    )
    return ProfileOverlay(str(record.id), (), overlay_id="test-overlay").apply(record)


def _frozen_assignment(obj, field, value):
    with pytest.raises(FrozenInstanceError):
        setattr(obj, field, value)


# -- exact export contract ----------------------------------------------------


def test_all_is_exactly_the_supported_twenty_six_names():
    assert associations.__all__ == EXPECTED_ALL
    assert len(associations.__all__) == 26
    assert len(set(associations.__all__)) == 26
    for name in EXPECTED_ALL:
        assert hasattr(associations, name), name
        assert getattr(associations, name) is not None, name


def test_dir_has_no_accidental_public_names_beyond_all():
    public = {
        name
        for name in dir(associations)
        if not name.startswith("_") and not inspect.ismodule(getattr(associations, name))
    }
    assert public == set(EXPECTED_ALL)


@pytest.mark.parametrize(
    "internal",
    [
        "AssociationResolver",
        "ResolvedAssociations",
        "ResolvedValidation",
        "ResolvedStylesheetAssociation",
        "parse_pseudo_attributes",
        "scan_prolog",
        "PiByteSpan",
        "PrologFacts",
        "byte_span_to_text_span",
        "parse_xml_model_association",
        "extract_xsd_associations",
        "MediaLanguageEvidence",
    ],
)
def test_internal_implementation_names_are_not_root_exports(internal):
    assert internal not in associations.__all__
    assert not hasattr(associations, internal)


def test_exports_are_the_canonical_implementation_objects():
    assert associations.discover is discover_impl
    assert associations.AssociationCompiler is CompilerImpl
    assert associations.AssociationError is ErrorImpl
    assert associations.AssociationProgram is ProgramImpl
    assert associations.AssociationProvenance is ProvenanceImpl


def test_public_callables_are_discover_and_compiler_compile():
    assert associations.discover.__module__ == "pyxsd.associations.discovery"
    assert associations.AssociationCompiler.__module__ == "pyxsd.associations.compiler"
    assert callable(associations.discover)
    assert callable(associations.AssociationCompiler.compile)
    functions = [name for name in EXPECTED_ALL if inspect.isfunction(getattr(associations, name))]
    assert functions == ["discover"]


# -- hint mode and settings defaults ------------------------------------------


def test_hint_mode_values_are_exact():
    assert [(member.name, member.value) for member in associations.HintMode] == [
        ("OFF", "off"),
        ("INSPECT", "inspect"),
        ("ADDITIVE", "additive"),
        ("DOCUMENT", "document"),
    ]


def test_association_limits_defaults_are_exact():
    limits = associations.AssociationLimits()
    assert limits.max_candidate_pis == 1024
    assert limits.max_pseudo_attributes_per_pi == 64
    assert limits.max_pi_content_characters == 65536
    assert limits.max_associations == 1024
    assert limits.max_document_catalogs == 16


def test_association_settings_defaults_are_exact():
    settings = associations.AssociationSettings()
    assert settings.hints is associations.HintMode.INSPECT
    assert settings.group is None
    assert settings.allow_document_catalogs is False
    assert settings.limits == associations.AssociationLimits()


# -- frozen models and read-only collections -----------------------------------


def test_limits_and_settings_are_frozen():
    _frozen_assignment(associations.AssociationLimits(), "max_associations", 5)
    _frozen_assignment(associations.AssociationSettings(), "group", "g1")
    _frozen_assignment(associations.AssociationSettings(), "hints", associations.HintMode.OFF)


def test_association_variants_are_frozen():
    catalog = associations.CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    _frozen_assignment(catalog, "catalog", "other.xml")

    xml_model = associations.XmlModelAssociation(href="s.xsd", ordinal=1)
    _frozen_assignment(xml_model, "href", "other.xsd")

    stylesheet = associations.StylesheetAssociation(href="s.xsl", ordinal=2)
    _frozen_assignment(stylesheet, "href", "other.xsl")

    xsd = associations.XsdAssociation(
        href="s.xsd",
        namespace=None,
        source="noNamespaceSchemaLocation",
        ordinal=0,
    )
    _frozen_assignment(xsd, "href", "other.xsd")


def test_report_and_pseudo_values_are_frozen():
    report = associations.AssociationReport()
    _frozen_assignment(report, "source", "other.xml")

    pseudo = associations.PseudoAttribute(
        name="href", value="s.xsd", name_offset=0, value_offset=5, end_offset=13
    )
    _frozen_assignment(pseudo, "value", "other.xsd")

    issue = associations.AssociationIssue(code="c", message="m")
    _frozen_assignment(issue, "code", "other")


def test_extensions_and_by_name_are_read_only_mappings():
    xml_model = associations.XmlModelAssociation(href="s.xsd", ordinal=0, extensions={"ext": "1"})
    assert isinstance(xml_model.extensions, MappingProxyType)
    with pytest.raises(TypeError):
        xml_model.extensions["ext"] = "2"

    pseudo_set = associations.PseudoAttributeSet(
        values=(
            associations.PseudoAttribute(
                name="href", value="s.xsd", name_offset=0, value_offset=5, end_offset=13
            ),
        )
    )
    assert isinstance(pseudo_set.by_name, MappingProxyType)
    with pytest.raises(TypeError):
        pseudo_set.by_name["href"] = pseudo_set.values[0]
    assert isinstance(pseudo_set.values, tuple)


def _compiled_program(xml_document):
    policy = CountingPolicy({MAIN: XSD_DOC, XSLT_URL: XSLT_DOC})
    compiler = associations.AssociationCompiler(resource_policy=policy)  # type: ignore[arg-type]
    profile = make_profile(
        ActionSpec("profile-validate", "validate", {"schema": "schema/invoice@1"})
    )
    settings = associations.AssociationSettings(hints=associations.HintMode.ADDITIVE)
    program = compiler.compile(xml_document(SCHEMA_XML), profile=profile, settings=settings)
    return program, profile


def test_program_validation_candidate_and_report_are_frozen(xml_document):
    program, _ = _compiled_program(xml_document)
    assert len(program.validations) == 1
    assert len(program.stylesheets) == 1

    _frozen_assignment(program, "profile", None)
    _frozen_assignment(program.report, "source", "other.xml")
    _frozen_assignment(program.validations[0], "href", "other.xsd")
    _frozen_assignment(program.stylesheets[0], "enabled", False)


def test_program_collections_are_tuples_and_options_read_only(xml_document):
    program, profile = _compiled_program(xml_document)
    assert program.profile is profile
    assert isinstance(program.validations, tuple)
    assert isinstance(program.stylesheets, tuple)
    assert isinstance(program.catalogs, tuple)
    assert isinstance(program.report.associations, tuple)
    assert isinstance(program.report.issues, tuple)
    assert isinstance(program.report.decisions, tuple)
    assert isinstance(program.validations[0].options, MappingProxyType)
    assert isinstance(program.validations[0].provenance.occurrences, tuple)

    with pytest.raises(TypeError):
        program.validations[0] = program.validations[0]  # type: ignore[index]
    with pytest.raises(TypeError):
        program.validations[0].options["k"] = "v"  # type: ignore[index]


def test_profile_identity_and_actions_are_unchanged(xml_document):
    program, profile = _compiled_program(xml_document)
    before = profile.actions
    assert program.profile is profile
    assert program.profile.actions == before
    assert [action.id for action in program.profile.actions] == ["profile-validate"]
    assert [action.values["schema"] for action in program.profile.actions] == ["schema/invoice@1"]


def test_default_settings_never_fetch(xml_document):
    policy = CountingPolicy({MAIN: XSD_DOC, XSLT_URL: XSLT_DOC})
    compiler = associations.AssociationCompiler(resource_policy=policy)  # type: ignore[arg-type]
    program = compiler.compile(xml_document(SCHEMA_XML))
    # INSPECT: reported only; no read, authorization, parse, or scope.
    assert policy.reads == []
    assert policy.authorizations == []
    assert policy.parses == []
    assert policy.scopes == []
    assert program.validations == ()
    assert len(program.report.xml_models) == 1
    assert len(program.stylesheets) == 1
    assert program.stylesheets[0].enabled is False
