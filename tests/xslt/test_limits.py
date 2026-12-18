"""Cumulative limits at the public transformation and result boundaries."""

from __future__ import annotations

import io
from threading import Barrier, Event

import pytest
from tests.xslt import support
from tests.xslt.limits_support import assert_exhausted, compile_body
from tests.xslt.support import stylesheet

from pyxsd.exceptions import PyXSDError
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm import XdmMap
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy
from pyxsd.xslt import XsltProcessor
from pyxsd.xslt.errors import XsltDynamicError, XsltSerializationError
from pyxsd.xslt.results import delivered_entries
from pyxsd.xslt.runtime.frames import ExecutionBudget, ExecutionLimits
from pyxsd.xslt.serialization import Serializer


def test_resource_bytes_count_xml_and_shared_text_json_octets(tmp_path):
    document = tmp_path / "input.xml"
    document.write_bytes(b"<a/>")
    text = tmp_path / "input.json"
    text.write_bytes(b"[]")
    compiled = compile_body(
        f"""<xsl:sequence select="name(doc('{document.as_uri()}')/*),
             array:size(json-doc('{text.as_uri()}')), unparsed-text('{text.as_uri()}')"
             xmlns:array="http://www.w3.org/2005/xpath-functions/array"/>"""
    )
    assert (
        len(
            compiled.transform(
                delivery="raw", limits=ExecutionLimits(max_resource_bytes=6)
            ).principal
        )
        == 3
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(delivery="raw", limits=ExecutionLimits(max_resource_bytes=5))
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", 5, 6)


def test_node_budget_stops_before_the_rest_of_a_raw_result_is_constructed(monkeypatch):
    compiled = compile_body(
        '<xsl:for-each select="1 to 10000">'
        '<xsl:if test=". eq 8"><xsl:sequence select="error()"/></xsl:if><item/>'
        "</xsl:for-each>"
    )
    serialized = []
    serialize = Serializer.serialize

    def record_serialization(*args, **kwargs):
        serialized.append(True)
        return serialize(*args, **kwargs)

    monkeypatch.setattr(Serializer, "serialize", record_serialization)
    for delivery in ("raw", "stylesheet"):
        with pytest.raises(XsltDynamicError) as caught:
            compiled.transform(delivery=delivery, limits=ExecutionLimits(max_output_nodes=3))
        assert_exhausted(caught.value, "output", "max_output_nodes", 3, 4)
        assert not serialized
    assert compile_body("<item/>").transform().principal_entry.serialized
    assert serialized == [True]


@pytest.mark.parametrize("delivery", ["raw", "document", "stylesheet"])
def test_node_budget_counts_raw_identity_and_pre_normalization_text(delivery):
    compiled = compile_body(
        '<xsl:variable name="item" as="element()"><item attr="value"><child/></item></xsl:variable>'
        '<xsl:sequence select="$item, $item, $item/child"/>'
        "<xsl:text>first</xsl:text><xsl:text>second</xsl:text>"
    )
    assert (
        len(
            compiled.transform(
                delivery=delivery, limits=ExecutionLimits(max_output_nodes=5)
            ).principal
        )
        == 5
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(delivery=delivery, limits=ExecutionLimits(max_output_nodes=4))
    assert_exhausted(caught.value, "output", "max_output_nodes", 4, 5)


TEXT = '<xsl:output method="text" encoding="UTF-8"/>'
URI = "urn:test:output"


def test_write_stops_at_the_remaining_encoded_byte_budget():
    compiled = compile_body("<xsl:text>\u00e9\u00e9\u00e9</xsl:text>", output=TEXT)
    result = compiled.transform(
        delivery="raw", output_uri=URI, limits=ExecutionLimits(max_output_bytes=3)
    )
    destination = io.BytesIO()
    assert result.serialize() == "\u00e9\u00e9\u00e9"
    with pytest.raises(XsltDynamicError) as caught:
        result.write(destination)
    assert_exhausted(caught.value, "output byte", "max_output_bytes", 3, 6)
    assert destination.getvalue() == "\u00e9\u00e9\u00e9".encode()[:3]


def test_repeated_writes_share_the_ledger_and_charge_overridden_encoding():
    result = compile_body("<xsl:text>ab</xsl:text>", output=TEXT).transform(
        delivery="raw", output_uri=URI, limits=ExecutionLimits(max_output_bytes=6)
    )
    first, second, third = (io.BytesIO() for _ in range(3))
    result.write(first)
    result.write(second, parameters={"encoding": "UTF-16"})
    assert first.getvalue() == b"ab"
    assert second.getvalue() == b"a\x00b\x00"
    with pytest.raises(XsltDynamicError) as caught:
        result.write(third)
    assert_exhausted(caught.value, "output byte", "max_output_bytes", 6, 8)
    assert third.getvalue() == b""


def test_stylesheet_delivery_and_later_write_share_one_budget():
    result = compile_body("<xsl:text>abc</xsl:text>", output=TEXT).transform(
        output_uri=URI, limits=ExecutionLimits(max_output_bytes=5)
    )
    destination = io.BytesIO()
    with pytest.raises(XsltDynamicError) as caught:
        result.write(destination)
    assert_exhausted(caught.value, "output byte", "max_output_bytes", 5, 6)
    assert destination.getvalue() == b"ab"


def test_stylesheet_delivery_encodes_in_chunks():
    # A later encoding error must not hide exhaustion during an earlier chunk.
    compiled = compile_body(
        "<xsl:value-of select=\"string-join((1 to 100000) ! 'a', '') || '&#233;'\"/>",
        output='<xsl:output method="text" encoding="US-ASCII"/>',
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(limits=ExecutionLimits(max_output_bytes=1))
    error = caught.value
    assert error.code == "PYXSD-XSLT-001"
    assert "max_output_bytes=1" in error.args[0]
    assert error.catchable is False


def test_all_limits_can_be_disabled():
    result = compile_body("<out><item/></out>").transform(
        output_uri=URI,
        limits=ExecutionLimits(
            max_frames=None,
            max_steps=None,
            max_documents=None,
            max_output_nodes=None,
            max_output_bytes=None,
            max_resource_bytes=None,
        ),
    )
    destination = io.BytesIO()
    result.write(destination)
    result.write(destination)
    assert destination.getvalue().count(b"<item/>") == 2


def test_nested_encoding_and_explicit_write_share_the_effective_encoding():
    child = stylesheet(
        f'{TEXT}<xsl:template name="xsl:initial-template">ab</xsl:template>'
    ).decode()
    options = XdmMap.from_mapping(
        {
            "stylesheet-text": child,
            "delivery-format": "serialized",
            "serialization-params": XdmMap.from_mapping({"encoding": "UTF-16"}),
        }
    )
    compiled = compile_body(
        '<xsl:param name="options"/><xsl:sequence select="transform($options)?output"/>',
        output=TEXT,
    )
    result = compiled.transform(
        delivery="raw",
        output_uri=URI,
        template_parameters={"options": options},
        limits=ExecutionLimits(max_output_bytes=5),
    )
    destination = io.BytesIO()
    with pytest.raises(XsltDynamicError) as caught:
        result.write(destination)
    assert_exhausted(caught.value, "output byte", "max_output_bytes", 5, 6)
    assert destination.getvalue() == b"a"


@pytest.mark.parametrize(
    ("field", "label", "cap", "amount"),
    [("max_documents", "document", 1, 2), ("max_resource_bytes", "resource byte", 7, 8)],
)
def test_parent_and_child_document_reads_share_budget(tmp_path, field, label, cap, amount):
    local = tmp_path / "input.xml"
    local.write_bytes(b"<a/>")
    expr = f"name(doc('{local.as_uri()}')/*)"
    child = stylesheet(
        f'<xsl:template name="xsl:initial-template"><xsl:sequence select="{expr}"/></xsl:template>'
    ).decode()
    options = XdmMap.from_mapping({"stylesheet-text": child, "delivery-format": "raw"})
    outer = compile_body(
        f'<xsl:param name="options"/><xsl:sequence select="{expr}, transform($options)?output"/>'
    )
    compiled = XsltProcessor().compile(io.BytesIO(child.encode()))
    limits = ExecutionLimits(**{field: cap})
    assert len(compiled.transform(delivery="raw", limits=limits).principal) == 1
    with pytest.raises(XsltDynamicError) as caught:
        outer.transform(delivery="raw", template_parameters={"options": options}, limits=limits)
    assert_exhausted(caught.value, label, field, cap, amount)


def test_parent_and_child_output_nodes_share_budget():
    expression = "if (exists(transform($options)?output)) then 'yes' else 'no'"
    compiled = compile_body(f'<xsl:param name="options"/><a/><xsl:sequence select="{expression}"/>')
    child = stylesheet('<xsl:template name="xsl:initial-template"><b/></xsl:template>').decode()
    options = XdmMap.from_mapping({"stylesheet-text": child, "delivery-format": "raw"})
    assert (
        len(
            compiled.transform(
                delivery="raw",
                template_parameters={"options": options},
                limits=ExecutionLimits(max_output_nodes=2),
            ).principal
        )
        == 2
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(
            delivery="raw",
            template_parameters={"options": options},
            limits=ExecutionLimits(max_output_nodes=1),
        )
    assert_exhausted(caught.value, "output", "max_output_nodes", 1, 2)


@pytest.mark.parametrize(("field", "label"), [("max_steps", "step"), ("max_frames", "frame")])
def test_parent_and_child_scheduler_share_budget(field, label):
    child = stylesheet(
        '<xsl:template name="xsl:initial-template"><xsl:sequence select="1"/></xsl:template>'
    )
    options = XdmMap.from_mapping({"stylesheet-text": child.decode(), "delivery-format": "raw"})
    outer = compile_body(
        '<xsl:param name="options"/><xsl:sequence select="transform($options)?output"/>'
    )
    # The child fits this limit on its own, but its scheduler runs inside
    # another invocation that has already consumed steps and holds a frame.
    cap = {"max_steps": 4, "max_frames": 2}[field]
    limits = ExecutionLimits(**{field: cap})
    assert (
        len(
            XsltProcessor()
            .compile(io.BytesIO(child))
            .transform(delivery="raw", limits=limits)
            .principal
        )
        == 1
    )
    with pytest.raises(XsltDynamicError) as caught:
        outer.transform(delivery="raw", template_parameters={"options": options}, limits=limits)
    assert_exhausted(caught.value, label, field, cap, cap + 1)


def test_secondary_construction_stops_before_a_later_instruction():
    compiled = compile_body(
        '<xsl:result-document href="urn:test:secondary">'
        '<xsl:for-each select="1 to 10000">'
        '<xsl:if test=". eq 8"><xsl:sequence select="error()"/></xsl:if><item/>'
        "</xsl:for-each></xsl:result-document>"
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(delivery="raw", limits=ExecutionLimits(max_output_nodes=3))
    assert_exhausted(caught.value, "output", "max_output_nodes", 3, 4)


def test_caught_temporary_output_contributes_no_nodes():
    compiled = compile_body(
        '<xsl:try><discard/><discard/><xsl:sequence select="error()"/>'
        "<xsl:catch><delivered/></xsl:catch></xsl:try>"
    )
    assert (
        len(
            compiled.transform(delivery="raw", limits=ExecutionLimits(max_output_nodes=1)).principal
        )
        == 1
    )


def test_initial_source_reads_share_budget_with_doc(tmp_path):
    source = tmp_path / "initial.xml"
    source.write_bytes(b"<a/>")
    second = tmp_path / "second.xml"
    second.write_bytes(b"<b/>")
    compiled = XsltProcessor().compile(
        io.BytesIO(
            stylesheet(
                f'<xsl:template match="/"><xsl:sequence select="name(doc(\'{second.as_uri()}\')/*)"/>'
                "</xsl:template>"
            )
        )
    )
    assert (
        len(compiled.transform(source, limits=ExecutionLimits(max_resource_bytes=8)).principal) == 1
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(source, limits=ExecutionLimits(max_resource_bytes=7))
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", 7, 8)


def test_located_nested_stylesheet_and_its_include_share_budget(tmp_path):
    module = tmp_path / "child.xsl"
    body = stylesheet('<xsl:include href="include.xsl"/>')
    module.write_bytes(body)
    included = stylesheet('<xsl:template name="xsl:initial-template">ab</xsl:template>')
    (tmp_path / "include.xsl").write_bytes(included)
    compiled = compile_body(
        '<xsl:param name="options"/><xsl:sequence select="transform($options)?output"/>'
    )
    options = XdmMap.from_mapping(
        {"stylesheet-location": module.as_uri(), "delivery-format": "raw", "cache": False}
    )
    size = len(body) + len(included)
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(
            delivery="raw",
            template_parameters={"options": options},
            limits=ExecutionLimits(max_resource_bytes=size - 1),
        )
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", size - 1, size)
    assert (
        len(
            compiled.transform(
                delivery="raw",
                template_parameters={"options": options},
                limits=ExecutionLimits(max_resource_bytes=size),
            ).principal
        )
        == 1
    )


def test_policy_payload_is_charged_before_xml_parsing():
    class Policy:
        def read(self, source, *, base, purpose):
            if purpose == "schema":
                return ResourceData("<memory>", source.read())
            return ResourceData(source, b"not XML")

    compiled = XsltProcessor(resource_policy=Policy()).compile(
        io.BytesIO(
            stylesheet(
                '<xsl:template name="xsl:initial-template">'
                "<xsl:sequence select=\"doc('urn:test:xml')\"/>"
                "</xsl:template>"
            )
        )
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(limits=ExecutionLimits(max_resource_bytes=1))
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", 1, 7)


def test_path_retains_only_the_allowed_prefix_when_a_write_exhausts(tmp_path):
    result = compile_body("<xsl:text>abc</xsl:text>", output=TEXT).transform(
        delivery="raw", output_uri=URI, limits=ExecutionLimits(max_output_bytes=2)
    )
    path = tmp_path / "output.txt"
    with pytest.raises(XsltDynamicError) as caught:
        result.write(path)
    assert_exhausted(caught.value, "output byte", "max_output_bytes", 2, 3)
    assert path.read_bytes() == b"ab"


def test_parallel_writes_spend_only_one_remaining_budget():
    result = compile_body("<xsl:text>abc</xsl:text>", output=TEXT).transform(
        delivery="raw", output_uri=URI, limits=ExecutionLimits(max_output_bytes=3)
    )
    barrier = Barrier(2, timeout=30)

    def write(index):
        destination = io.BytesIO()
        barrier.wait()
        try:
            result.write(destination)
        except XsltDynamicError as error:
            assert_exhausted(error, "output byte", "max_output_bytes", 3, 6)
        return destination.getvalue()

    assert sorted(support.run_workers(barrier, write, timeout=30)) == [b"", b"abc"]


def test_parallel_write_synchronization_is_bounded():
    barrier = Barrier(2)
    release = Event()

    def stalled(index):
        barrier.wait()
        release.wait()

    try:
        with pytest.raises(AssertionError, match=r"timed out waiting for worker 0, worker 1"):
            support.run_workers(barrier, stalled, timeout=0.25)
    finally:
        release.set()


def test_byte_budget_does_not_replace_an_encoding_error_that_occurs_first():
    compiled = compile_body(
        "<xsl:text>\u00e9</xsl:text>", output='<xsl:output method="text" encoding="US-ASCII"/>'
    )
    with pytest.raises(XsltSerializationError) as caught:
        compiled.transform(limits=ExecutionLimits(max_output_bytes=16))
    assert caught.value.code == "SERE0008"


def test_serialized_result_view_can_still_serialize_raw_and_override_serialized():
    compiled = compile_body("<out/>")
    raw = compiled.transform(delivery="raw")
    assert delivered_entries(raw, delivery="serialized") == [("output", (raw.serialize(),))]
    default = compiled.transform()
    params = {"method": "text"}
    assert delivered_entries(default, delivery="serialized", principal_parameters=params) == [
        ("output", ("",))
    ]


def test_source_octets_are_not_charged_for_parsed_input():
    from pyxsd.xdm.nodes import XdmDocument

    compiled = XsltProcessor().compile(
        io.BytesIO(stylesheet('<xsl:template match="/"><out/></xsl:template>'))
    )
    limits = ExecutionLimits(max_resource_bytes=1)
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(b"<input/>", limits=limits)
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", 1, 8)
    parsed = XdmDocument.parse(b"<input/>")
    assert compiled.transform(parsed, limits=limits).principal_tree.root_element.local_name == "out"


def test_disabled_resource_counter_is_inert():
    budget = ExecutionBudget(ExecutionLimits(max_resource_bytes=None))
    budget.charge_resource_bytes(10**100)
    assert budget.resource_bytes == 0


def test_lax_validation_charges_the_original_source_octets():
    compiled = XsltProcessor(validation="lax").compile(
        io.BytesIO(stylesheet('<xsl:template match="/"><out/></xsl:template>'))
    )
    source = b"<a/>"
    assert (
        compiled.transform(
            source, limits=ExecutionLimits(max_resource_bytes=4)
        ).principal_tree.root_element.local_name
        == "out"
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(source, limits=ExecutionLimits(max_resource_bytes=3))
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", 3, 4)


def test_located_nested_stylesheet_charges_its_policy_payload(tmp_path):
    child = stylesheet('<xsl:template name="xsl:initial-template">ab</xsl:template>')
    source = stylesheet(
        '<xsl:template name="xsl:initial-template"><xsl:param name="options"/>'
        '<xsl:sequence select="transform($options)?output"/></xsl:template>'
    )

    class Policy:
        def read(self, target, *, base, purpose):
            return (
                ResourceData("<memory>", target.read())
                if hasattr(target, "read")
                else ResourceData(target, child)
            )

    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    options = XdmMap.from_mapping(
        {
            "stylesheet-location": (tmp_path / "virtual.xsl").as_uri(),
            "delivery-format": "raw",
            "cache": False,
        }
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(
            delivery="raw",
            template_parameters={"options": options},
            limits=ExecutionLimits(max_resource_bytes=1),
        )
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", 1, len(child))


def test_built_in_templates_admit_text_nodes_during_application():
    compiled = XsltProcessor().compile(io.BytesIO(stylesheet("")))
    source = b"<a>first<b/>second</a>"
    limits = ExecutionLimits(max_output_nodes=2)
    result = compiled.transform(source, delivery="raw", limits=limits)
    assert [node.string_value for node in result.principal] == ["first", "second"]
    with_sentinel = XsltProcessor().compile(
        io.BytesIO(
            stylesheet(
                '<xsl:template match="sentinel"><xsl:sequence select="error()"/></xsl:template>'
            )
        )
    )
    source = b"<a>first<b/>second<sentinel/></a>"
    with pytest.raises(XsltDynamicError) as sentinel:
        with_sentinel.transform(source, delivery="raw", limits=limits)
    assert sentinel.value.code == "FOER0000"
    with pytest.raises(XsltDynamicError) as caught:
        with_sentinel.transform(source, delivery="raw", limits=ExecutionLimits(max_output_nodes=1))
    assert_exhausted(caught.value, "output", "max_output_nodes", 1, 2)


def test_perform_sort_admits_nodes_at_the_cap_without_double_charging():
    compiled = compile_body(
        "<xsl:perform-sort><xsl:sort select='name()'/><a/><b/></xsl:perform-sort>"
    )
    result = compiled.transform(delivery="raw", limits=ExecutionLimits(max_output_nodes=2))
    assert [node.name for node in result.principal] == ["a", "b"]


def test_perform_sort_admission_stops_before_a_later_instruction():
    compiled = compile_body(
        "<xsl:perform-sort><xsl:sort select='name()'/><a/><b/></xsl:perform-sort>"
        '<xsl:sequence select="error()"/>'
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(delivery="raw", limits=ExecutionLimits(max_output_nodes=1))
    assert_exhausted(caught.value, "output", "max_output_nodes", 1, 2)


def _next_match_deep_copy(after=""):
    return XsltProcessor().compile(
        io.BytesIO(
            stylesheet(
                '<xsl:template match="/"><xsl:apply-templates select="a" mode="m"/>'
                "</xsl:template>"
                f'<xsl:template match="a" mode="m"><xsl:next-match/>{after}</xsl:template>'
                '<xsl:mode name="m" on-no-match="deep-copy"/>'
            )
        )
    )


def test_no_match_next_match_admits_copied_nodes_at_the_cap():
    compiled = _next_match_deep_copy()
    result = compiled.transform(
        b"<a><b/></a>", delivery="raw", limits=ExecutionLimits(max_output_nodes=2)
    )
    (copied,) = result.principal
    assert copied.name == "a"
    assert [child.name for child in copied.children] == ["b"]


def test_no_match_next_match_admission_stops_before_a_later_instruction():
    compiled = _next_match_deep_copy('<xsl:sequence select="error()"/>')
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(
            b"<a><b/></a>", delivery="raw", limits=ExecutionLimits(max_output_nodes=1)
        )
    assert_exhausted(caught.value, "output", "max_output_nodes", 1, 2)


def test_output_walk_deduplicates_owned_attributes_and_excludes_namespaces():
    compiled = XsltProcessor().compile(
        io.BytesIO(
            stylesheet(
                '<xsl:template match="/">'
                '<xsl:sequence select="/*, /*/@a, /*/namespace::*"/>'
                "</xsl:template>"
            )
        )
    )
    source = b'<out xmlns:t="urn:test" a="value"/>'
    result = compiled.transform(source, delivery="raw", limits=ExecutionLimits(max_output_nodes=2))
    assert [node.kind.value for node in result.principal] == [
        "element",
        "attribute",
        "namespace",
        "namespace",
    ]
    assert result.principal[0].attributes[0] is result.principal[1]
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(source, delivery="raw", limits=ExecutionLimits(max_output_nodes=1))
    assert_exhausted(caught.value, "output", "max_output_nodes", 1, 2)


def test_stateful_encoding_preserves_one_shot_bytes_and_prefixes():
    text = "\u65e5" * 9000
    compiled = compile_body(
        f"<xsl:text>{text}</xsl:text>",
        output='<xsl:output method="text" encoding="ISO-2022-JP"/>',
    )
    expected = text.encode("iso2022_jp")
    limit = 9000
    small = compiled.transform(
        delivery="raw", output_uri=URI, limits=ExecutionLimits(max_output_bytes=limit)
    )
    prefix = io.BytesIO()
    with pytest.raises(XsltDynamicError) as caught:
        small.write(prefix)
    assert caught.value.code == "PYXSD-XSLT-001"
    assert prefix.getvalue() == expected[:limit]
    for cap in (len(expected), None):
        complete = io.BytesIO()
        compiled.transform(
            delivery="raw", output_uri=URI, limits=ExecutionLimits(max_output_bytes=cap)
        ).write(complete)
        assert complete.getvalue() == expected


XSD_NS = "http://www.w3.org/2001/XMLSchema"
SCHEMA_NS = "urn:test:nested-schema"


def _schema_import_sheet(location: str) -> str:
    return stylesheet(
        f'<xsl:import-schema namespace="{SCHEMA_NS}" schema-location="{location}"/>'
        '<xsl:template name="xsl:initial-template"><out/></xsl:template>'
    ).decode("utf-8")


def test_nested_imported_schema_closure_reports_cumulative_budget(tmp_path):
    root_content = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="{SCHEMA_NS}">'
        '<xs:include schemaLocation="part.xsd"/>'
        '<xs:element name="root" type="xs:string"/>'
        "</xs:schema>"
    ).encode()
    part_content = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="{SCHEMA_NS}">'
        '<xs:complexType name="Part"><xs:sequence/></xs:complexType>'
        "</xs:schema>"
    ).encode()
    root = tmp_path / "root.xsd"
    root.write_bytes(root_content)
    (tmp_path / "part.xsd").write_bytes(part_content)
    total = len(root_content) + len(part_content)
    options = XdmMap.from_mapping(
        {
            "stylesheet-text": _schema_import_sheet(root.as_uri()),
            "delivery-format": "raw",
        }
    )
    compiled = compile_body(
        '<xsl:param name="options"/><xsl:sequence select="transform($options)?output"/>'
    )

    assert (
        len(
            compiled.transform(
                delivery="raw",
                template_parameters={"options": options},
                limits=ExecutionLimits(max_resource_bytes=total),
            ).principal
        )
        == 1
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(
            delivery="raw",
            template_parameters={"options": options},
            limits=ExecutionLimits(max_resource_bytes=total - 1),
        )
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", total - 1, total)


def test_policy_schema_payloads_are_charged_once_not_twice():
    from urllib.parse import urljoin

    root_url = "https://schemas.test/limits/root.xsd"
    part_url = "https://schemas.test/limits/part.xsd"
    root_content = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="{SCHEMA_NS}">'
        '<xs:include schemaLocation="part.xsd"/>'
        '<xs:element name="root" type="xs:string"/>'
        "</xs:schema>"
    ).encode()
    part_content = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="{SCHEMA_NS}">'
        '<xs:complexType name="Part"><xs:sequence/></xs:complexType>'
        "</xs:schema>"
    ).encode()
    documents = {root_url: root_content, part_url: part_content}

    class Policy:
        def read(self, source, *, base, purpose):
            if not isinstance(source, str):
                content = source.read()
                return ResourceData("<memory>", content)
            key = urljoin(base, source) if base is not None else source
            return ResourceData(key, documents[key])

    total = len(root_content) + len(part_content)
    options = XdmMap.from_mapping(
        {
            "stylesheet-text": _schema_import_sheet(root_url),
            "delivery-format": "raw",
        }
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(
        io.BytesIO(
            stylesheet(
                '<xsl:template name="xsl:initial-template"><xsl:param name="options"/>'
                '<xsl:sequence select="transform($options)?output"/></xsl:template>'
            )
        )
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(
            delivery="raw",
            template_parameters={"options": options},
            limits=ExecutionLimits(max_resource_bytes=total - 1),
        )
    assert_exhausted(caught.value, "resource byte", "max_resource_bytes", total - 1, total)
    assert (
        len(
            compiled.transform(
                delivery="raw",
                template_parameters={"options": options},
                limits=ExecutionLimits(max_resource_bytes=total),
            ).principal
        )
        == 1
    )


# ---------------------------------------------------------------------------
# XML parser policy and limits on initial and runtime source documents


def _limited_initial_stylesheet() -> bytes:
    return stylesheet('<xsl:template match="/"><xsl:value-of select="name(/*)"/></xsl:template>')


def _limited_doc_stylesheet(uri: str) -> bytes:
    return stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:value-of select=\"name(doc('{uri}')/*)\"/>"
        "</xsl:template>"
    )


def _limit_cases(stylesheet_bytes: bytes) -> dict[str, tuple[int, bytes, bytes]]:
    return {
        "max_bytes": (
            len(stylesheet_bytes),
            b"<a/>" + b" " * (len(stylesheet_bytes) - 4),
            b"<a/>" + b" " * (len(stylesheet_bytes) - 3),
        ),
        "max_depth": (3, b"<a><b><c/></b></a>", b"<a><b><c><d/></c></b></a>"),
        "max_elements": (3, b"<a><b/><c/></a>", b"<a><b/><c/><d/></a>"),
    }


@pytest.mark.parametrize("field", ["max_bytes", "max_depth", "max_elements"])
def test_initial_source_honors_processor_xml_limits(field):
    source = _limited_initial_stylesheet()
    limit, exact, over = _limit_cases(source)[field]
    compiled = XsltProcessor(xml_limits=XmlLimits(**{field: limit})).compile(io.BytesIO(source))

    assert compiled.transform(exact).principal_tree.string_value == "a"
    with pytest.raises(ResourcePolicyError, match=f"{field}={limit}"):
        compiled.transform(over)


@pytest.mark.parametrize("field", ["max_bytes", "max_depth", "max_elements"])
def test_runtime_doc_honors_processor_xml_limits(tmp_path, field):
    path = tmp_path / "input.xml"
    source = _limited_doc_stylesheet(path.as_uri())
    limit, exact, over = _limit_cases(source)[field]
    compiled = XsltProcessor(xml_limits=XmlLimits(**{field: limit})).compile(io.BytesIO(source))

    path.write_bytes(exact)
    assert compiled.transform().principal_tree.string_value == "a"
    path.write_bytes(over)
    with pytest.raises(ResourcePolicyError, match=f"{field}={limit}"):
        compiled.transform()


@pytest.mark.parametrize(
    "content",
    [
        b"<!DOCTYPE a><a/>",
        b'<!DOCTYPE a [<!ENTITY e "x">]><a>&e;</a>',
    ],
)
def test_initial_source_honors_strict_parser_policy(content):
    compiled = XsltProcessor(xml_policy=XmlParserPolicy.strict()).compile(
        io.BytesIO(_limited_initial_stylesheet())
    )
    with pytest.raises(ResourcePolicyError, match="DOCTYPE declarations are forbidden"):
        compiled.transform(content)
    assert compiled.transform(b"<a/>").principal_tree.string_value == "a"


@pytest.mark.parametrize(
    "content",
    [
        b"<!DOCTYPE a><a/>",
        b'<!DOCTYPE a [<!ENTITY e "x">]><a>&e;</a>',
    ],
)
def test_runtime_doc_honors_strict_parser_policy(tmp_path, content):
    path = tmp_path / "input.xml"
    path.write_bytes(content)
    compiled = XsltProcessor(xml_policy=XmlParserPolicy.strict()).compile(
        io.BytesIO(_limited_doc_stylesheet(path.as_uri()))
    )
    with pytest.raises(ResourcePolicyError, match="DOCTYPE declarations are forbidden"):
        compiled.transform()
    path.write_bytes(b"<a/>")
    assert compiled.transform().principal_tree.string_value == "a"


def test_runtime_malformed_document_mapping_survives_parser_configuration(tmp_path):
    path = tmp_path / "bad.xml"
    path.write_bytes(b"<a>")
    compiled = XsltProcessor(
        xml_policy=XmlParserPolicy.strict(),
        xml_limits=XmlLimits(max_bytes=10_000),
    ).compile(io.BytesIO(_limited_doc_stylesheet(path.as_uri())))

    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FODC0002"
    assert isinstance(caught.value.cause, PyXSDError)
    assert not isinstance(caught.value.cause, ResourcePolicyError)


def test_initial_malformed_document_mapping_survives_parser_configuration():
    compiled = XsltProcessor(
        xml_policy=XmlParserPolicy.strict(),
        xml_limits=XmlLimits(max_bytes=10_000),
    ).compile(io.BytesIO(_limited_initial_stylesheet()))

    with pytest.raises(PyXSDError, match="malformed XML") as caught:
        compiled.transform(b"<a>")
    assert type(caught.value) is PyXSDError


def _typed_source_stylesheet() -> bytes:
    return stylesheet(
        "<xsl:import-schema>"
        f'<xs:schema xmlns:xs="{XSD_NS}">'
        '<xs:element name="root" type="xs:string"/>'
        "</xs:schema>"
        "</xsl:import-schema>"
        '<xsl:template match="/"><xsl:value-of select="string(/)"/></xsl:template>'
    )


@pytest.mark.parametrize("validation", ["strict", "lax"])
def test_typed_capture_charges_the_original_source_once(validation):
    compiled = XsltProcessor(
        xml_limits=XmlLimits(max_bytes=1_000_000, max_depth=10, max_elements=100)
    ).compile(io.BytesIO(_typed_source_stylesheet()))
    source = b"<root>value</root>"

    result = compiled.transform(
        source,
        validation=validation,
        limits=ExecutionLimits(max_resource_bytes=len(source)),
    )
    assert result.principal_tree.string_value == "value"
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(
            source,
            validation=validation,
            limits=ExecutionLimits(max_resource_bytes=len(source) - 1),
        )
    assert_exhausted(
        caught.value, "resource byte", "max_resource_bytes", len(source) - 1, len(source)
    )
