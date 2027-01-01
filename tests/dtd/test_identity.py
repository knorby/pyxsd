from io import StringIO

from pyxsd.dtd.schema import DTDSchema
from pyxsd.locations import ConstraintInfo


def test_ids_and_forward_references_use_the_current_document():
    schema = DTDSchema.compile(
        StringIO(
            "<!ELEMENT root (item+)><!ELEMENT item EMPTY>"
            "<!ATTLIST item id ID #IMPLIED ref IDREF #IMPLIED refs IDREFS #IMPLIED>"
        )
    )
    assert schema.parse(
        StringIO('<root><item ref="x" refs="x y"/><item id="x"/><item id="y"/></root>'),
        root="root",
    ).is_valid
    result = schema.parse(
        StringIO('<root><item id="same"/><item id="same" ref="missing" refs="same x"/></root>'),
        root="root",
    )
    assert [issue.code for issue in result.report.issues] == [
        "dtd-id-duplicate",
        "dtd-idref-unresolved",
        "dtd-idref-unresolved",
    ]
    duplicate, missing, x = result.report.issues
    assert result.locate(missing.location).bound == "missing"
    assert missing.constraint == ConstraintInfo("IDREF", "existing ID", "missing")
    assert missing.location.path[-1].index == 2
    assert missing.related_locations == (
        result.declarations.attributes["item", "ref"].source.location,
    )
    assert duplicate.related_locations[0].path[-1].index == 1
    assert x.constraint == ConstraintInfo("IDREFS", "existing ID", "x")


def test_default_idref_reports_origin_without_an_authored_attribute():
    schema = DTDSchema.compile(StringIO('<!ELEMENT r EMPTY><!ATTLIST r target IDREF "missing">'))
    result = schema.parse(StringIO("<r/>"), root="r")
    (issue,) = result.report.issues
    assert issue.details["dtd_attribute_origin"] == "default"
    assert issue.location.span is None
    assert result.locate(issue.location).status == "missing"
