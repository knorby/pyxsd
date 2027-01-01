"""``xml-model`` languages, groups, phases, and extension attributes."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from pyxsd.associations.discovery import discover
from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import (
    AssociationLimits,
    AssociationReport,
    CatalogAssociation,
    GroupDecision,
    SchemaLanguage,
    XmlModelAssociation,
)
from pyxsd.associations.xml_model import infer_declared_language

XSD_NS = "http://www.w3.org/2001/XMLSchema"
RNG_NS = "http://relaxng.org/ns/structure/1.0"
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"
LEGACY_SCHEMATRON_NS = "http://www.ascc.net/xml/schematron"
NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
RNC_MEDIA_TYPE = "application/relax-ng-compact-syntax"

MULTI_GROUP_XML = (
    f'<?xml-model href="default.xsd" schematypens="{XSD_NS}"?>'
    f'<?xml-model href="strict.xsd" group="strict" schematypens="{XSD_NS}"?>'
    f'<?xml-model href="loose.rng" group="loose" schematypens="{RNG_NS}"?>'
    f'<?xml-model href="strict.sch" group="strict" '
    f'schematypens="{SCHEMATRON_NS}" phase="#DEFAULT"?>'
    f'<?xml-model href="empty.sch" group="" schematypens="{SCHEMATRON_NS}"?>'
    "<root/>"
)


def test_default_and_named_group_selection(xml_document):
    report = discover(xml_document(MULTI_GROUP_XML), group="strict")
    assert [a.href for a in report.xml_models if a.selected] == [
        "strict.xsd",
        "strict.sch",
    ]
    assert report.xml_models[0].phase is None


def test_default_type_phase_and_extension_attributes(xml_document):
    model = discover(
        xml_document('<?xml-model href="rules.sch" phase="#DEFAULT" vendor="v"?><root/>')
    ).xml_models[0]
    assert model.type == "application/xml"
    assert model.phase == "#DEFAULT"
    assert model.extensions["vendor"] == "v"


def test_default_group_selects_missing_and_empty_groups_only(xml_document):
    report = discover(xml_document(MULTI_GROUP_XML))
    assert [a.href for a in report.xml_models if a.selected] == ["default.xsd", "empty.sch"]
    assert [(a.href, a.selected) for a in report.xml_models] == [
        ("default.xsd", True),
        ("strict.xsd", False),
        ("loose.rng", False),
        ("strict.sch", False),
        ("empty.sch", True),
    ]


def test_named_group_never_implicitly_includes_ungrouped_associations(xml_document):
    report = discover(xml_document(MULTI_GROUP_XML), group="loose")
    assert [a.href for a in report.xml_models if a.selected] == ["loose.rng"]
    assert report.group == "loose"


def test_empty_group_argument_selects_the_default_group(xml_document):
    report = discover(xml_document(MULTI_GROUP_XML), group="")
    assert [a.href for a in report.xml_models if a.selected] == ["default.xsd", "empty.sch"]


def test_group_decisions_explain_every_xml_model_in_prolog_order(xml_document):
    report = discover(xml_document(MULTI_GROUP_XML), group="strict")
    assert report.decisions == (
        GroupDecision(0, False, "ungrouped xml-model association is not selected by a named group"),
        GroupDecision(1, True, "xml-model association matches the requested group"),
        GroupDecision(2, False, "xml-model group does not match the requested group"),
        GroupDecision(3, True, "xml-model association matches the requested group"),
        GroupDecision(4, False, "ungrouped xml-model association is not selected by a named group"),
    )


def test_default_group_decisions_explain_grouped_exclusions(xml_document):
    report = discover(xml_document(MULTI_GROUP_XML))
    assert report.decisions == (
        GroupDecision(0, True, "ungrouped xml-model association selected by default"),
        GroupDecision(1, False, "grouped xml-model association is not selected by default"),
        GroupDecision(2, False, "grouped xml-model association is not selected by default"),
        GroupDecision(3, False, "grouped xml-model association is not selected by default"),
        GroupDecision(4, True, "ungrouped xml-model association selected by default"),
    )


@pytest.mark.parametrize(
    ("pseudo_attributes", "expected"),
    [
        (f'href="s.xsd" schematypens="{XSD_NS}"', "xsd"),
        (f'href="s.rng" schematypens="{RNG_NS}"', "rng"),
        (f'href="s.rnc" type="{RNC_MEDIA_TYPE}"', "rnc"),
        ('href="s" type="application/xml-dtd"', "dtd"),
        ('href="s.dtd"', None),
        (f'href="s.sch" schematypens="{SCHEMATRON_NS}"', "schematron"),
        (f'href="s.sch" schematypens="{LEGACY_SCHEMATRON_NS}"', "schematron"),
        (f'href="s.nvdl" schematypens="{NVDL_NS}"', "nvdl"),
    ],
)
def test_declared_language_evidence_for_each_supported_language(
    xml_document, pseudo_attributes, expected: SchemaLanguage
):
    model = discover(xml_document(f"<?xml-model {pseudo_attributes}?><root/>")).xml_models[0]
    assert infer_declared_language(model) == expected
    assert model.supported is True
    assert model.selected is True


def test_infer_declared_language_uses_only_explicit_evidence():
    cases: tuple[tuple[XmlModelAssociation, SchemaLanguage | None], ...] = (
        (XmlModelAssociation(href="s.xsd", ordinal=0, schematypens=XSD_NS), "xsd"),
        (XmlModelAssociation(href="s.rng", ordinal=0, schematypens=RNG_NS), "rng"),
        (XmlModelAssociation(href="s.rnc", ordinal=0, type=RNC_MEDIA_TYPE), "rnc"),
        (XmlModelAssociation(href="s.sch", ordinal=0, schematypens=SCHEMATRON_NS), "schematron"),
        (
            XmlModelAssociation(href="s.sch", ordinal=0, schematypens=LEGACY_SCHEMATRON_NS),
            "schematron",
        ),
        (XmlModelAssociation(href="s.nvdl", ordinal=0, schematypens=NVDL_NS), "nvdl"),
        (XmlModelAssociation(href="s.xml", ordinal=0), None),
    )
    for association, expected in cases:
        assert infer_declared_language(association) == expected


def test_bare_application_xml_is_not_guessed_as_xsd(xml_document):
    report = discover(xml_document('<?xml-model href="bare.xml"?><root/>'))
    model = report.xml_models[0]
    assert model.type == "application/xml"
    assert infer_declared_language(model) is None
    # Language is undetermined pending content evidence, not unsupported.
    assert model.supported is True
    assert report.issues == ()


def test_bare_xml_with_normalized_media_type_is_supported(xml_document):
    for media in ("Text/Xml; charset=utf-8", "APPLICATION/XML", "application/xml; charset=utf-8"):
        model = discover(
            xml_document(f'<?xml-model href="bare.xml" type="{media}"?><root/>')
        ).xml_models[0]
        assert infer_declared_language(model) is None
        assert model.supported is True


def test_dtd_media_type_is_supported_without_a_schema_namespace(xml_document):
    report = discover(xml_document('<?xml-model href="s.dtd" type="application/xml-dtd"?><root/>'))
    assert [a.href for a in report.xml_models] == ["s.dtd"]
    model = report.xml_models[0]
    assert infer_declared_language(model) == "dtd"
    assert model.supported is True
    assert report.issues == ()


def test_unknown_schematypens_remains_visible_but_unsupported(xml_document):
    report = discover(
        xml_document('<?xml-model href="s.xsd" schematypens="urn:example:unknown"?><root/>')
    )
    model = report.xml_models[0]
    assert model.schematypens == "urn:example:unknown"
    assert infer_declared_language(model) is None
    assert model.supported is False


def test_unknown_media_type_remains_visible_but_unsupported(xml_document):
    report = discover(
        xml_document('<?xml-model href="s.bin" type="application/x-example"?><root/>')
    )
    model = report.xml_models[0]
    assert model.type == "application/x-example"
    assert infer_declared_language(model) is None
    assert model.supported is False


def test_candidate_namespace_must_match_exactly(xml_document):
    model = discover(
        xml_document(f'<?xml-model href="s.xsd" schematypens="{XSD_NS}/"?><root/>')
    ).xml_models[0]
    assert infer_declared_language(model) is None
    assert model.supported is False


def test_known_schematypens_wins_over_advisory_type(xml_document):
    model = discover(
        xml_document(
            f'<?xml-model href="s.xsd" type="application/xml-dtd" schematypens="{XSD_NS}"?><root/>'
        )
    ).xml_models[0]
    assert infer_declared_language(model) == "xsd"
    assert model.supported is True


def test_unknown_schematypens_wins_over_rnc_media_type(xml_document):
    model = discover(
        xml_document(
            f'<?xml-model href="s.rnc" type="{RNC_MEDIA_TYPE}" schematypens="urn:unknown"?><root/>'
        )
    ).xml_models[0]
    assert infer_declared_language(model) is None
    assert model.supported is False


def test_empty_type_is_retained_and_unsupported(xml_document):
    model = discover(xml_document('<?xml-model href="s.xsd" type=""?><root/>')).xml_models[0]
    assert model.type == ""
    assert infer_declared_language(model) is None
    assert model.supported is False


def test_phase_is_retained_on_non_schematron_languages(xml_document):
    model = discover(
        xml_document(f'<?xml-model href="s.xsd" schematypens="{XSD_NS}" phase="#ALL"?><root/>')
    ).xml_models[0]
    assert model.phase == "#ALL"
    assert infer_declared_language(model) == "xsd"


def test_named_phase_is_retained_for_schematron(xml_document):
    model = discover(
        xml_document(
            f'<?xml-model href="s.sch" schematypens="{SCHEMATRON_NS}" phase="strict-phase"?><root/>'
        )
    ).xml_models[0]
    assert model.phase == "strict-phase"
    assert infer_declared_language(model) == "schematron"


def test_all_known_fields_extensions_and_raw_values_are_retained(xml_document):
    content = (
        f'href="s.xsd" type="application/xml" schematypens="{XSD_NS}" '
        'charset="utf-8" title="Main schema" group="strict" phase="#ANY" '
        'vendor="v" x-extra="e"'
    )
    report = discover(xml_document(f"<?xml-model {content}?><root/>"), group="Strict")
    model = report.xml_models[0]
    assert model.href == "s.xsd"
    assert model.type == "application/xml"
    assert model.schematypens == XSD_NS
    assert model.charset == "utf-8"
    assert model.title == "Main schema"
    assert model.group == "strict"
    assert model.phase == "#ANY"
    assert dict(model.extensions) == {"vendor": "v", "x-extra": "e"}
    assert list(model.extensions) == ["vendor", "x-extra"]
    assert model.ordinal == 0
    assert model.content == content
    assert model.target == "xml-model"
    assert model.pseudo_attributes.by_name["href"].value == "s.xsd"
    assert model.pseudo_attributes.by_name["vendor"].value == "v"
    assert report.group == "Strict"
    assert model.selected is False
    assert model.source_location is not None
    assert model.source_location.span is not None
    assert model.source_location.span.start == 0
    assert model.source_location.span.end == len(f"<?xml-model {content}?>")


def test_extensions_are_an_immutable_mapping(xml_document):
    model = discover(xml_document('<?xml-model href="s.sch" vendor="v"?><root/>')).xml_models[0]
    with pytest.raises(TypeError):
        model.extensions["vendor"] = "other"  # type: ignore[index]


def test_missing_fields_default_to_none(xml_document):
    model = discover(xml_document('<?xml-model href="s.xsd"?><root/>')).xml_models[0]
    assert model.schematypens is None
    assert model.charset is None
    assert model.title is None
    assert model.group is None
    assert model.phase is None
    assert dict(model.extensions) == {}


def test_xml_model_association_is_frozen(xml_document):
    model = discover(xml_document('<?xml-model href="s.xsd"?><root/>')).xml_models[0]
    with pytest.raises(FrozenInstanceError):
        model.href = "other.xsd"  # type: ignore[misc]


def test_missing_href_is_an_issue_not_an_association(xml_document):
    report = discover(xml_document(f'<?xml-model schematypens="{XSD_NS}"?><root/>'))
    assert report.xml_models == ()
    assert report.decisions == ()
    assert [i.code for i in report.issues] == ["association-href-required"]
    issue = report.issues[0]
    assert issue.target == "xml-model"
    assert issue.ordinal == 0
    assert issue.excerpt == f'<?xml-model schematypens="{XSD_NS}"?>'
    assert issue.location is not None
    assert issue.location.span is not None
    assert issue.location.span.start == 0


def test_empty_href_is_an_issue_not_an_association(xml_document):
    report = discover(xml_document('<?xml-model href=""?><root/>'))
    assert report.xml_models == ()
    assert [i.code for i in report.issues] == ["association-href-required"]


def test_malformed_xml_model_pseudo_attributes_become_an_issue(xml_document):
    report = discover(xml_document("<?xml-model href=s.xsd?><root/>"))
    assert report.xml_models == ()
    assert [i.code for i in report.issues] == ["association-pseudo-attributes-invalid"]
    issue = report.issues[0]
    assert issue.target == "xml-model"
    assert issue.ordinal == 0


def test_duplicate_xml_model_pseudo_attribute_becomes_an_issue(xml_document):
    report = discover(xml_document('<?xml-model href="a.xsd" href="b.xsd"?><root/>'))
    assert report.xml_models == ()
    assert [i.code for i in report.issues] == ["association-pseudo-attributes-invalid"]


def test_catalogs_and_xml_models_preserve_interleaved_prolog_order(xml_document):
    report = discover(
        xml_document(
            '<?oasis-xml-catalog catalog="cat.xml"?>'
            f'<?xml-model href="first.xsd" schematypens="{XSD_NS}"?>'
            f'<?xml-model href="second.sch" schematypens="{SCHEMATRON_NS}"?>'
            "<root/>"
        )
    )
    assert [type(a).__name__ for a in report.associations] == [
        "CatalogAssociation",
        "XmlModelAssociation",
        "XmlModelAssociation",
    ]
    assert [a.ordinal for a in report.associations] == [0, 1, 2]
    assert [c.catalog for c in report.catalogs] == ["cat.xml"]
    assert [m.href for m in report.xml_models] == ["first.xsd", "second.sch"]
    assert report.issues == ()


def test_xml_models_property_filters_in_order():
    catalog = CatalogAssociation(catalog="cat.xml", ordinal=0, ordering_valid=True)
    first = XmlModelAssociation(href="a.xsd", ordinal=1)
    second = XmlModelAssociation(href="b.sch", ordinal=2, selected=True)
    report = AssociationReport(associations=(catalog, first, second))
    assert report.catalogs == (catalog,)
    assert report.xml_models == (first, second)


def test_max_associations_counts_catalogs_and_xml_models(xml_document):
    limits = AssociationLimits(max_associations=1)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document(
                '<?oasis-xml-catalog catalog="cat.xml"?><?xml-model href="s.xsd"?><root/>'
            ),
            limits=limits,
        )
    assert caught.value.budget == "max_associations"
    assert caught.value.configured == 1
    assert caught.value.observed == 2
    assert caught.value.target == "xml-model"
    assert caught.value.ordinal == 1


def test_max_associations_counts_multiple_xml_models(xml_document):
    limits = AssociationLimits(max_associations=2)
    with pytest.raises(AssociationLimitError) as caught:
        discover(
            xml_document(
                '<?xml-model href="a.xsd"?>'
                '<?xml-model href="b.xsd"?>'
                '<?xml-model href="c.xsd"?><root/>'
            ),
            limits=limits,
        )
    assert caught.value.budget == "max_associations"
    assert caught.value.observed == 3
    assert caught.value.target == "xml-model"
    assert caught.value.ordinal == 2


def test_pseudo_content_limit_propagates_from_xml_model(xml_document):
    limits = AssociationLimits(max_pi_content_characters=5)
    with pytest.raises(AssociationLimitError) as caught:
        discover(xml_document('<?xml-model href="s.xsd"?><root/>'), limits=limits)
    assert caught.value.budget == "max_pi_content_characters"
    assert caught.value.target == "xml-model"
    assert caught.value.ordinal == 0


def test_nested_xml_model_is_ignored_not_an_association_or_decision(xml_document):
    report = discover(xml_document('<root><?xml-model href="n.xsd"?></root>'))
    assert report.xml_models == ()
    assert report.decisions == ()
    assert [i.code for i in report.issues] == ["association-out-of-prolog"]
    assert report.issues[0].target == "xml-model"
