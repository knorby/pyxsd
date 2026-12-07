"""Explicit projection of native TOML into XML through the shared mapper."""

import math
import sys
import tomllib
from datetime import date, datetime, timedelta, timezone

import pytest

from pyxsd.locations import DataLocation
from pyxsd.schemaless import (
    MappingRule,
    NodeMapping,
    ScalarAdapter,
    ScalarTypeError,
    SchemalessDocument,
    SchemalessElement,
    TomlDocument,
    TypePolicy,
    XmlMapping,
    XmlMappingError,
    from_json,
    from_toml,
    from_toml_data,
    text,
)
from pyxsd.xdm import XdmAtomic

XSD_NS = "http://www.w3.org/2001/XMLSchema"
_WIDE = timezone(timedelta(hours=23, minutes=59))


def _texts(xml):
    """Map each root child's name to its exact character data."""
    return {child._name_: child.text_value() for child in xml.root.children}


def _same_float(left, right):
    """Float equality that keeps NaN equal and respects the sign of zero."""
    return (math.isnan(left) and math.isnan(right)) or (
        left == right and math.copysign(1.0, left) == math.copysign(1.0, right)
    )


def test_toml_xml_mapping_uses_xsd_scalar_lexical_forms():
    doc = from_toml("published = 1979-05-27T07:32:00Z\nvalue = inf\nenabled = true")
    xml = doc.to_xml(XmlMapping.elements("config"))
    text = xml.to_string()
    assert "<published>1979-05-27T07:32:00Z</published>" in text
    assert "<value>INF</value>" in text
    assert "<enabled>true</enabled>" in text


def test_element_first_projection_is_a_fresh_document_in_table_order():
    doc = from_toml('title = "pyxsd"\ncount = 2\nnested = {x = 1}\n')
    xml = doc.to_xml(XmlMapping.elements("root"))

    assert isinstance(xml, SchemalessDocument)
    assert not isinstance(xml, TomlDocument)
    assert xml.source is None and xml.source_index is None and xml.schema is None
    assert xml.report_current and not xml.root.revision.dirty
    assert xml.report.diagnostics_complete is True and xml.is_valid
    assert xml.report.issues == []
    assert (
        xml.to_string()
        == "<root><title>pyxsd</title><count>2</count><nested><x>1</x></nested></root>"
    )
    assert [child._name_ for child in xml.root.children] == ["title", "count", "nested"]
    assert xml.to_xdm().root_element.local_name == "root"
    # The writer sorts root keys; the projection follows table order and changes neither.
    assert doc.to_toml() == 'count = 2\nnested = {x = 1}\ntitle = "pyxsd"\n'


def test_toml_compact_mapping_projects_scalar_properties_as_attributes():
    doc = from_toml(
        "id = 7\nat = 1979-05-27T07:32:00+05:30\nratio = 2.5\nok = true\nn = inf\n"
        "lines = [1]\ntable = {x = 2}\n"
    )
    mapping = XmlMapping.compact(
        "order",
        rules={
            "/id": MappingRule(kind="element"),
            "/lines": MappingRule(array="wrapped", item_name="line"),
        },
    )
    xml = doc.to_xml(mapping)

    assert mapping.default == "compact"
    # The lexical writer sorts attributes by name, exactly as it does for JSON.
    assert xml.to_string() == (
        '<order at="1979-05-27T07:32:00+05:30" n="INF" ok="true" ratio="2.5">'
        '<id>7</id><lines><line>1</line></lines><table x="2"/></order>'
    )
    assert xml.root.attribute_lexical("at") == "1979-05-27T07:32:00+05:30"
    assert xml.root.attribute_value("ratio") == "2.5"
    assert xml.is_valid


def test_toml_rules_address_keys_and_members_through_escaped_pointers():
    doc = from_toml('"a/b" = 1\n"~x" = 2\nouter = {"a/b" = [3, {"c~1d" = 4}]}\n')
    mapping = XmlMapping.elements(
        "root",
        rules={
            "/a~1b": MappingRule(name="ab"),
            "/~0x": MappingRule(name="tx"),
            "/outer/a~1b": MappingRule(name="list"),
            "/outer/a~1b/0": MappingRule(name="first"),
            "/outer/a~1b/1/c~01d": MappingRule(kind="attribute", name="cd"),
            "/absent": MappingRule(name="never"),
        },
    )
    xml = doc.to_xml(mapping)

    assert xml.to_string() == (
        '<root><ab>1</ab><tx>2</tx><outer><list><first>3</first><item cd="4"/></list></outer></root>'
    )
    assert xml.is_valid
    assert doc.value_at("/outer/a~1b/1/c~01d") == 4


def test_toml_arrays_inline_tables_headers_and_dotted_keys_nest_without_flattening():
    doc = from_toml(
        "point = {x = 1, y = [2, 3]}\n"
        "[[points]]\nx = 1\n"
        "[[points]]\nx = 2\n"
        '[grid]\nrows = [[1, 2], [3]]\nmixed = [1, "two", true, 1979-05-27]\n'
        "deep = {a = {b = {c = [{}]}}}\n"
    )
    xml = doc.to_xml(XmlMapping.elements("root"))

    assert xml.to_string() == (
        "<root>"
        "<point><x>1</x><y><item>2</item><item>3</item></y></point>"
        "<points><item><x>1</x></item><item><x>2</x></item></points>"
        "<grid>"
        "<rows><item><item>1</item><item>2</item></item><item><item>3</item></item></rows>"
        "<mixed><item>1</item><item>two</item><item>true</item><item>1979-05-27</item></mixed>"
        "<deep><a><b><c><item/></c></b></a></deep>"
        "</grid>"
        "</root>"
    )
    assert xml.is_valid

    dotted = from_toml('server.host = "example"\nserver.ports = [80]\n')
    assert dotted.to_xml(XmlMapping.elements("root")).to_string() == (
        "<root><server><host>example</host><ports><item>80</item></ports></server></root>"
    )


def test_toml_array_order_and_inlining_rules_stay_shared():
    rules = {
        "": MappingRule(order=("flat", "other")),
        "/flat": MappingRule(kind="none"),
        "/flat/marker": MappingRule(kind="attribute"),
        "/other": MappingRule(kind="none", item_name="row"),
        "/numbers": MappingRule(array="unwrapped"),
        "/numbers/1": MappingRule(name="second"),
    }
    doc = from_toml("left = 1\nflat = {first = 2, marker = 3}\nother = [4, 5]\nnumbers = [6, 7]\n")
    xml = doc.to_xml(XmlMapping("r", rules=rules))

    assert xml.to_string() == (
        '<r marker="3"><first>2</first><row>4</row><row>5</row>'
        "<left>1</left><numbers>6</numbers><second>7</second></r>"
    )
    assert xml.is_valid


@pytest.mark.parametrize(
    ("source", "code", "kind", "pointer", "path"),
    [
        ("", "empty-object", "object", "", "/root[1]"),
        ("e = {}", "empty-object", "object", "/e", "/root[1]/e[1]"),
        ("n = []", "empty-array", "array", "/n", "/root[1]/n[1]"),
        (
            "outer = {a = {}, b = []}",
            "empty-object",
            "object",
            "/outer/a",
            "/root[1]/outer[1]/a[1]",
        ),
        ("outer = {a = {}, b = []}", "empty-array", "array", "/outer/b", "/root[1]/outer[1]/b[1]"),
    ],
)
def test_toml_empty_containers_warn_with_both_addresses(source, code, kind, pointer, path):
    xml = from_toml(source).to_xml(XmlMapping.elements("root"))

    assert xml.is_valid
    issue = next(issue for issue in xml.report.issues if issue.code == code)
    assert issue.location == DataLocation("<memory>", pointer)
    assert issue.location_precision == "exact"
    assert issue.details == {"json_pointer": pointer, "xml_path": path, "json_kind": kind}
    assert issue.message == (
        f"an empty TOML {kind} has no XML children, so the container kind is not recoverable"
    )


def test_an_empty_root_table_projects_one_empty_element_with_one_warning():
    xml = from_toml("").to_xml(XmlMapping.elements("root"))

    assert xml.to_string() == "<root/>"
    assert (xml.report.error_count, xml.report.warning_count) == (0, 1)
    assert xml.report.issues[0].code == "empty-object"


@pytest.mark.parametrize("key", ["bad name", "", "{urn:x}id", "~x", "1st"])
def test_toml_keys_are_local_xml_names_and_are_never_sanitized(key):
    doc = TomlDocument({key: 1}, source="config.toml")
    pointer = "/" + key.replace("~", "~0").replace("/", "~1")

    with pytest.raises(XmlMappingError) as caught:
        doc.to_xml(XmlMapping.elements("root"))

    issue = caught.value.report.issues[0]
    assert issue.code == "invalid-xml-name"
    assert issue.location == DataLocation("config.toml", pointer)
    assert issue.details == {"json_pointer": pointer, "xml_path": f"/root[1]/{key}[1]"}


def test_toml_rule_names_and_namespaces_are_validated_at_the_toml_pointer():
    mapping = XmlMapping.elements("root", rules={"/a": MappingRule(name="bad name")})
    with pytest.raises(XmlMappingError) as caught:
        from_toml("a = 1").to_xml(mapping)
    assert caught.value.report.issues[0].code == "invalid-xml-name"
    assert caught.value.report.issues[0].details == {
        "json_pointer": "/a",
        "xml_path": "/root[1]/bad name[1]",
    }

    mapping = XmlMapping.elements("root", rules={"/a": MappingRule(namespace="urn: x")})
    with pytest.raises(XmlMappingError) as caught:
        from_toml("a = 1").to_xml(mapping)
    issue = caught.value.report.issues[0]
    assert issue.code == "invalid-xml-name"
    assert issue.location == DataLocation("<memory>", "/a")
    assert issue.details == {"json_pointer": "/a", "xml_path": "/root[1]/{urn: x}a[1]"}


def test_toml_expanded_names_project_with_generated_prefixes():
    mapping = XmlMapping.elements(
        "{urn:example}order", rules={"/id": MappingRule(name="{urn:x}id")}
    )
    xml = from_toml("id = 1").to_xml(mapping)

    assert xml.root._name_ == "{urn:example}order"
    assert xml.root.children[0]._name_ == "{urn:x}id"
    assert 'xmlns:ns0="urn:example"' in xml.to_string()
    assert 'xmlns:ns1="urn:x"' in xml.to_string()
    assert xml.is_valid


@pytest.mark.parametrize(
    ("source", "character"),
    [
        ('s = "a\\u0000b"', "U+0000"),
        ('s = "a\\u0001b"', "U+0001"),
        ('s = "a\\ufffeb"', "U+FFFE"),
    ],
)
@pytest.mark.parametrize("kind", ["element", "attribute"])
def test_toml_strings_with_xml_illegal_characters_are_fatal(source, character, kind):
    rule = {} if kind == "element" else {"kind": "attribute"}
    path = "/root[1]/s[1]" if kind == "element" else "/root[1]/@s"
    mapping = XmlMapping.elements("root", rules={"/s": MappingRule(**rule)})
    # The same value from TOML text and from host data fails identically.
    named = TomlDocument(tomllib.loads(source), source="config.toml")
    assert from_toml(source).to_data() == named.to_data()

    for doc in (from_toml(source), named):
        with pytest.raises(XmlMappingError) as caught:
            doc.to_xml(mapping)

        issue = caught.value.report.issues[0]
        assert issue.code == "invalid-xml-text"
        assert issue.location == DataLocation(doc.source, "/s")
        assert issue.details == {"json_pointer": "/s", "xml_path": path, "character": character}
        assert issue.message == (
            f"the TOML string at pointer '/s' contains {character}, which XML 1.0 cannot represent"
        )


def test_toml_rule_type_output_is_checked_for_xml_characters():
    dirty = ScalarAdapter(str, lambda value: "a\x00b")
    doc = from_toml('s = "clean"')

    with pytest.raises(XmlMappingError) as caught:
        doc.to_xml(XmlMapping.elements("root", rules={"/s": MappingRule(type=dirty)}))

    issue = caught.value.report.issues[0]
    assert issue.code == "invalid-xml-text"
    assert issue.details == {
        "json_pointer": "/s",
        "xml_path": "/root[1]/s[1]",
        "character": "U+0000",
    }
    assert issue.message == (
        "the TOML string at pointer '/s' contains U+0000, which XML 1.0 cannot represent"
    )
    clean = XmlMapping.elements("root", rules={"/s": MappingRule(type=ScalarAdapter(str, str))})
    assert doc.to_xml(clean).to_string() == "<root><s>clean</s></root>"


def test_toml_strings_keep_their_characters_and_are_escaped_only_when_written():
    value = "tab\there\nnew\rreté😀"
    doc = from_toml('s = "tab\\there\\nnew\\rret\\u00e9\\U0001F600"\nempty = ""')
    xml = doc.to_xml(XmlMapping.elements("root"))

    assert doc.value_at("/s") == value
    assert xml.root.children[0].text_value() == value
    assert xml.root.children[1].text_value() == ""
    assert "tab\there\nnew&#13;reté😀" in xml.to_string()
    assert "<empty></empty>" in xml.to_string()
    assert xml.is_valid


def test_toml_strings_are_character_data_not_quoted_toml():
    xml = from_toml("s = 'a<b&c>\"d\"'\n").to_xml(XmlMapping.elements("root"))

    assert xml.root.children[0].text_value() == 'a<b&c>"d"'
    assert xml.to_string() == '<root><s>a&lt;b&amp;c&gt;"d"</s></root>'


@pytest.mark.parametrize(
    ("token", "lexical"),
    [
        ("1.0", "1.0"),
        ("0.5", "0.5"),
        ("-0.0", "-0.0"),
        ("1e300", "1e+300"),
        ("1e-7", "1e-07"),
        ("3.0e+20", "3e+20"),
        ("6.626e-34", "6.626e-34"),
        ("0", "0"),
        ("-17", "-17"),
        ("0xDEAD_beef", "3735928559"),
        ("0o755", "493"),
        ("0b1101", "13"),
        ("1_000", "1000"),
        ("9223372036854775807", "9223372036854775807"),
        ("-9223372036854775808", "-9223372036854775808"),
        ("true", "true"),
        ("false", "false"),
    ],
)
def test_toml_numbers_and_booleans_use_xsd_lexical_text(token, lexical):
    doc = from_toml(f"value = {token}")
    native, toml_text = doc.value_at("/value"), doc.to_toml()

    element = doc.to_xml(XmlMapping.elements("config"))
    attribute = doc.to_xml(XmlMapping.compact("config"))

    assert element.to_string() == f"<config><value>{lexical}</value></config>"
    assert element.root.children[0].scalar_value() == lexical
    assert attribute.to_string() == f'<config value="{lexical}"/>'
    assert attribute.root.children == ()
    # The projection never rewrites the native value or its TOML spelling.
    assert doc.value_at("/value") == native
    assert type(doc.value_at("/value")) is type(native)
    assert doc.to_toml() == toml_text


@pytest.mark.parametrize(
    ("token", "lexical", "toml_spelling"),
    [
        ("nan", "NaN", "nan"),
        ("inf", "INF", "inf"),
        ("+inf", "INF", "inf"),
        ("-inf", "-INF", "-inf"),
    ],
)
def test_toml_nonfinite_floats_use_xsd_spellings_in_elements_and_attributes(
    token, lexical, toml_spelling
):
    doc = from_toml(f"value = {token}")
    element = doc.to_xml(XmlMapping.elements("config"))
    attribute = doc.to_xml(XmlMapping.compact("config"))

    assert element.to_string() == f"<config><value>{lexical}</value></config>"
    assert element.root.children[0].scalar_value() == lexical
    assert attribute.to_string() == f'<config value="{lexical}"/>'
    # XML uses the XSD spelling, never the TOML output spelling.
    assert toml_spelling not in element.to_string()
    # The projection never rewrites the native value or its TOML spelling.
    assert _same_float(doc.value_at("/value"), float(token))
    assert doc.to_toml() == f"value = {toml_spelling}\n"


@pytest.mark.parametrize(
    ("key", "lexical"),
    [
        ("local", "1979-05-27T07:32:00"),
        ("local_fraction", "1979-05-27T07:32:00.500000"),
        ("day", "1979-05-27"),
        ("clock", "07:32:00"),
        ("clock_fraction", "07:32:00.123456"),
        ("utc", "1979-05-27T07:32:00Z"),
        ("east", "1979-05-27T07:32:00+05:30"),
        ("west", "1979-05-27T07:32:00-08:00"),
        ("plus_limit", "1979-05-27T07:32:00+14:00"),
        ("minus_limit", "1979-05-27T07:32:00-14:00"),
    ],
)
def test_toml_temporal_values_keep_their_offset_presence(key, lexical):
    doc = from_toml(
        "local = 1979-05-27T07:32:00\nlocal_fraction = 1979-05-27T07:32:00.500000\n"
        "day = 1979-05-27\nclock = 07:32:00\nclock_fraction = 07:32:00.123456\n"
        "utc = 1979-05-27T07:32:00Z\neast = 1979-05-27T07:32:00+05:30\n"
        "west = 1979-05-27T07:32:00-08:00\nplus_limit = 1979-05-27T07:32:00+14:00\n"
        "minus_limit = 1979-05-27T07:32:00-14:00\n"
    )
    toml_text = doc.to_toml()
    element = doc.to_xml(XmlMapping.elements("root"))
    attribute = doc.to_xml(XmlMapping.compact("root"))

    assert len(_texts(element)) == 10
    assert _texts(element)[key] == lexical
    assert attribute.root.attribute_lexical(key) == lexical
    assert attribute.root.children == ()
    assert doc.to_toml() == toml_text


def test_toml_local_temporal_values_never_acquire_an_offset():
    doc = from_toml("at = 1979-05-27T07:32:00\nday = 1979-05-27\nclock = 07:32:00\n")
    xml = doc.to_xml(XmlMapping.elements("root"))

    assert (
        xml.to_string()
        == "<root><at>1979-05-27T07:32:00</at><day>1979-05-27</day><clock>07:32:00</clock></root>"
    )
    data = doc.to_data()
    assert data["at"].utcoffset() is None and data["clock"].utcoffset() is None
    assert data["day"] == date(1979, 5, 27)
    # Each lexical form is exactly the native value's own ISO 8601 spelling.
    for native, lexical in zip(data.values(), _texts(xml).values(), strict=True):
        assert lexical == native.isoformat()


@pytest.mark.parametrize(
    ("offset", "lexical"),
    [
        ("+23:59", "1979-05-26T07:33:00Z"),
        ("-23:59", "1979-05-28T07:31:00Z"),
        ("+14:01", "1979-05-26T17:31:00Z"),
        ("-14:01", "1979-05-27T21:33:00Z"),
        ("+14:00", "1979-05-27T07:32:00+14:00"),
        ("+05:30", "1979-05-27T07:32:00+05:30"),
        ("Z", "1979-05-27T07:32:00Z"),
    ],
)
def test_only_offsets_beyond_the_xsd_range_normalize_in_xml_views(offset, lexical):
    doc = from_toml(f"at = 1979-05-27T07:32:00{offset}\n")
    native = datetime.fromisoformat(f"1979-05-27T07:32:00{offset}")
    toml_text = doc.to_toml()
    host = from_toml_data({"at": native})
    assert host.to_data() == doc.to_data()

    # Native storage and the TOML writer keep the original offset.
    assert doc.value_at("/at") == native
    assert toml_text == f"at = 1979-05-27T07:32:00{offset}\n"

    # The XML element, attribute, and a typed rule agree with XDM, for parsed
    # and for host-supplied values alike.
    for document in (doc, host):
        assert _texts(document.to_xml(XmlMapping.elements("root")))["at"] == lexical
        assert document.to_xml(XmlMapping.compact("root")).root.attribute_lexical("at") == lexical
        typed = document.to_xml(XmlMapping("root", rules={"/at": MappingRule(type="xs:dateTime")}))
        assert _texts(typed)["at"] == lexical
        [item] = document.to_xdm()[0].get(XdmAtomic.string("at"))
        assert str(item.value) == lexical

    # Projecting changes nothing about the document.
    assert doc.to_data() == {"at": native}
    assert doc.value_at("/at").utcoffset() == native.utcoffset()
    assert doc.to_toml() == toml_text


def test_a_wide_offset_keeps_native_and_toml_values_and_normalizes_only_derived_views():
    doc = from_toml("at = 1979-05-27T07:32:00+23:59\n")
    value = datetime(1979, 5, 27, 7, 32, tzinfo=_WIDE)
    offset = timedelta(hours=23, minutes=59)

    # Native storage and the writer keep the original offset.
    data = doc.to_data()
    assert data["at"] == value and data["at"].utcoffset() == offset
    assert doc.value_at("/at") == value and doc.value_at("/at").utcoffset() == offset
    assert doc.to_toml() == "at = 1979-05-27T07:32:00+23:59\n"

    # XML and XDM carry the same instant, normalized because XSD stops at ±14:00.
    xml = doc.to_xml(XmlMapping.elements("root"))
    assert _texts(xml)["at"] == "1979-05-26T07:33:00Z"
    [item] = doc.to_xdm()[0].get(XdmAtomic.string("at"))
    assert item.type_name == f"{{{XSD_NS}}}dateTime"
    assert str(item.value) == "1979-05-26T07:33:00Z"
    assert item.value.to_datetime() == value
    assert item.value.to_datetime().utcoffset() == timedelta(0)

    # The derived normalization is not written back: the source still owns +23:59.
    assert doc.to_data() == {"at": value}
    assert doc.to_toml() == "at = 1979-05-27T07:32:00+23:59\n"


def test_toml_rule_types_format_through_scalar_adapters_with_toml_lexical_text():
    doc = from_toml(
        'number = "0007"\nat = 1979-05-27 07:32:00.5+05:30\nwide = 1979-05-27T07:32:00+23:59\n'
        'price = 3\nlabel = 1979-05-27\nclock = 07:32:00\nvalue = inf\npadded = "0042"\n'
    )
    rules = {
        "/number": MappingRule(kind="attribute", type="xs:integer"),
        "/at": MappingRule(type="xs:dateTime"),
        "/wide": MappingRule(type="xs:dateTime"),
        "/price": MappingRule(type="xs:decimal"),
        "/label": MappingRule(type="xs:string"),
        "/clock": MappingRule(type=ScalarAdapter(str, lambda value: f"[{value}]")),
        "/value": MappingRule(type="xs:string"),
        # The typed hook parses the TOML text before the adapter formats it.
        "/padded": MappingRule(type=ScalarAdapter(int, lambda value: f"[{value}]")),
    }
    # A document policy never decides XML text; this rejected pin stays installed.
    assert doc.pin_type("/price", "xs:boolean").has_errors
    data, toml_text = doc.to_data(), doc.to_toml()
    xml = doc.to_xml(XmlMapping("r", rules=rules))

    assert xml.to_string() == (
        '<r number="7"><at>1979-05-27T07:32:00.500000+05:30</at><wide>1979-05-26T07:33:00Z</wide>'
        "<price>3</price><label>1979-05-27</label><clock>[07:32:00]</clock><value>INF</value>"
        "<padded>[42]</padded></r>"
    )
    assert xml.root.attribute_lexical("number") == "7"
    assert dict(xml.root.revision.types.pins) == {}
    assert (doc.to_data(), doc.to_toml()) == (data, toml_text)


@pytest.mark.parametrize(
    ("rule", "source"),
    [
        ({"type": "xs:integer"}, 'n = "no"'),
        ({"type": "xs:date"}, "n = 3"),
        ({"type": "xs:integer"}, "n = 1979-05-27"),
        ({"type": "xs:integer"}, "n = 07:32:00"),
        ({"type": "xs:dateTime"}, "n = 1979-05-27"),
        ({"type": "xs:does-not-exist"}, "n = 1"),
    ],
)
def test_a_toml_value_that_rejects_its_rule_type_reports_the_exact_occurrence(rule, source):
    with pytest.raises(XmlMappingError) as caught:
        from_toml(source).to_xml(XmlMapping("r", rules={"/n": MappingRule(**rule)}))

    issue = caught.value.report.issues[0]
    assert issue.code == "invalid-mapping-type"
    assert issue.location == DataLocation("<memory>", "/n")
    assert issue.details == {"json_pointer": "/n", "xml_path": "/r[1]/n[1]"}
    assert issue.message == "the rule could not format the scalar"


def test_a_rejected_toml_rule_type_names_the_toml_value_as_its_cause():
    doc = TomlDocument({"n": 3}, source="config.toml")
    mapping = XmlMapping("r", rules={"/n": MappingRule(type="xs:date")})

    with pytest.raises(XmlMappingError) as caught:
        doc.to_xml(mapping)

    cause = caught.value.__context__
    assert type(cause) is ScalarTypeError
    assert cause.location == DataLocation("config.toml", "/n")
    assert str(cause).startswith(
        "the TOML value at pointer '/n' is not valid for the selected scalar type: "
    )


@pytest.mark.parametrize(
    ("rules", "source", "code", "pointer", "path"),
    [
        (
            {
                "/a": MappingRule(kind="attribute"),
                "/b": MappingRule(kind="attribute", name="{}a"),
            },
            "a = 1\nb = 2",
            "duplicate-attribute",
            "/b",
            "/r[1]/@a",
        ),
        (
            {"/a": MappingRule(kind="text"), "/b": MappingRule(kind="text")},
            'a = "x"\nb = "y"',
            "ambiguous-text",
            "/b",
            "/r[1]/text()",
        ),
        (
            {"/t": MappingRule(kind="attribute")},
            "t = {x = 1}",
            "invalid-mapping-rule",
            "/t",
            "/r[1]/@t",
        ),
        (
            {"/n": MappingRule(kind="attribute")},
            "n = [1]",
            "invalid-mapping-rule",
            "/n",
            "/r[1]/@n",
        ),
        ({"/a": MappingRule(order=("x",))}, "a = 1", "invalid-mapping-rule", "/a", "/r[1]/a[1]"),
        (
            {"/n": MappingRule(array="unwrapped")},
            "n = {x = 1}",
            "invalid-mapping-rule",
            "/n",
            "/r[1]/n[1]",
        ),
    ],
)
def test_shared_rule_diagnostics_keep_exact_toml_pointers(rules, source, code, pointer, path):
    with pytest.raises(XmlMappingError) as caught:
        from_toml(source).to_xml(XmlMapping("r", rules=rules))

    issue = caught.value.report.issues[0]
    assert issue.code == code
    assert issue.location == DataLocation("<memory>", pointer)
    assert issue.details == {"json_pointer": pointer, "xml_path": path}


def test_toml_text_rules_use_xsd_lexical_text_in_mixed_content():
    rules = {
        "/lead": MappingRule(kind="text"),
        "/at": MappingRule(kind="attribute"),
        "/last": MappingRule(kind="text"),
    }
    doc = from_toml('lead = "pre"\nat = 1979-05-27T07:32:00\nx = 1\nlast = "post"\n')
    xml = doc.to_xml(XmlMapping("r", rules=rules))

    assert xml.root.text_value() == "pre"
    assert xml.to_string() == '<r at="1979-05-27T07:32:00">pre<x>1</x>post</r>'


def test_toml_projection_warnings_name_toml_values():
    doc = from_toml('"a/b" = 1\n')
    xml = doc.to_xml(XmlMapping("r", rules={"/a~1b": MappingRule(kind="none")}))

    assert xml.to_string() == "<r/>"
    assert xml.is_valid
    issue = xml.report.issues[0]
    assert issue.code == "unmapped-scalar"
    assert issue.location == DataLocation("<memory>", "/a~1b")
    assert issue.details == {"json_pointer": "/a~1b", "xml_path": "/r[1]"}
    assert issue.message == "the TOML scalar has no XML node"

    xml = from_toml("a = 1\nb = 2\n").to_xml(
        XmlMapping("r", rules={"/a": MappingRule(name="x"), "/b": MappingRule(name="x")})
    )
    issue = xml.report.issues[0]
    assert issue.code == "repeated-element-name"
    assert issue.details == {"json_pointer": "/b", "xml_path": "/r[1]/x[2]"}
    assert issue.message == "distinct TOML members project to sibling elements with the same name"


def test_node_mapping_adds_mixins_and_descriptor_pins_to_a_toml_projection():
    class ItemView:
        __slots__ = ()

        number = text(type="xs:integer")

        def label(self):
            return "item"

    class AtView:
        __slots__ = ()

        at = text(type="xs:dateTime")

    nodes = NodeMapping()
    nodes.register(ItemView, path="/root/items/item")
    nodes.register(AtView, path="/root/at")
    doc = from_toml("items = [1, 2]\nat = '1979-05-27T07:32:00'\n")
    xml = doc.to_xml(XmlMapping.elements("root"), node_mapping=nodes)

    wrapper = xml.root.children[0]
    assert all(isinstance(item, ItemView) for item in wrapper.children)
    assert type(wrapper.children[0]) is type(wrapper.children[1])
    assert [item.number for item in wrapper.children] == [1, 2]
    assert wrapper.children[0].scalar_value() == 1
    assert wrapper.children[0].label() == "item"
    assert xml.root.children[1].at.to_datetime() == datetime(1979, 5, 27, 7, 32)
    assert set(xml.root.revision.types.pins) == {"/root/items/item", "/root/at"}
    assert xml.root.revision.types.pins["/root/items/item"] is TypePolicy.resolve("xs:integer")
    assert xml.root.revision.types.pins["/root/at"] is TypePolicy.resolve("xs:dateTime")
    assert doc.to_data() == {"items": [1, 2], "at": "1979-05-27T07:32:00"}


def test_an_empty_node_mapping_leaves_a_toml_projection_unprojected():
    xml = from_toml("a = 1\n").to_xml(XmlMapping.elements("root"), node_mapping=NodeMapping())

    assert type(xml.root) is SchemalessElement
    assert type(xml.root.children[0]) is SchemalessElement
    assert dict(xml.root.revision.types.pins) == {}
    assert xml.root.children[0].text_value() == "1"


def test_the_toml_scalar_policy_does_not_flow_into_xml():
    doc = from_toml("n = 3\ns = '1979-05-27'\n", types=TypePolicy.infer())
    assert doc.pin_type("/n", "xs:date").has_errors
    assert not doc.pin_type("/s", "xs:date").has_errors
    with pytest.raises(ScalarTypeError):
        doc.value_at("/n", typed=True)
    assert str(doc.value_at("/s", typed=True)) == "1979-05-27"

    xml = doc.to_xml(XmlMapping.elements("root"))

    assert dict(xml.root.revision.types.pins) == {}
    assert _texts(xml) == {"n": "3", "s": "1979-05-27"}
    assert xml.root.children[1].scalar_value() == "1979-05-27"
    assert xml.is_valid
    # The document keeps its own policy and the installed pins after projecting.
    assert set(doc.types.pins) == {"/n", "/s"}
    with pytest.raises(ScalarTypeError):
        doc.value_at("/n", typed=True)


def test_projection_is_an_independent_tree_and_never_writes_back():
    doc = from_toml('title = "pyxsd"\ncount = 2\nnested = {x = 1}\n')
    mapping = XmlMapping.elements("root")
    data, toml_text = doc.to_data(), doc.to_toml()
    first = doc.to_xml(mapping)
    second = doc.to_xml(mapping)

    assert first is not second and first.root is not second.root
    assert first.to_string() == second.to_string()
    assert second.report_current

    removed = first.root.children[2].remove_child(0)
    first.root.children[1].set_text("edited")
    first.root.children[0].set_name("renamed")
    first.root.set_attribute("added", "x")
    assert (
        first.to_string()
        == '<root added="x"><renamed>pyxsd</renamed><count>edited</count><nested/></root>'
    )
    assert removed._parent_ is None and removed.text_value() == "1"
    assert not first.report_current

    # The TOML document, its TOML text, its XDM view, and the other tree are intact.
    assert (doc.to_data(), doc.to_toml()) == (data, toml_text)
    [item] = doc.to_xdm()[0].get(XdmAtomic.string("count"))
    assert str(item.value) == "2"
    assert (
        second.to_string()
        == "<root><title>pyxsd</title><count>2</count><nested><x>1</x></nested></root>"
    )
    assert second.report_current
    assert doc.to_xml(mapping).to_string() == second.to_string()


def test_toml_projection_is_deterministic_across_documents():
    source = "b = [1, 2]\na = {d = 1979-05-27, c = true}\n"
    mapping = XmlMapping.elements("root")

    first = from_toml(source).to_xml(mapping).to_string()
    assert first == from_toml(source).to_xml(mapping).to_string()


@pytest.mark.parametrize("container", ["array", "table"])
def test_deeply_nested_toml_projects_without_interpreter_recursion_errors(container):
    # One nesting level must cost the projector no Python frame, whatever the
    # active budget is: the depth is derived from the interpreter, not pinned.
    depth = sys.getrecursionlimit() + 50
    value: object = "leaf"
    for _ in range(depth):
        value = [value] if container == "array" else {"a": value}
    doc = from_toml_data({"deep": value})

    xml = doc.to_xml(XmlMapping.elements("root"))

    node = xml.root.children[0]
    for _ in range(depth):
        (node,) = node.children
    assert node._name_ == ("item" if container == "array" else "a")
    assert node.text_value() == "leaf"
    assert node.children == ()
    assert xml.is_valid and xml.report.issues == []


_GUIDED = {
    "json-schema": lambda: XmlMapping.from_json_schema({"type": "object"}, root_name="config"),
    "boolean-schema": lambda: XmlMapping.from_json_schema(True, root_name="config"),
    "schema-with-rules-and-format-typing": lambda: XmlMapping.from_json_schema(
        {"type": "object"},
        root_name="config",
        rules={"/x": MappingRule(name="renamed")},
        format_typing=True,
    ),
    "openapi": lambda: XmlMapping.from_openapi({"type": "object"}, root_name="config"),
    "openapi-xml-name": lambda: XmlMapping.from_openapi(
        {"type": "object", "xml": {"name": "config"}}
    ),
    "openapi-deferred-root": lambda: XmlMapping.from_openapi(
        {"allOf": [{"type": "object", "xml": {"name": "config"}}]}
    ),
}


def test_schema_guided_xml_mapping_requires_explicit_json_projection():
    mapping = XmlMapping.from_json_schema({"type": "object"}, root_name="config")
    with pytest.raises(XmlMappingError) as caught:
        from_toml("x = 1").to_xml(mapping)
    assert caught.value.report.issues[0].code == "json-projection-required"


@pytest.mark.parametrize("name", sorted(_GUIDED))
def test_every_schema_guided_mapping_is_rejected_before_touching_toml(name):
    mapping = _GUIDED[name]()
    doc = TomlDocument({"x": 1}, source="config.toml")

    with pytest.raises(XmlMappingError) as caught:
        doc.to_xml(mapping)

    [issue] = caught.value.report.issues
    assert caught.value.report.diagnostics_complete is True
    assert issue.code == "json-projection-required"
    assert issue.location == DataLocation("config.toml", "")
    assert issue.location_precision == "exact"
    assert issue.details == {"json_pointer": "", "xml_path": "/"}
    assert issue.message == (
        "the XmlMapping carries JSON Schema or OpenAPI guidance, which is evaluated against "
        "a JSON document; call TomlDocument.to_json_document() first and project that JSON "
        "document"
    )
    assert str(caught.value) == issue.format()
    assert doc.to_data() == {"x": 1}


def test_a_schema_guided_mapping_is_rejected_even_with_a_node_mapping():
    doc = from_toml("x = 1")
    mapping = XmlMapping.from_json_schema({"type": "object"}, root_name="config")

    with pytest.raises(XmlMappingError) as caught:
        doc.to_xml(mapping, node_mapping=NodeMapping())

    assert caught.value.report.issues[0].code == "json-projection-required"


def test_a_rejected_guided_mapping_still_projects_json_documents():
    mapping = XmlMapping.from_json_schema({"type": "object"}, root_name="config")
    with pytest.raises(XmlMappingError):
        from_toml("x = 1").to_xml(mapping)

    assert from_json('{"x": 1}').to_xml(mapping).to_string() == "<config><x>1</x></config>"


def test_plain_mappings_with_rules_apply_to_toml_directly():
    mapping = XmlMapping.elements(
        "config", rules={"/x": MappingRule(kind="attribute", type="xs:integer")}
    )

    assert from_toml('x = "1"').to_xml(mapping).to_string() == '<config x="1"/>'


def test_to_xml_checks_its_arguments_before_the_schema_guidance_boundary():
    doc = from_toml("x = 1")
    plain = XmlMapping.elements("root")
    guided = XmlMapping.from_json_schema({"type": "object"}, root_name="config")

    with pytest.raises(TypeError, match="mapping must be an XmlMapping"):
        doc.to_xml("root")
    with pytest.raises(TypeError, match="mapping must be an XmlMapping"):
        doc.to_xml(None)
    with pytest.raises(TypeError, match="node_mapping must be a NodeMapping"):
        doc.to_xml(plain, node_mapping=object())
    with pytest.raises(TypeError, match="node_mapping must be a NodeMapping"):
        doc.to_xml(guided, node_mapping=object())
    assert doc.to_data() == {"x": 1}
