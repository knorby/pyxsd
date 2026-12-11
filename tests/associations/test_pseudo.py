"""Standards-exact pseudo-attribute grammar and association model tests."""

from __future__ import annotations

import pickle
from dataclasses import FrozenInstanceError

import pytest

from pyxsd.associations.errors import AssociationError, AssociationLimitError
from pyxsd.associations.model import (
    AssociationIssue,
    AssociationLimits,
    AssociationReport,
    CatalogAssociation,
    GroupDecision,
    PseudoAttribute,
    PseudoAttributeSet,
)
from pyxsd.associations.pseudo import PseudoAttributeError, parse_pseudo_attributes
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation, SourceTextSpan

LIMITS = AssociationLimits()


def parse(
    content: str, *, limits: AssociationLimits = LIMITS, target: str = "xml-model", ordinal: int = 0
):
    return parse_pseudo_attributes(content, target=target, ordinal=ordinal, limits=limits)


def test_parses_references_and_preserves_order_and_extensions():
    parsed = parse('href="a&amp;b.xsd" phase="&#35;DEFAULT" vendor="\'v\'"')
    assert [a.name for a in parsed.values] == ["href", "phase", "vendor"]
    assert parsed.by_name["href"].value == "a&b.xsd"
    assert parsed.by_name["phase"].value == "#DEFAULT"
    assert parsed.by_name["vendor"].value == "'v'"


def test_preserves_authored_order_not_sorted_order():
    parsed = parse('zeta="1" alpha="2" middle="3"')
    assert [a.name for a in parsed.values] == ["zeta", "alpha", "middle"]
    assert list(parsed.by_name) == ["zeta", "alpha", "middle"]


def test_exact_offsets():
    parsed = parse('a="1" b="22"')
    first, second = parsed.values
    assert (first.name_offset, first.value_offset, first.end_offset) == (0, 2, 5)
    assert (second.name_offset, second.value_offset, second.end_offset) == (6, 8, 12)


def test_offsets_with_leading_whitespace_and_references():
    content = '  href="&lt;x&gt;"'
    parsed = parse(content)
    (attr,) = parsed.values
    assert attr.name_offset == 2
    assert attr.value_offset == content.index('"')
    assert attr.end_offset == len(content)
    assert attr.value == "<x>"


def test_empty_and_whitespace_only_content():
    assert parse("").values == ()
    assert parse("").by_name == {}
    assert parse(" \t\n\r ").values == ()


def test_leading_and_trailing_whitespace_variants():
    parsed = parse('\n href = "a" \t phase\t=\n"b"\r\n')
    assert parsed.by_name["href"].value == "a"
    assert parsed.by_name["phase"].value == "b"


@pytest.mark.parametrize(
    "content",
    [
        'href="a"',
        "href='a'",
        'href \t\n=\r "a"',
        'href=""',
        "href=''",
        'href="a\'b"',
        "href='a\"b'",
        'href="a>b ] = ?"',
        'href="a?>b"',
        'href="line1\nline2\ttabcr\rx"',
    ],
)
def test_quoted_forms(content):
    parsed = parse(content)
    assert [a.name for a in parsed.values] == ["href"]


def test_literal_values_preserved_exactly():
    assert parse('href="line1\nline2\ttabcr\rx"').by_name["href"].value == "line1\nline2\ttabcr\rx"
    assert parse("href='a\"b'").by_name["href"].value == 'a"b'
    assert parse('href="a\'b"').by_name["href"].value == "a'b"
    assert parse('href=""').by_name["href"].value == ""


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('href="&amp;"', "&"),
        ('href="&lt;"', "<"),
        ('href="&gt;"', ">"),
        ('href="&quot;"', '"'),
        ('href="&apos;"', "'"),
        ("href='&quot;'", '"'),
        ("href='&apos;'", "'"),
        ('href="&amp;lt;"', "&lt;"),
        ('href="&#35;"', "#"),
        ('href="&#x23;"', "#"),
        ('href="&#x2F;"', "/"),
        ('href="&#00035;"', "#"),
        ('href="&#x00023;"', "#"),
        ('href="&#00000000000065;"', "A"),
        ('href="&#34;"', '"'),
        ("href='&#34;'", '"'),
        ('href="&#39;"', "'"),
        ('href="&#x26;"', "&"),
        ('href="&#60;"', "<"),
        ('href="&#9;&#10;"', "\t\n"),
        ('href="&#xD7FF;"', "\ud7ff"),
        ('href="&#xE000;"', "\ue000"),
        ('href="&#xFFFD;"', "\ufffd"),
        ('href="&#x10FFFF;"', "\U0010ffff"),
    ],
)
def test_predefined_and_numeric_references_decode(content, expected):
    assert parse(content).by_name["href"].value == expected


@pytest.mark.parametrize(
    "content",
    [
        'caf\u00e9="x"',
        '\u03b1="x"',
        '\u540d\u79f0="x"',
        "_underscore=1".replace("=1", '="x"'),
        'xml:lang="x"',
        ':colon="x"',
        'a-1.2\u00b7b="x"',
        'e\u0301="x"',
        'a\u203fb="x"',
        '\U00010348x="x"',
        'A9="x"',
    ],
)
def test_legal_non_ascii_and_punctuated_names(content):
    parsed = parse(content)
    assert parsed.values[0].value == "x"


def test_non_ascii_values():
    parsed = parse('title="caf\u00e9 \u540d\u79f0 \U0001f600"')
    assert parsed.by_name["title"].value == "caf\u00e9 \u540d\u79f0 \U0001f600"


@pytest.mark.parametrize(
    ("content", "offset"),
    [
        ("href=a.xsd", 5),
        ('href="a" href="b"', 9),
        ('href="&unknown;"', 6),
        ('href="&AMP;"', 6),
        ('href="&#0;"', 6),
        ('href="&#8;"', 6),
        ('href="&#xD800;"', 6),
        ('href="&#xDFFF;"', 6),
        ('href="&#xFFFE;"', 6),
        ('href="&#xFFFF;"', 6),
        ('href="&#x110000;"', 6),
        ('href="&#99999999999999999999;"', 6),
        ('href="raw&value"', 9),
        ('href="unterminated', 5),
        ("href='unterminated", 5),
        ("href=\"a'", 5),
        ('href="a<b"', 7),
        ('href "a"', 5),
        ("href", 4),
        ("href ", 5),
        ("href=", 5),
        ('1href="a"', 0),
        ('-href="a"', 0),
        ('.href="a"', 0),
        ('href="a"phase="b"', 8),
        ('href="a" !', 9),
        ('href="a" =', 9),
        ('href="a" "x"', 9),
        ('href="&amp"', 6),
        ('href="&;"', 6),
        ('href="&#;"', 6),
        ('href="&#x;"', 6),
        ('href="&#X41;"', 6),
        ('href="&#xG;"', 6),
        ('href="&#12a;"', 6),
        ('href="a&"', 7),
        ('href="&123;"', 6),
        ('href="\x00"', 6),
        ('href="\x0c"', 6),
        ('href="\ud800"', 6),
        ('h@ref="a"', 1),
        ('h\u200bref="a"', 1),
    ],
)
def test_malformed_pseudo_attributes_are_errors(content, offset):
    with pytest.raises(PseudoAttributeError) as caught:
        parse(content)
    assert caught.value.offset >= 0
    assert caught.value.offset == offset
    assert caught.value.target == "xml-model"
    assert caught.value.ordinal == 0


@pytest.mark.parametrize(
    "content",
    [
        "href=a.xsd",
        'href="a" href="b"',
        'href="&unknown;"',
        'href="&#0;"',
        'href="raw&value"',
        'href="unterminated',
        "junk",
        'href="a" trailing',
        "href==",
        "='a'",
        '"href"="a"',
        'href="a" /',
    ],
)
def test_malformed_pseudo_attributes_raise(content):
    with pytest.raises(PseudoAttributeError):
        parse(content)


def test_error_carries_target_and_ordinal():
    with pytest.raises(PseudoAttributeError) as caught:
        parse('href="&unknown;"', target="xml-stylesheet", ordinal=7)
    assert caught.value.target == "xml-stylesheet"
    assert caught.value.ordinal == 7
    assert caught.value.offset == 6
    assert caught.value.code == "association-pseudo-attributes-invalid"
    assert "unknown" not in str(caught.value) or "entity" in str(caught.value)


def test_error_is_value_error_and_message_preserved():
    error = PseudoAttributeError("bad pseudo-attribute", "xml-model", 3, 4)
    assert isinstance(error, ValueError)
    assert str(error) == "bad pseudo-attribute"
    assert (error.target, error.ordinal, error.offset) == ("xml-model", 3, 4)
    restored = pickle.loads(pickle.dumps(error))
    assert str(restored) == "bad pseudo-attribute"
    assert (restored.target, restored.ordinal, restored.offset) == ("xml-model", 3, 4)


def test_by_name_is_immutable_and_attributes_frozen():
    parsed = parse('href="a.xsd"')
    with pytest.raises(TypeError):
        parsed.by_name["href"] = parsed.values[0]  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        parsed.values[0].name = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        parsed.values = ()  # type: ignore[misc]


def test_pseudo_attribute_set_container_protocol():
    empty = PseudoAttributeSet()
    assert len(empty) == 0
    assert list(empty) == []
    parsed = parse('a="1" b="2"')
    assert len(parsed) == 2
    assert list(parsed) == list(parsed.values)


def test_pseudo_attribute_set_rejects_duplicate_names_when_hand_built():
    attr = PseudoAttribute("href", "a", 0, 5, 8)
    with pytest.raises(ValueError, match="duplicate"):
        PseudoAttributeSet(values=(attr, attr))


def test_pseudo_attribute_set_hand_built_by_name():
    attr = PseudoAttribute("href", "a", 0, 5, 8)
    parsed = PseudoAttributeSet(values=(attr,))
    assert parsed.by_name == {"href": attr}
    assert hash(parsed) == hash(PseudoAttributeSet(values=(attr,)))


def test_content_length_budget_exact_and_exceeded():
    limits = AssociationLimits(max_pi_content_characters=9)
    assert parse('href="ab"', limits=limits).by_name["href"].value == "ab"
    with pytest.raises(AssociationLimitError) as caught:
        parse('href="abc"', limits=limits, target="xml-stylesheet", ordinal=2)
    assert caught.value.budget == "max_pi_content_characters"
    assert caught.value.configured == 9
    assert caught.value.observed == 10
    assert caught.value.target == "xml-stylesheet"
    assert caught.value.ordinal == 2


def test_content_length_budget_precedes_syntax_errors():
    limits = AssociationLimits(max_pi_content_characters=4)
    with pytest.raises(AssociationLimitError):
        parse("not valid at all !!!!!", limits=limits)


def test_pseudo_attribute_count_budget_exact_and_exceeded():
    limits = AssociationLimits(max_pseudo_attributes_per_pi=2)
    parsed = parse('a="1" b="2"', limits=limits)
    assert [a.name for a in parsed.values] == ["a", "b"]
    # Trailing whitespace after exactly the budget is not another attribute.
    assert len(parse('a="1" b="2"  ', limits=limits).values) == 2
    with pytest.raises(AssociationLimitError) as caught:
        parse('a="1" b="2" c="3"', limits=limits)
    assert caught.value.budget == "max_pseudo_attributes_per_pi"
    assert caught.value.configured == 2
    assert caught.value.observed == 3


def test_default_limits():
    limits = AssociationLimits()
    assert limits.max_candidate_pis == 1024
    assert limits.max_pseudo_attributes_per_pi == 64
    assert limits.max_pi_content_characters == 65_536
    assert limits.max_associations == 1024
    assert limits.max_document_catalogs == 16


def test_default_pseudo_attribute_budget():
    content = " ".join(f'a{i}="x"' for i in range(65))
    with pytest.raises(AssociationLimitError) as caught:
        parse(content)
    assert caught.value.configured == 64
    assert caught.value.observed == 65


@pytest.mark.parametrize("bad", [True, False, 1.5, "64", 0, -3])
def test_limits_require_positive_integers(bad):
    with pytest.raises(ValueError, match="max_pseudo_attributes_per_pi"):
        AssociationLimits(max_pseudo_attributes_per_pi=bad)  # type: ignore[arg-type]


def test_limit_error_hierarchy_message_and_pickle():
    error = AssociationLimitError("max_pseudo_attributes_per_pi", 64, 65, "xml-model", 1)
    assert isinstance(error, AssociationError)
    assert isinstance(error, PyXSDError)
    assert "max_pseudo_attributes_per_pi" in str(error)
    assert "64" in str(error)
    assert "65" in str(error)
    assert (error.budget, error.configured, error.observed) == (
        "max_pseudo_attributes_per_pi",
        64,
        65,
    )
    assert (error.target, error.ordinal) == ("xml-model", 1)
    restored = pickle.loads(pickle.dumps(error))
    assert (restored.budget, restored.configured, restored.observed) == (error.budget, 64, 65)
    assert (restored.target, restored.ordinal) == ("xml-model", 1)
    assert str(restored) == str(error)


def test_limit_error_without_target_context():
    error = AssociationLimitError("max_candidate_pis", 1024, 1025)
    assert error.target is None
    assert error.ordinal is None


def test_association_issue_defaults_and_fields():
    issue = AssociationIssue("association-test", "something happened")
    assert (issue.code, issue.message) == ("association-test", "something happened")
    assert issue.target is None
    assert issue.ordinal is None
    assert issue.location is None
    assert issue.excerpt is None
    assert issue.severity == "error"
    location = IssueLocation(
        "doc.xml",
        (),
        span=SourceTextSpan(start=2, end=5, line=1, column=3, end_line=1, end_column=6),
    )
    detailed = AssociationIssue(
        "association-catalog-order",
        "late catalog",
        target="oasis-xml-catalog",
        ordinal=4,
        location=location,
        excerpt='<?oasis-xml-catalog catalog="x"?>',
        severity="ignored",
    )
    assert detailed.location == location
    assert detailed.excerpt == '<?oasis-xml-catalog catalog="x"?>'
    assert detailed.severity == "ignored"
    with pytest.raises(FrozenInstanceError):
        detailed.code = "other"  # type: ignore[misc]


def test_association_report_defaults_and_fields():
    report = AssociationReport()
    assert report.source is None
    assert report.group is None
    assert report.associations == ()
    assert report.issues == ()
    assert report.decisions == ()
    issue = AssociationIssue("association-test", "note", severity="warning")
    catalog = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    decision = GroupDecision(0, True, "selected")
    filled = AssociationReport(
        source="doc.xml",
        group="Strict",
        associations=(catalog,),
        issues=(issue,),
        decisions=(decision,),
    )
    assert filled.source == "doc.xml"
    assert filled.group == "Strict"
    assert filled.associations == (catalog,)
    assert filled.catalogs == (catalog,)
    assert filled.xml_models == ()
    assert filled.issues == (issue,)
    assert filled.decisions == (decision,)
    with pytest.raises(FrozenInstanceError):
        filled.group = "other"  # type: ignore[misc]
