from io import BytesIO, StringIO

import pytest

from pyxsd import ValidationError
from pyxsd.dtd.errors import DTDIncompleteError, DTDInputError
from pyxsd.dtd.schema import DTDSchema
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy, XmlTreeLimitError


def test_root_is_required_without_doctype():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY>"))
    with pytest.raises(DTDInputError):
        schema.parse(StringIO("<root/>"))


def test_explicit_root_must_agree_with_doctype():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY>"))
    with pytest.raises(DTDInputError):
        schema.parse(StringIO("<!DOCTYPE root><root/>"), root="wrong")


def test_actual_root_mismatch_is_invalidity():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY><!ELEMENT other EMPTY>"))
    result = schema.parse(StringIO("<other/>"), root="root")
    assert not result.is_valid
    assert result.report.issues[0].code == "dtd-root-mismatch"


def test_invalid_grammar_is_rejected_before_instance_is_read():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY><!ELEMENT root ANY>"))
    with pytest.raises(ValidationError):
        schema.parse("no-such-instance.xml", root="root")


def test_nonreentrant_instance_parse():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY>"))

    class ReentrantStream(StringIO):
        def read(self, size=-1):
            schema.parse(StringIO("<root/>"), root="root")

    with pytest.raises(RuntimeError, match="already"):
        schema.parse(ReentrantStream("<root/>"), root="root")
    assert schema.parse(StringIO("<root/>"), root="root").is_valid


def test_direct_external_subset_identity(tmp_path):
    grammar = tmp_path / "selected.dtd"
    grammar.write_text("<!ELEMENT root EMPTY>")
    schema = DTDSchema.compile(grammar)
    instance = tmp_path / "instance.xml"
    instance.write_text('<!DOCTYPE root SYSTEM "selected.dtd"><root/>')
    assert schema.parse(instance).is_valid


def test_external_subset_mapping_and_explicit_override(tmp_path):
    grammar = tmp_path / "selected.dtd"
    grammar.write_text("<!ELEMENT root EMPTY>")
    schema = DTDSchema.compile(grammar)
    instance = tmp_path / "instance.xml"
    instance.write_text('<!DOCTYPE root PUBLIC "-//Test//DTD Test//EN" "absent.dtd"><root/>')

    class Resolver:
        def resolve_system(self, system, *, public_id=None):
            assert system == (tmp_path / "absent.dtd").as_uri()
            assert public_id == "-//Test//DTD Test//EN"
            return grammar.as_uri()

        def resolve_public(self, public_id):
            pytest.fail("expected both identifiers in the system lookup")

    with pytest.raises(DTDInputError, match="external subset"):
        schema.parse(instance)
    assert schema.parse(instance, uri_resolver=Resolver()).is_valid
    overridden = schema.parse(instance, allow_external_subset_override=True)
    assert overridden.is_valid
    assert overridden.mode == "application-selected"
    assert overridden.doctype.system_id == "absent.dtd"
    assert overridden.doctype.public_id == "-//Test//DTD Test//EN"
    assert overridden.report.metadata["dtd_external_subset_override"] is True
    assert [dependency.canonical_uri for dependency in overridden.declarations.dependencies] == [
        grammar.as_uri()
    ]


def test_reuse_rejects_changed_external_subset(tmp_path):
    grammar = tmp_path / "selected.dtd"
    grammar.write_text("<!ELEMENT root EMPTY>")
    schema = DTDSchema.compile(grammar)
    grammar.write_text("<!ELEMENT root ANY>")
    with pytest.raises(DTDIncompleteError, match="changed"):
        schema.parse(StringIO("<root/>"), root="root")


def test_internal_parameter_entity_may_share_the_external_subset_identifier(tmp_path):
    grammar = tmp_path / "selected.dtd"
    grammar.write_text("<!ELEMENT root EMPTY>")
    schema = DTDSchema.compile(grammar)
    instance = tmp_path / "instance.xml"
    instance.write_text(
        '<!DOCTYPE root SYSTEM "selected.dtd" ['
        '<!ENTITY % same SYSTEM "selected.dtd">%same;]><root/>'
    )
    result = schema.parse(instance)
    assert [edge.reference.role for edge in result.declarations.dependencies] == [
        "parameter",
        "external-subset",
    ]
    assert any(issue.code == "dtd-duplicate-element" for issue in result.report.issues)


@pytest.mark.parametrize(
    ("xml", "code"),
    [
        ("<root><b/><a/></root>", "dtd-element-content"),
        ("<root>text<a/><b/></root>", "dtd-element-content"),
        ("<root><a> </a><b/></root>", "dtd-element-content"),
        ("<root><a/><missing/></root>", "dtd-undeclared-element"),
    ],
)
def test_instance_assessment_checks_content_and_element_names(xml, code):
    schema = DTDSchema.compile(
        BytesIO(b"<!ELEMENT root (a,b)><!ELEMENT a EMPTY><!ELEMENT b EMPTY>")
    )
    result = schema.parse(StringIO(xml), root="root")
    assert code in {issue.code for issue in result.report.issues}
    assert schema.parse(StringIO("<root>\n<a/> <b/>\n</root>"), root="root").is_valid


def test_legacy_relative_id_in_unnamed_stream_requires_override():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY>"))
    xml = '<!DOCTYPE root SYSTEM "missing.dtd"><root/>'
    with pytest.raises(DTDInputError):
        schema.parse(StringIO(xml))
    assert schema.parse(StringIO(xml), allow_external_subset_override=True).is_valid


def test_policy_reads_the_instance_and_only_the_verified_subset(tmp_path):
    grammar = tmp_path / "selected.dtd"
    grammar.write_text("<!ELEMENT root EMPTY>")
    schema = DTDSchema.compile(grammar)
    xml = tmp_path / "source.xml"
    reads = []

    class Policy:
        def read(self, source, *, purpose, base):
            reads.append((source, purpose))
            if source == str(xml) and purpose == "instance":
                return ResourceData(source, b'<!DOCTYPE root SYSTEM "never-read.dtd"><root/>')
            if source == str(grammar) and purpose == "schema":
                return ResourceData(source, grammar.read_bytes())
            pytest.fail(f"Unexpected resource read: {source!r}")

    policy = Policy()
    with pytest.raises(DTDInputError):
        schema.parse(xml, resource_policy=policy)
    assert reads == [(str(xml), "instance")]
    assert schema.parse(xml, resource_policy=policy, allow_external_subset_override=True).is_valid
    assert reads[1:] == [(str(xml), "instance"), (str(grammar), "schema")]


@pytest.mark.parametrize(
    ("xml", "policy", "message"),
    [
        ("<!DOCTYPE root><root/>", XmlParserPolicy.strict(), "DOCTYPE"),
        ("<root/>", XmlParserPolicy.strict(), "DTD processing"),
        ("<root/>", XmlParserPolicy.protected(), "external references"),
        (
            '<!DOCTYPE root [<!ENTITY e "value">]><root/>',
            XmlParserPolicy.protected(),
            "entity declarations",
        ),
    ],
)
def test_parser_policy_denials_are_enforced(xml, policy, message):
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root EMPTY>"))
    with pytest.raises(ResourcePolicyError, match=message):
        schema.parse(StringIO(xml), root="root", xml_policy=policy)


@pytest.mark.parametrize("limit", ["max_bytes", "max_depth", "max_elements"])
def test_instance_xml_limits(limit):
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root (a)><!ELEMENT a EMPTY>"))
    with pytest.raises(XmlTreeLimitError, match=limit):
        schema.parse(StringIO("<root><a/></root>"), root="root", xml_limits=XmlLimits(**{limit: 1}))


def test_changed_parameter_entity_closure_is_rejected(tmp_path):
    grammar = tmp_path / "selected.dtd"
    entity = tmp_path / "external.dtd"
    grammar.write_text('<!ENTITY % ext SYSTEM "external.dtd">%ext;')
    entity.write_text("<!ELEMENT root EMPTY>")
    schema = DTDSchema.compile(grammar)
    entity.write_text("<!ELEMENT root ANY>")
    with pytest.raises(DTDIncompleteError, match="closure changed"):
        schema.parse(StringIO("<root/>"), root="root")


def test_invalid_internal_content_model_reports_the_grammar_error():
    schema = DTDSchema.compile(BytesIO(b"<!ELEMENT root ANY>"))
    result = schema.parse(StringIO("<!DOCTYPE root [<!ELEMENT a (b|b)>]><root><a/></root>"))
    assert not result.is_valid
    assert all(issue.phase == "schema" for issue in result.report.issues)


def test_unavailable_external_entity_gives_no_verdict():
    schema = DTDSchema.compile(
        BytesIO(b'<!ELEMENT root (#PCDATA)><!ENTITY external SYSTEM "absent.txt">')
    )
    with pytest.raises(DTDIncompleteError):
        schema.parse(StringIO("<root>&external;</root>"), root="root")
