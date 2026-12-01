"""Regression pins for element reference sites without a usable target.

``catalog/catalog-005b`` validates a document whose ``ref`` names a
declaration the referencing schema cannot supply: the target lives
outside the schema's element list. The reference site reaches the
instance binder with no recorded target, and the value accessors must
take the ordinary unknown-declaration recovery path instead of raising
``AttributeError: 'Element' object has no attribute 'referredElement'``.
"""

import pytest

from pyxsd.binding import ParseModes
from pyxsd.schema import Schema

XSD_NS = "http://www.w3.org/2001/XMLSchema"
TARGET_NS = "urn:target"

UNRESOLVED_REF_SCHEMA = f"""<xs:schema xmlns:xs="{XSD_NS}"
  xmlns:o="urn:absent" elementFormDefault="qualified">
  <xs:complexType name="holder">
    <xs:sequence>
      <xs:element ref="o:item"/>
    </xs:sequence>
    <xs:assert test="true()"/>
  </xs:complexType>
  <xs:element name="root" type="holder"/>
</xs:schema>"""

UNRESOLVED_XSI_TYPE_SCHEMA = f"""<xs:schema xmlns:xs="{XSD_NS}"
  xmlns:o="urn:absent" elementFormDefault="qualified">
  <xs:complexType name="empty"/>
  <xs:complexType name="holder">
    <xs:sequence>
      <xs:element ref="o:item"/>
    </xs:sequence>
  </xs:complexType>
  <xs:element name="root" type="holder"/>
</xs:schema>"""

XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
IMPORTED_NS = "urn:imported"
CONSUMER_NS = "urn:consumer"

MISSING_TYPE_IMPORT_SCHEMA = f"""<xs:schema xmlns:xs="{XSD_NS}"
  xmlns:t="{IMPORTED_NS}" targetNamespace="{IMPORTED_NS}"
  elementFormDefault="qualified">
  <xs:element name="item" type="t:Missing" nillable="true"/>
</xs:schema>"""

UNRESOLVED_TYPE_REF_SCHEMA = f"""<xs:schema xmlns:xs="{XSD_NS}"
  xmlns:a="{IMPORTED_NS}" xmlns:c="{CONSUMER_NS}"
  targetNamespace="{CONSUMER_NS}" elementFormDefault="qualified">
  <xs:import namespace="{IMPORTED_NS}" schemaLocation="imported.xsd"/>
  <xs:complexType name="empty"/>
  <xs:complexType name="holder">
    <xs:sequence>
      <xs:element ref="a:item"/>
    </xs:sequence>
  </xs:complexType>
  <xs:element name="root" type="c:holder"/>
</xs:schema>"""

REPEATED_UNRESOLVED_TYPE_REF_SCHEMA = f"""<xs:schema xmlns:xs="{XSD_NS}"
  xmlns:a="{IMPORTED_NS}" xmlns:c="{CONSUMER_NS}"
  targetNamespace="{CONSUMER_NS}" elementFormDefault="qualified">
  <xs:import namespace="{IMPORTED_NS}" schemaLocation="imported.xsd"/>
  <xs:complexType name="empty"/>
  <xs:complexType name="holder">
    <xs:sequence>
      <xs:element ref="a:item" maxOccurs="2"/>
    </xs:sequence>
  </xs:complexType>
  <xs:element name="root" type="c:holder"/>
</xs:schema>"""

SUBSTITUTION_SCHEMA = f"""<xs:schema xmlns:xs="{XSD_NS}"
  xmlns:t="{TARGET_NS}" targetNamespace="{TARGET_NS}"
  elementFormDefault="qualified">
  <xs:element name="head" type="xs:string" abstract="true"/>
  <xs:element name="member" type="xs:string" substitutionGroup="t:head"/>
  <xs:element name="root">
    <xs:complexType>
      <xs:sequence>
        <xs:element ref="t:head"/>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>"""


def _codes(report, phase: str) -> set[str]:
    return {issue.code for issue in report.for_phase(phase)}


def _parse(tmp_path, schema_string: str, instance_string: str, mode=ParseModes.NAMESPACED):
    schema_path = tmp_path / "schema.xsd"
    instance_path = tmp_path / "instance.xml"
    schema_path.write_text(schema_string, encoding="utf-8")
    instance_path.write_text(instance_string, encoding="utf-8")
    compiled = Schema.compile(schema_path, mode=mode)
    return compiled, compiled.parse(instance_path)


def _compile_unresolved_type_reference(tmp_path):
    (tmp_path / "imported.xsd").write_text(MISSING_TYPE_IMPORT_SCHEMA, encoding="utf-8")
    consumer_path = tmp_path / "consumer.xsd"
    consumer_path.write_text(UNRESOLVED_TYPE_REF_SCHEMA, encoding="utf-8")
    return Schema.compile(consumer_path, mode=ParseModes.NAMESPACED)


def _parse_consumer(
    tmp_path,
    instance_string: str,
    schema_string: str = UNRESOLVED_TYPE_REF_SCHEMA,
):
    (tmp_path / "imported.xsd").write_text(MISSING_TYPE_IMPORT_SCHEMA, encoding="utf-8")
    consumer_path = tmp_path / "consumer.xsd"
    consumer_path.write_text(schema_string, encoding="utf-8")
    compiled = Schema.compile(consumer_path, mode=ParseModes.NAMESPACED)
    instance_path = tmp_path / "instance.xml"
    instance_path.write_text(instance_string, encoding="utf-8")
    return compiled, compiled.parse(instance_path)


class TestUnresolvedReference:
    def test_unresolved_reference_recovers_instead_of_raising(self, tmp_path):
        # The schema phase reports the reference the schema cannot supply;
        # instance binding must then report an unknown type for the
        # occurrence rather than dereference the missing target.
        compiled, document = _parse(
            tmp_path,
            UNRESOLVED_REF_SCHEMA,
            '<root><o:item xmlns:o="urn:absent"/></root>',
        )

        assert "unknown-elementRef" in _codes(compiled.report, "schema")
        assert "unknown-type" in _codes(document.report, "instance")
        assert "abstract-element" not in _codes(document.report, "instance")
        assert document.root is not None

    @pytest.mark.parametrize(
        "mode", [ParseModes.STRICT, ParseModes.NAMESPACED], ids=["legacy", "strict"]
    )
    def test_unresolved_reference_child_is_never_bound(self, tmp_path, mode):
        _, document = _parse(
            tmp_path,
            UNRESOLVED_REF_SCHEMA,
            '<root><o:item xmlns:o="urn:absent">ignored</o:item></root>',
            mode=mode,
        )

        assert not document.root._children_, document.report.errors
        assert document.report.errors

    def test_xsi_type_does_not_bind_an_empty_complex_through_the_reference(self, tmp_path):
        compiled, document = _parse(
            tmp_path,
            UNRESOLVED_XSI_TYPE_SCHEMA,
            f'<root><o:item xmlns:o="urn:absent" xmlns:xsi="{XSI_NS}" xsi:type="empty"/></root>',
        )

        assert "unknown-elementRef" in _codes(compiled.report, "schema")
        assert "unknown-type" in _codes(document.report, "instance")
        assert not document.root._children_, document.report.errors

    def test_xsi_type_does_not_bind_a_nilled_primitive_through_the_reference(self, tmp_path):
        compiled, document = _parse(
            tmp_path,
            UNRESOLVED_XSI_TYPE_SCHEMA,
            f'<root xmlns:xs="{XSD_NS}"><o:item xmlns:o="urn:absent" '
            f'xmlns:xsi="{XSI_NS}" xsi:type="xs:string" xsi:nil="true"/></root>',
        )

        assert "unknown-elementRef" in _codes(compiled.report, "schema")
        assert "unknown-type" in _codes(document.report, "instance")
        assert not document.root._children_, document.report.errors

    def test_unresolved_reference_accessors_take_their_fallbacks(self, tmp_path):
        schema_path = tmp_path / "schema.xsd"
        schema_path.write_text(UNRESOLVED_XSI_TYPE_SCHEMA, encoding="utf-8")
        compiled = Schema.compile(schema_path, mode=ParseModes.NAMESPACED)
        descriptor = next(
            value
            for value in compiled.classes["holder"].__dict__.values()
            if getattr(value, "isElementRef", False)
        )

        assert descriptor.getType() is None
        assert descriptor.getDefault() is None
        assert descriptor.getFixed() is None
        assert descriptor.isNillable() is False
        assert descriptor.getBlock() is None
        assert descriptor.isAbstract() is False


class TestResolvedReferenceWithUnresolvedType:
    """A recorded target declaration whose declared type does not resolve.

    ``xsi:type`` recovery is deliberate for this state -- the override has a
    real declaration to stand in for, and ``is_valid_xsi_type`` accepts a
    ``None`` declared type -- unlike a reference with no target at all.
    """

    def test_xsi_type_recovery_is_preserved(self, tmp_path):
        compiled = _compile_unresolved_type_reference(tmp_path)
        descriptor = compiled.classes["holder"].__dict__["item"]
        assert descriptor._referredElement() is not None
        assert descriptor.getType() is None

        instance_path = tmp_path / "instance.xml"
        instance_path.write_text(
            f'<c:root xmlns:c="{CONSUMER_NS}" xmlns:a="{IMPORTED_NS}" '
            f'xmlns:xsi="{XSI_NS}"><a:item xsi:type="c:empty"/>'
            f'<a:item xsi:type="c:empty"/></c:root>',
            encoding="utf-8",
        )
        document = compiled.parse(instance_path)

        assert "unknown-type" not in _codes(document.report, "instance")
        assert [type(child).__name__ for child in document.root._children_] == ["empty", "empty"]

    def test_primitive_xsi_type_override_stores_the_value(self, tmp_path):
        _, document = _parse_consumer(
            tmp_path,
            f'<c:root xmlns:c="{CONSUMER_NS}" xmlns:a="{IMPORTED_NS}" '
            f'xmlns:xs="{XSD_NS}" xmlns:xsi="{XSI_NS}">'
            f'<a:item xsi:type="xs:string">x</a:item></c:root>',
        )

        assert not document.report.errors
        assert [child._value_ for child in document.root._children_] == [["x"]]
        assert document.root.item._value_ == ["x"]

    def test_repeated_primitive_xsi_type_overrides_aggregate(self, tmp_path):
        _, document = _parse_consumer(
            tmp_path,
            f'<c:root xmlns:c="{CONSUMER_NS}" xmlns:a="{IMPORTED_NS}" '
            f'xmlns:xs="{XSD_NS}" xmlns:xsi="{XSI_NS}">'
            f'<a:item xsi:type="xs:string">a</a:item>'
            f'<a:item xsi:type="xs:string">b</a:item></c:root>',
            REPEATED_UNRESOLVED_TYPE_REF_SCHEMA,
        )

        assert not document.report.errors
        assert [child._value_ for child in document.root._children_] == [["a"], ["b"]]
        assert [child._value_ for child in document.root.item] == [["a"], ["b"]]

    def test_nilled_primitive_xsi_type_override_stores_a_nil_shell(self, tmp_path):
        _, document = _parse_consumer(
            tmp_path,
            f'<c:root xmlns:c="{CONSUMER_NS}" xmlns:a="{IMPORTED_NS}" '
            f'xmlns:xs="{XSD_NS}" xmlns:xsi="{XSI_NS}">'
            f'<a:item xsi:type="xs:string" xsi:nil="true"/></c:root>',
        )

        assert not document.report.errors
        [child] = document.root._children_
        assert child._nil_ is True
        assert child._value_ is None

    def test_nilled_complex_xsi_type_override_binds_a_nil_shell(self, tmp_path):
        _, document = _parse_consumer(
            tmp_path,
            f'<c:root xmlns:c="{CONSUMER_NS}" xmlns:a="{IMPORTED_NS}" '
            f'xmlns:xsi="{XSI_NS}">'
            f'<a:item xsi:type="c:empty" xsi:nil="true"/></c:root>',
        )

        assert not document.report.errors
        [child] = document.root._children_
        assert child._nil_ is True

    def test_no_override_still_reports_unknown_type(self, tmp_path):
        _, document = _parse_consumer(
            tmp_path,
            f'<c:root xmlns:c="{CONSUMER_NS}" xmlns:a="{IMPORTED_NS}"><a:item>x</a:item></c:root>',
        )

        assert "unknown-type" in _codes(document.report, "instance")
        assert not document.root._children_, document.report.errors


class TestResolvedSubstitutionReferences:
    def test_selected_member_binds_through_the_head_reference(self, tmp_path):
        compiled, document = _parse(
            tmp_path,
            SUBSTITUTION_SCHEMA,
            f'<t:root xmlns:t="{TARGET_NS}"><t:member>ok</t:member></t:root>',
        )

        assert not compiled.report.errors
        assert not document.report.errors
        assert [child._value_ for child in document.root._children_] == [["ok"]]

    def test_abstract_head_is_reported_through_its_reference(self, tmp_path):
        compiled, document = _parse(
            tmp_path,
            SUBSTITUTION_SCHEMA,
            f'<t:root xmlns:t="{TARGET_NS}"><t:head>bad</t:head></t:root>',
        )

        assert not compiled.report.errors
        assert "abstract-element" in _codes(document.report, "instance")

    def test_nonmatching_member_is_reported(self, tmp_path):
        compiled, document = _parse(
            tmp_path,
            SUBSTITUTION_SCHEMA,
            f'<t:root xmlns:t="{TARGET_NS}"><t:stranger>bad</t:stranger></t:root>',
        )

        assert not compiled.report.errors
        assert document.report.errors
        assert "abstract-element" not in _codes(document.report, "instance")
