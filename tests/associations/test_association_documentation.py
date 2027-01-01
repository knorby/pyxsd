"""Association guide completeness, boundaries, and executable example."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GUIDE = REPO / "docs" / "associations.md"
PIPELINES = REPO / "docs" / "pipelines.md"


def _read(relative: str) -> str:
    return (REPO / relative).read_text(encoding="utf-8")


def _normalized(text: str) -> str:
    return " ".join(text.split()).lower()


def _guide_blocks() -> dict[str, str]:
    assert GUIDE.is_file(), f"Missing associations guide: {GUIDE}"
    blocks = re.findall(
        r"^```python\n# guide-example: ([\w-]+)\n(.*?)^```$",
        GUIDE.read_text(encoding="utf-8"),
        re.MULTILINE | re.DOTALL,
    )
    assert [name for name, _ in blocks] == ["associations-inspect"]
    return dict(blocks)


REQUIRED_TOPICS = [
    "discover",
    "without resolving",
    "off",
    "inspect",
    "additive",
    "document",
    "xml-model",
    "schematypens",
    "group",
    "phase",
    "schemalocation",
    "nonamespaceschemalocation",
    "xml-stylesheet",
    "alternate",
    "title",
    "media",
    "oasis-xml-catalog",
    "allow_document_catalogs",
    "document catalog",
    "opt-in",
    "ordering",
    "doctype",
    "caller-first",
    "reauthoriz",
    "deduplicat",
    "canonical",
    "associationprogram",
    "associationlimits",
    "max_candidate_pis",
    "max_associations",
    "max_document_catalogs",
    "associationlimiterror",
    "associationresolutionerror",
    "schema-hint",
    "malformed",
    "authoritative",
    "profile",
    "fragment-only",
    "embedded xslt",
    "blocked",
    "route/plan identity",
    "immutable",
]


def test_guide_covers_the_complete_behavior_matrix():
    guide = _normalized(_read("docs/associations.md"))
    for topic in REQUIRED_TOPICS:
        assert topic in guide, topic


def test_guide_names_supported_languages_and_media_types():
    guide = _read("docs/associations.md")
    for phrase in (
        "XSD",
        "RELAX NG",
        "Schematron",
        "NVDL",
        "application/xml",
        "text/xsl",
        "application/xslt+xml",
    ):
        assert phrase in guide, phrase


def test_dtd_requires_explicit_media_type():
    guide = GUIDE.read_text(encoding="utf-8")
    assert 'type="application/xml-dtd"' in guide
    assert "candidate-scoped" in guide


def test_guide_states_no_execution_no_dtd_validation_no_route_selection():
    guide = _normalized(_read("docs/associations.md"))
    assert "never executes" in guide
    assert "no dtd validation" in guide or "does not validate" in guide
    assert "no route selection" in guide or "does not select a route" in guide


def test_guide_documents_d6_consumption_contracts_without_d_labels():
    guide = _read("docs/associations.md")
    assert "route/plan identity" in guide
    assert "target/content" in guide or "target and content" in guide
    assert "fragment-only" in guide
    assert "embedded XSLT" in guide
    assert "blocked" in guide
    assert "remediation" in guide
    assert not re.search(r"\bD[56]\b", guide)


@pytest.mark.parametrize(
    "forbidden",
    [
        "automatically executes the stylesheet",
        "automatically selects a stylesheet",
        "automatically selects the stylesheet",
        "performs dtd validation",
        "validates the document against its dtd",
        "selects the full processing route",
        "xslt replacement",
        "replaces xslt",
    ],
)
def test_guide_makes_no_forbidden_claims(forbidden):
    guide = _normalized(_read("docs/associations.md"))
    assert forbidden not in guide


def test_pipelines_documents_the_association_seam_and_precedence():
    pipelines = _read("docs/pipelines.md")
    normalized = _normalized(pipelines)
    assert "associations" in normalized
    assert "{doc}`associations`" in pipelines
    assert "authoritative" in normalized
    assert "profile" in normalized
    assert "HintMode" in pipelines
    assert "AssociationCompiler" in pipelines
    assert "discover" in normalized


def test_index_conf_readme_and_changelog_register_associations():
    assert "associations" in _read("docs/index.md")
    assert '"pyxsd.associations"' in _read("docs/conf.py")
    assert "associations" in _normalized(_read("README.md"))
    changelog = _normalized(_read("CHANGELOG.md"))
    assert "association" in changelog
    assert "discover" in changelog


def test_documentation_example_runs_offline():
    namespace: dict = {}
    exec(
        compile(_guide_blocks()["associations-inspect"], str(GUIDE), "exec"),
        namespace,
    )
    report = namespace["report"]
    program = namespace["program"]
    assert [type(a).__name__ for a in report.associations] == [
        "XmlModelAssociation",
        "StylesheetAssociation",
        "XsdAssociation",
    ]
    assert len(report.xml_models) == 1
    assert len(report.stylesheets) == 1
    assert len(report.xsd_associations) == 1
    # Default INSPECT mode: reported only, nothing resolved or fetched.
    assert program.validations == ()
    assert len(program.stylesheets) == 1
    assert program.stylesheets[0].enabled is False
    assert program.profile is None
