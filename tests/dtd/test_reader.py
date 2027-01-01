from io import BytesIO
from xml.parsers import expat

import pytest

from pyxsd.dtd import reader as reader_module
from pyxsd.dtd.errors import DTDIncompleteError, DTDLimitError, DTDSyntaxError
from pyxsd.dtd.limits import DTDLimits
from pyxsd.dtd.reader import DTDReader
from pyxsd.pipeline.errors import CapabilityUnavailable


def test_reader_keeps_declaration_order_and_canonical_dependency_bases(tmp_path):
    root = tmp_path / "entry.dtd"
    includes = tmp_path / "includes"
    includes.mkdir()
    first = includes / "first.dtd"
    second = includes / "second.dtd"
    root.write_text(
        '<!ENTITY % first SYSTEM "includes/first.dtd">\n%first;\n<!ELEMENT p:doc (p:item+)>\n'
    )
    first.write_text('<!ENTITY % second SYSTEM "second.dtd">\n<![INCLUDE[\n%second;\n]]>\n')
    second.write_text(
        "<!ELEMENT p:item (#PCDATA)>\n"
        '<!ATTLIST p:item status (new|old) #FIXED "new" ref IDREF #IMPLIED>\n'
        '<!NOTATION data SYSTEM "never-read">\n'
        '<!ENTITY raw SYSTEM "never-read" NDATA data>\n'
        '<!ENTITY word "hello">\n'
    )

    result = DTDReader().read_external(root)
    declarations = result.declarations
    assert [item.name for item in declarations.events] == [
        "first",
        "second",
        "p:item",
        "status",
        "ref",
        "data",
        "raw",
        "word",
        "p:doc",
    ]
    assert [edge.canonical_uri for edge in result.dependencies] == [
        path.resolve().as_uri() for path in (root, first, second)
    ]
    assert result.dependencies[-1].reference.base_uri == str(first.resolve())
    attr = declarations.attributes["p:item", "status"]
    assert attr.values == ("new", "old")
    assert attr.default_kind == "fixed"
    assert attr.default == "new"
    assert attr.source.location.source == str(second.resolve())
    assert attr.source.line == 2
    assert attr.source.byte_index > 25
    assert declarations.entities["general", "raw"].notation == "data"
    assert not result.report.has_errors


def test_reader_keeps_duplicate_element_events_for_grammar_assessment():
    result = DTDReader().read_external(BytesIO(b"<!ELEMENT doc EMPTY><!ELEMENT doc ANY>"))
    assert [item.content.kind for item in result.declarations.events] == ["empty", "any"]


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (b"<!ELEMENT doc (", DTDSyntaxError),
        (b"%missing;<!ELEMENT doc EMPTY>", DTDIncompleteError),
        (b'<!ENTITY % missing SYSTEM "missing.dtd">%missing;', DTDIncompleteError),
    ],
)
def test_reader_does_not_return_partial_closure(tmp_path, content, error):
    path = tmp_path / "entry.dtd"
    path.write_bytes(content)
    with pytest.raises(error):
        DTDReader().read_external(path)


def test_reader_rejects_cycles_across_external_parameter_entities(tmp_path):
    root = tmp_path / "root.dtd"
    next_file = tmp_path / "next.dtd"
    root.write_text('<!ENTITY % next SYSTEM "next.dtd">%next;')
    next_file.write_text('<!ENTITY % root SYSTEM "root.dtd">%root;')
    with pytest.raises(DTDIncompleteError, match="cycle"):
        DTDReader().read_external(root)


def test_reader_bounds_declarations_and_content_model_depth():
    reader = DTDReader(limits=DTDLimits(max_content_model_depth=1))
    with pytest.raises(DTDLimitError) as raised:
        reader.read_external(BytesIO(b"<!ELEMENT doc (a,b)>"))
    assert raised.value.budget == "max_content_model_depth"
    assert raised.value.observed == 2
    reader = DTDReader(limits=DTDLimits(max_declarations=1))
    with pytest.raises(DTDLimitError) as raised:
        reader.read_external(BytesIO(b"<!ELEMENT doc EMPTY><!ELEMENT a EMPTY>"))
    assert raised.value.budget == "max_declarations"


@pytest.mark.parametrize(
    "content",
    [
        b'<!ATTLIST doc x CDATA "&missing;">',
        b'<!ENTITY % decl "%missing;">%decl;',
        b"""<!ENTITY % decl '<!ATTLIST doc x CDATA "&missing;">'>%decl;""",
    ],
)
@pytest.mark.xfail(
    strict=True, reason="Expat silently drops unknown references in declaration literals"
)
def test_undeclared_entity_in_declaration_literal_has_incomplete_evidence(content):
    with pytest.raises(DTDIncompleteError):
        DTDReader().read_external(BytesIO(content))


@pytest.mark.parametrize("features", [[], [("XML_DTD", 0)]])
def test_reader_rejects_expat_without_required_dtd_behavior(monkeypatch, features):
    class BrokenParser:
        def SetParamEntityParsing(self, _mode):
            return False

        def UseForeignDTD(self, _enabled):
            pass

        def Parse(self, _content, _final):
            raise expat.ExpatError("unsupported")

    reader_module._has_dtd_support.cache_clear()
    monkeypatch.setattr(expat, "features", features)
    monkeypatch.setattr(expat, "ParserCreate", BrokenParser)
    try:
        with pytest.raises(CapabilityUnavailable) as raised:
            DTDReader().read_external(BytesIO(b"<!ELEMENT doc EMPTY>"))
        assert raised.value.code == "dtd-expat-unavailable"
    finally:
        reader_module._has_dtd_support.cache_clear()
