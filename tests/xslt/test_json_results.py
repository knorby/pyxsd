"""Native JSON documents from raw XSLT results."""

from __future__ import annotations

import io
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest
from tests.xslt.support import stylesheet

from pyxsd.schemaless import JsonDocument, TypePolicy, from_json
from pyxsd.schemaless.json_values import NativeJsonValue
from pyxsd.xslt import TransformationResult, XsltProcessor
from pyxsd.xslt.results import ResultShapeError
from pyxsd.xslt.serialization import Serializer


def _run(expression: str, *, setup: str = "", **kwargs) -> TransformationResult:
    body = (
        f'<xsl:template name="main">{setup}'
        f"<xsl:sequence select={quoteattr(expression)}/></xsl:template>"
    )
    sheet = XsltProcessor().compile(io.BytesIO(stylesheet(body)))
    return sheet.transform(initial_template="main", delivery="raw", **kwargs)


def test_json_result_selects_raw_entries_without_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_serialization(*args: object, **kwargs: object) -> None:
        pytest.fail("native result conversion serialized or wrote the result")

    monkeypatch.setattr(Serializer, "serialize", refuse_serialization)
    monkeypatch.setattr(Serializer, "write", refuse_serialization)
    main_uri = (tmp_path / "main.json").as_uri()
    secondary_uri = (tmp_path / "secondary.json").as_uri()
    other_uri = (tmp_path / "Secondary.json").as_uri()
    result = _run(
        "map{'value': [1]}",
        setup="""
            <xsl:message>retained</xsl:message>
            <xsl:result-document href="secondary.json" method="json">
                <xsl:sequence select="map{'value': [2]}"/>
            </xsl:result-document>
            <xsl:result-document href="Secondary.json"><other/></xsl:result-document>
        """,
        output_uri=main_uri,
    )
    original_entries = dict(result.secondary)
    original_messages = result.messages

    for uri, source, value in [(None, "<memory>", 1), (secondary_uri, secondary_uri, 2)]:
        first = result.to_json_document(uri=uri)
        second = result.to_json_document(uri=uri)
        assert isinstance(first, JsonDocument)
        assert first is not second
        assert first.source == second.source == source
        assert first.types == TypePolicy.native()
        assert first.report is not second.report
        assert first.is_valid and not first.report.issues
        assert first.to_data() == second.to_data() == {"value": [value]}
        assert not first.pin_type("/value/0", "xs:positiveInteger").issues
        assert first.types != second.types
        assert second.types == TypePolicy.native()

    with pytest.raises(KeyError) as caught:
        result.to_json_document(uri=main_uri)
    assert caught.value.args == (main_uri,)
    with pytest.raises(KeyError):
        result.to_json_document(uri="secondary.json")
    assert result.secondary[secondary_uri] is original_entries[secondary_uri]
    assert result.secondary[other_uri] is original_entries[other_uri]
    assert result.messages is original_messages
    assert [message.text for message in result.messages] == ["retained"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("()", None),
        ("'text'", "text"),
        ("xs:untypedAtomic('text')", "text"),
        ("true()", True),
        ("false()", False),
        ("9007199254740993123456789", 9007199254740993123456789),
        ("xs:unsignedLong(18446744073709551615)", 18446744073709551615),
        (
            "xs:decimal('0.12345678901234567890123456789')",
            Decimal("0.12345678901234567890123456789"),
        ),
        ("xs:decimal('2.00')", Decimal("2.00")),
        ("xs:double('-0.25')", -0.25),
        ("xs:float('1.5')", 1.5),
        ("map{}", {}),
        ("[]", []),
        (
            "map{'missing': (), 'nested': [(), (2), map{'missing': (), 'array': [3, 1]}]}",
            {"missing": None, "nested": [None, 2, {"missing": None, "array": [3, 1]}]},
        ),
    ],
)
def test_json_result_preserves_native_value_and_kind(
    expression: str, expected: NativeJsonValue
) -> None:
    actual = _run(expression).to_json_document().to_data()
    assert type(actual) is type(expected)
    assert actual == expected


@pytest.mark.parametrize(
    ("expression", "offending"),
    [
        ("(1, 2)", "sequence"),
        ("map{'ok': 0, 'bad': (1, 2)}", "sequence"),
        ("[0, (1, 2)]", "sequence"),
        ("map{1: 'value'}", "integer"),
        ("map{xs:anyURI('key'): 'value'}", "anyURI"),
        ("map{xs:token('key'): 'value'}", "token"),
        ("parse-xml('<root/>')", "XdmDocument"),
        ("parse-xml('<root/>')/*", "XdmNode"),
        ("count#1", "XdmFunction"),
        ("xs:date('2026-11-28')", "date"),
        ("xs:dateTime('2026-11-28T00:00:00')", "dateTime"),
        ("xs:time('00:00:00')", "time"),
        ("xs:anyURI('urn:test')", "anyURI"),
        ("QName('urn:test', 'test')", "QName"),
        ("xs:duration('P1D')", "duration"),
        ("xs:hexBinary('FF')", "hexBinary"),
        ("xs:token('not xs:string')", "token"),
        ("xs:double('NaN')", "double"),
        ("xs:double('INF')", "double"),
        ("xs:double('-INF')", "double"),
        ("xs:float('NaN')", "float"),
        ("xs:float('INF')", "float"),
        ("xs:float('-INF')", "float"),
    ],
)
def test_json_result_rejects_the_entire_unsupported_value(expression: str, offending: str) -> None:
    result = _run(expression)
    raw = result.principal
    with pytest.raises(ResultShapeError, match=offending) as caught:
        result.to_json_document()
    assert isinstance(caught.value.__cause__, ValueError)
    assert result.principal is raw


def test_native_input_and_parse_json_keep_their_distinct_numeric_kinds() -> None:
    source = from_json('{"i":9007199254740993,"d":0.1,"items":[null,true]}')

    native_result = _run(".", global_context_item=source.to_xdm())
    parsed_result = _run("""parse-json('{"i":9007199254740993,"d":0.1,"items":[null,true]}')""")

    native = native_result.to_json_document()
    parsed = parsed_result.to_json_document()
    assert native.to_data() == {"i": 9007199254740993, "d": Decimal("0.1"), "items": [None, True]}
    assert type(native.value_at("/i")) is int
    assert type(native.value_at("/d")) is Decimal
    assert parsed.to_data() == {"i": 9007199254740992.0, "d": 0.1, "items": [None, True]}
    assert type(parsed.value_at("/i")) is float
    assert type(parsed.value_at("/d")) is float
