"""Stylesheet resource access: a local-only default plus explicit policies."""

import io
from types import MappingProxyType

import pytest
from tests.xslt.support import stylesheet, transform

from pyxsd.exceptions import PyXSDError
from pyxsd.resource_policy import ResourceData, ResourcePolicyError, validate_purpose
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy
from pyxsd.xslt import XsltProcessor
from pyxsd.xslt.compiler.static import SpaceRule
from pyxsd.xslt.errors import XsltDynamicError
from pyxsd.xslt.runtime.frames import ExecutionBudget, ExecutionLimits
from pyxsd.xslt.runtime.resources import DocumentResources


def test_unparsed_text_uses_the_local_default(tmp_path) -> None:
    text = tmp_path / "input.txt"
    text.write_text("local text", encoding="utf-8")
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:value-of select=\"unparsed-text('{text.as_uri()}')\"/>"
        "</xsl:template>"
    )
    assert transform(source).principal_tree.string_value == "local text"


def test_file_resources_use_the_local_default(tmp_path) -> None:
    path = tmp_path / "input.xml"
    path.write_text("<root/>", encoding="utf-8")
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:sequence select=\"doc('{path.as_uri()}')\"/>"
        "</xsl:template>"
    )
    result = transform(source)
    assert result.principal_tree.root_element.local_name == "root"


def test_remote_reads_still_require_remote_authorization() -> None:
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:sequence select=\"doc('https://example.test/input.xml')\"/>"
        "</xsl:template>"
    )
    with pytest.raises(XsltDynamicError) as caught:
        transform(source)
    assert caught.value.code == "FODC0002"


def test_remote_text_reads_still_require_remote_authorization() -> None:
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('https://example.test/input.txt')\"/>"
        "</xsl:template>"
    )
    with pytest.raises(XsltDynamicError) as caught:
        transform(source)
    assert caught.value.code == "FOUT1170"


def test_relative_document_uri_uses_the_static_base_for_atomic_items(tmp_path) -> None:
    source = stylesheet(
        '<xsl:template match="/">'
        "<out><xsl:copy-of select=\"document('data.xml')/data\"/></out>"
        "</xsl:template>"
    )
    (tmp_path / "sheet.xsl").write_bytes(source)
    (tmp_path / "data.xml").write_text('<data value="ok"/>', encoding="utf-8")

    result = (
        XsltProcessor()
        .compile(tmp_path / "sheet.xsl")
        .transform(
            source=io.BytesIO(b"<root/>"),
            delivery="document",
        )
    )

    copied = result.principal_tree.root_element.children[0]
    assert copied.name == "data"
    assert copied.attribute("value") is not None
    assert copied.attribute("value").string_value == "ok"


def test_relative_document_uri_requires_the_base_node_base_uri(tmp_path) -> None:
    source = stylesheet(
        '<xsl:template match="/">'
        "<out><xsl:copy-of select=\"document('data.xml', /)/data\"/></out>"
        "</xsl:template>"
    )
    (tmp_path / "sheet.xsl").write_bytes(source)
    (tmp_path / "data.xml").write_text('<data value="ok"/>', encoding="utf-8")

    with pytest.raises(XsltDynamicError) as caught:
        XsltProcessor().compile(tmp_path / "sheet.xsl").transform(
            source=io.BytesIO(b"<root/>"),
            delivery="document",
        )
    assert caught.value.code == "XTDE1162"


def test_document_uri_node_argument_reports_no_base_uri(tmp_path) -> None:
    source = stylesheet(
        '<xsl:template match="/">'
        '<out><xsl:copy-of select="document(/*/@file)/data"/></out>'
        "</xsl:template>"
    )
    (tmp_path / "sheet.xsl").write_bytes(source)
    (tmp_path / "data.xml").write_text('<data value="ok"/>', encoding="utf-8")
    with pytest.raises(XsltDynamicError) as caught:
        XsltProcessor().compile(tmp_path / "sheet.xsl").transform(
            source=io.BytesIO(b'<root file="data.xml"/>'),
            delivery="document",
        )
    assert caught.value.code == "XTDE1162"

    parentless = stylesheet(
        '<xsl:template name="main">'
        '<xsl:variable name="t" as="text()"><xsl:value-of select="\'data.xml\'"/></xsl:variable>'
        '<out><xsl:copy-of select="document($t)"/></out>'
        "</xsl:template>"
    )
    (tmp_path / "parentless.xsl").write_bytes(parentless)
    with pytest.raises(XsltDynamicError) as caught:
        XsltProcessor().compile(tmp_path / "parentless.xsl").transform(
            source=io.BytesIO(b"<root/>"),
            initial_template="main",
            delivery="document",
        )
    assert caught.value.code == "XTDE1162"


def test_local_default_documents_are_cached_by_canonical_uri(tmp_path) -> None:
    path = tmp_path / "input.xml"
    path.write_text("<root/>", encoding="utf-8")
    uri = path.as_uri()
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<out><xsl:value-of select=\"generate-id(doc('{uri}')) = generate-id(doc('{uri}'))\"/>"
        "</out>"
        "</xsl:template>"
    )
    assert transform(source).principal_tree.string_value == "true"


def test_local_default_documents_consume_the_document_budget(tmp_path) -> None:
    first = tmp_path / "first.xml"
    first.write_text("<first/>", encoding="utf-8")
    second = tmp_path / "second.xml"
    second.write_text("<second/>", encoding="utf-8")
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<out><xsl:sequence select=\"doc('{first.as_uri()}'), doc('{second.as_uri()}')\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor().compile(io.BytesIO(source))
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform(limits=ExecutionLimits(max_documents=1))
    assert caught.value.code == "PYXSD-XSLT-001"


def test_a_held_canonical_file_document_is_never_reread(tmp_path) -> None:
    path = tmp_path / "held.xml"
    path.write_text("<held/>", encoding="utf-8")
    target = path.as_uri()
    held = XdmDocument.parse(b"<held/>", document_uri=target)
    path.unlink()
    budget = ExecutionBudget(ExecutionLimits(max_documents=1))
    resources = DocumentResources({target: held}, budget=budget)
    resolved = resources.resolve(target, base=None)
    assert resolved is held
    assert resources.documents[target] is held
    assert budget.documents == 0


def test_local_default_text_decodes_with_the_requested_encoding(tmp_path) -> None:
    text = tmp_path / "latin1.txt"
    text.write_bytes(b"caf\xe9")
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:value-of select=\"unparsed-text('{text.as_uri()}', 'iso-8859-1')\"/>"
        "</xsl:template>"
    )
    assert transform(source).principal_tree.string_value == "café"


def test_local_default_read_failures_keep_their_error_codes(tmp_path) -> None:
    document = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:sequence select=\"doc('{(tmp_path / 'missing.xml').as_uri()}')\"/>"
        "</xsl:template>"
    )
    with pytest.raises(XsltDynamicError) as caught:
        transform(document)
    assert caught.value.code == "FODC0002"
    assert isinstance(caught.value.cause, FileNotFoundError)

    text = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:value-of select=\"unparsed-text('{(tmp_path / 'missing.txt').as_uri()}')\"/>"
        "</xsl:template>"
    )
    with pytest.raises(XsltDynamicError) as caught:
        transform(text)
    assert caught.value.code == "FOUT1170"
    assert isinstance(caught.value.cause, FileNotFoundError)


@pytest.mark.parametrize(
    "target",
    ["file:relative.xml", "file://example.test/input.xml", "file:///input.xml?query=1"],
)
def test_the_local_default_only_reads_canonical_file_uris(target: str) -> None:
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:sequence select=\"doc('{target}')\"/>"
        "</xsl:template>"
    )
    with pytest.raises(ResourcePolicyError, match="canonical file URI"):
        transform(source)


@pytest.mark.parametrize("uri", ["https://example.test/data.xml", "ftp://example.test/data.xml"])
def test_general_policy_does_not_authorize_stylesheet_remote_reads(uri: str) -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            if hasattr(source, "read"):
                return ResourceData("<memory>", source.read())
            raise AssertionError("general policy must not receive a remote document read")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f"<xsl:sequence select=\"doc('{uri}')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    with pytest.raises(ResourcePolicyError, match="remote"):
        compiled.transform()


def test_separate_remote_policy_authorizes_document_read() -> None:
    class Remote:
        def __init__(self) -> None:
            self.reads = []

        def read(self, source, *, base, purpose):
            self.reads.append((source, base, purpose))
            return ResourceData(source, b"<remote>allowed</remote>")

    remote = Remote()
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"doc('https://example.test/data.xml')/remote\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(remote_resource_policy=remote).compile(io.BytesIO(source))
    result = compiled.transform()
    assert result.principal_tree.string_value == "allowed"
    assert remote.reads == [("https://example.test/data.xml", None, "instance")]


def test_remote_policy_must_supply_read() -> None:
    with pytest.raises(TypeError, match="remote_resource_policy"):
        XsltProcessor(remote_resource_policy=object())
    with pytest.raises(TypeError, match="remote resource policy"):
        DocumentResources({}, remote_policy=object())


def test_resource_purpose_vocabulary_includes_text_and_collection() -> None:
    assert validate_purpose("text") == "text"
    assert validate_purpose("collection") == "collection"


# ---------------------------------------------------------------------------
# unparsed-text and unparsed-text-lines


def _stylesheet_stream(source: object) -> ResourceData | None:
    """Pass the anonymous stylesheet stream through an invocation-local policy."""
    reader = getattr(source, "read", None)
    if reader is None:
        return None
    return ResourceData("<memory>", reader())


def test_unparsed_text_reads_urn_through_general_policy() -> None:
    class Policy:
        def __init__(self) -> None:
            self.reads: list[tuple[str, str | None, str]] = []

        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            self.reads.append((source, base, purpose))
            return ResourceData(source, b"hello")

    policy = Policy()
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('urn:test:text')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=policy).compile(io.BytesIO(source))
    result = compiled.transform()
    assert result.principal_tree.string_value == "hello"
    assert policy.reads == [("urn:test:text", None, "text")]


def test_unparsed_text_normalizes_line_endings() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return ResourceData(source, b"one\r\ntwo\rthree")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('urn:test:text')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "one\ntwo\nthree"


def test_general_policy_does_not_authorize_remote_text_reads() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            raise AssertionError("general policy must not receive a remote text read")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('https://example.test/data.txt')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    with pytest.raises(ResourcePolicyError, match="remote"):
        compiled.transform()


def test_remote_policy_authorizes_relative_text_read() -> None:
    class Remote:
        def __init__(self) -> None:
            self.reads: list[tuple[str, str | None, str]] = []

        def read(self, source, *, base, purpose):
            self.reads.append((source, base, purpose))
            return ResourceData(source, b"remote text")

    remote = Remote()
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('data.txt')\"/>"
        "</xsl:template>",
        attributes=' xml:base="https://example.test/dir/"',
    )
    compiled = XsltProcessor(remote_resource_policy=remote).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "remote text"
    assert remote.reads == [("https://example.test/dir/data.txt", None, "text")]


def test_unparsed_text_unknown_encoding_is_a_dynamic_error() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return ResourceData(source, b"hello")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('urn:test:text', 'x-not-an-encoding')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FOUT1190"


def test_unparsed_text_invalid_bytes_are_a_dynamic_error() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return ResourceData(source, b"\xff")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('urn:test:text')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FOUT1170"
    assert isinstance(caught.value.cause, UnicodeDecodeError)


def test_unparsed_text_read_failure_is_a_dynamic_error() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            raise OSError("disk unavailable")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('urn:test:text')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FOUT1170"
    assert isinstance(caught.value.cause, OSError)


def test_unparsed_text_requires_resource_data() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return b"not resource data"

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('urn:test:text')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    with pytest.raises(TypeError, match="ResourceData"):
        compiled.transform()


def test_unparsed_text_is_cached_per_invocation() -> None:
    class Policy:
        def __init__(self) -> None:
            self.reads = 0

        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            self.reads += 1
            return ResourceData(source, b"cached")

    policy = Policy()
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"concat(unparsed-text('urn:test:text'), "
        "unparsed-text('urn:test:text'))\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=policy).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "cachedcached"
    assert policy.reads == 1


def test_unparsed_text_lines_split_and_drop_the_trailing_empty_line() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return ResourceData(source, b"a\r\nb\rc\n")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"string-join(unparsed-text-lines('urn:test:lines'), '|')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "a|b|c"


def test_unparsed_text_lines_preserves_interior_empty_lines() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return ResourceData(source, b"a\n\n")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"count(unparsed-text-lines('urn:test:lines'))\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "2"


def test_unparsed_text_lines_keeps_an_unterminated_final_line() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return ResourceData(source, b"a\nb")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"string-join(unparsed-text-lines('urn:test:lines'), '|')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "a|b"


def test_unparsed_text_functions_accept_an_empty_uri() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            raise AssertionError("an empty URI must not read a resource")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        '<out><xsl:value-of select="count(unparsed-text(()))"/>'
        '<xsl:value-of select="count(unparsed-text-lines(()))"/></out>'
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    result = compiled.transform()
    assert result.principal_tree.string_value == "00"


def test_unparsed_text_encoding_argument_selects_the_decoder() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            return ResourceData(source, b"caf\xe9")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<xsl:value-of select=\"unparsed-text('urn:test:text', 'iso-8859-1')\"/>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(resource_policy=Policy()).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "café"


# ---------------------------------------------------------------------------
# collection and uri-collection


def _collection_document(xml: bytes, uri: str | None) -> XdmDocument:
    return XdmDocument.parse(xml, document_uri=uri)


def test_collection_resolver_returns_nodes() -> None:
    document = _collection_document(b"<root><item/></root>", "urn:doc:one")
    seen: list[str | None] = []

    def resolver(uri: str | None):
        seen.append(uri)
        return (document.root_element,)

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(collection('urn:set'))\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=resolver).compile(io.BytesIO(source))
    result = compiled.transform()
    assert result.principal_tree.string_value == "1"
    assert seen == ["urn:set"]


def test_collection_resolves_a_relative_uri_against_the_static_base() -> None:
    document = _collection_document(b"<root/>", "urn:doc:one")
    seen: list[str | None] = []

    def resolver(uri: str | None):
        seen.append(uri)
        return (document.root_element,)

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(collection('data'))\"/></out>"
        "</xsl:template>",
        attributes=' xml:base="https://example.test/sets/"',
    )
    compiled = XsltProcessor(collection_resolver=resolver).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "1"
    assert seen == ["https://example.test/sets/data"]


def test_collection_without_a_resolver_is_an_error() -> None:
    missing = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(collection('urn:set'))\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor().compile(io.BytesIO(missing))
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FODC0002"

    default = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        '<out><xsl:value-of select="count(collection())"/></out>'
        "</xsl:template>"
    )
    compiled = XsltProcessor().compile(io.BytesIO(default))
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FODC0002"


def test_collection_resolver_empty_named_result_is_an_error() -> None:
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(collection('urn:set'))\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=lambda uri: ()).compile(io.BytesIO(source))
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FODC0002"


def test_default_collection_may_be_empty() -> None:
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        '<out><xsl:value-of select="count(collection())"/>'
        '<xsl:value-of select="count(uri-collection())"/></out>'
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=lambda uri: ()).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "00"


def test_collection_resolver_exceptions_propagate() -> None:
    def resolver(uri: str | None):
        raise RuntimeError(f"no such collection {uri}")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(collection('urn:set'))\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=resolver).compile(io.BytesIO(source))
    with pytest.raises(RuntimeError, match="no such collection"):
        compiled.transform()


def test_uri_collection_returns_document_uris() -> None:
    first = _collection_document(b"<one/>", "urn:doc:one")
    second = _collection_document(b"<two/>", "urn:doc:two")

    def resolver(uri: str | None):
        assert uri == "urn:set"
        return (first, second)

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"string-join(uri-collection('urn:set'), ' ')\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=resolver).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "urn:doc:one urn:doc:two"


def test_uri_collection_requires_an_item_document_uri() -> None:
    document = XdmDocument.parse(b"<root/>")

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(uri-collection('urn:set'))\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=lambda uri: (document,)).compile(
        io.BytesIO(source)
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FODC0002"


def test_collection_resolver_must_return_nodes() -> None:
    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(collection('urn:set'))\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(
        collection_resolver=lambda uri: (XdmAtomic.string("not a node"),)
    ).compile(io.BytesIO(source))
    with pytest.raises(TypeError, match="nodes"):
        compiled.transform()


def test_collection_is_cached_per_invocation() -> None:
    document = _collection_document(b"<root/>", "urn:doc:one")
    calls: list[str | None] = []

    def resolver(uri: str | None):
        calls.append(uri)
        return (document,)

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"count(collection('urn:set'))"
        " + count(collection('urn:set'))\"/></out>"
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=resolver).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "2"
    assert calls == ["urn:set"]
    assert compiled.transform().principal_tree.string_value == "2"
    assert calls == ["urn:set", "urn:set"]


def test_collection_accepts_an_empty_uri_as_the_default_collection() -> None:
    document = _collection_document(b"<root/>", "urn:doc:one")
    seen: list[str | None] = []

    def resolver(uri: str | None):
        seen.append(uri)
        return (document,)

    source = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        '<out><xsl:value-of select="count(collection(()))"/>'
        '<xsl:value-of select="count(uri-collection(()))"/></out>'
        "</xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=resolver).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "11"
    assert seen == [None]


def test_collection_members_obey_the_calling_packages_space_rules() -> None:
    document = _collection_document(b"<doc><a> </a><b> </b></doc>", "urn:doc:one")

    source = stylesheet(
        '<xsl:strip-space elements="a"/><xsl:preserve-space elements="b"/>'
        '<xsl:template name="xsl:initial-template"><out>'
        "<xsl:value-of select=\"string-length(collection('urn:set')//a)\"/>"
        "<xsl:value-of select=\"string-length(collection('urn:set')//b)\"/>"
        "</out></xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=lambda uri: (document,)).compile(
        io.BytesIO(source)
    )
    assert compiled.transform().principal_tree.string_value == "01"


def test_collection_member_fragments_are_stripped_with_their_document() -> None:
    document = _collection_document(b"<root><a> </a><keep/></root>", "urn:doc:one")

    source = stylesheet(
        '<xsl:strip-space elements="a"/>'
        '<xsl:template name="xsl:initial-template"><out>'
        "<xsl:value-of select=\"string-length(collection('urn:set')//a)\"/>"
        "</out></xsl:template>"
    )
    compiled = XsltProcessor(collection_resolver=lambda uri: (document.root_element,)).compile(
        io.BytesIO(source)
    )
    assert compiled.transform().principal_tree.string_value == "0"


def test_collection_space_rules_follow_the_calling_package() -> None:
    document = _collection_document(b"<doc><a> </a></doc>", "urn:doc:one")
    calls: list[str | None] = []

    def resolver(uri: str | None):
        calls.append(uri)
        return (document,)

    resources = DocumentResources(
        {},
        collection_resolver=resolver,
        space_rules={
            "urn:strip": (SpaceRule(("a",), MappingProxyType({}), False, None, None),),
            "urn:keep": (SpaceRule(("a",), MappingProxyType({}), True, None, None),),
        },
    )

    (stripped,) = resources.collection("urn:set", base=None, package="urn:strip")
    (preserved,) = resources.collection("urn:set", base=None, package="urn:keep")

    assert stripped.root_element.children[0].string_value == ""
    assert preserved.root_element.children[0].string_value == " "
    assert calls == ["urn:set", "urn:set"]


def test_a_member_without_ignorable_whitespace_keeps_its_identity() -> None:
    document = _collection_document(b"<doc><a>text</a></doc>", "urn:doc:one")
    resources = DocumentResources(
        {},
        collection_resolver=lambda uri: (document,),
        space_rules={None: (SpaceRule(("a",), MappingProxyType({}), False, None, None),)},
    )

    (returned,) = resources.collection("urn:set", base=None)

    assert returned is document


def test_one_member_served_by_two_collections_is_one_document() -> None:
    document = _collection_document(b"<doc><a> </a></doc>", "urn:doc:one")
    resources = DocumentResources(
        {},
        collection_resolver=lambda uri: (document,),
        space_rules={None: (SpaceRule(("a",), MappingProxyType({}), False, None, None),)},
    )

    (stripped,) = resources.collection("urn:one", base=None)
    (repeated,) = resources.collection("urn:two", base=None)

    assert stripped is repeated
    assert stripped is not document


def test_a_member_removed_as_whitespace_is_served_unchanged() -> None:
    document = _collection_document(b"<doc><a> </a></doc>", "urn:doc:one")
    text = document.root_element.children[0].children[0]
    resources = DocumentResources(
        {},
        collection_resolver=lambda uri: (text,),
        space_rules={None: (SpaceRule(("a",), MappingProxyType({}), False, None, None),)},
    )

    (returned,) = resources.collection("urn:set", base=None)

    assert returned is text


def test_collection_resolver_is_validated_at_construction() -> None:
    with pytest.raises(TypeError, match="collection_resolver"):
        XsltProcessor(collection_resolver=object())
    with pytest.raises(TypeError, match="collection resolver"):
        DocumentResources({}, collection_resolver=object())


# ---------------------------------------------------------------------------
# json-doc and the pure JSON functions


def _json_doc_policy(payload: bytes):
    class Policy:
        def __init__(self) -> None:
            self.reads: list[tuple[str, str | None, str]] = []

        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            self.reads.append((source, base, purpose))
            return ResourceData(source, payload)

    return Policy()


def _json_expression(expression: str) -> bytes:
    return stylesheet(
        '<xsl:template name="xsl:initial-template">'
        f'<out><xsl:value-of select="{expression}"/></out>'
        "</xsl:template>"
    )


def test_json_doc_reads_through_the_text_policy() -> None:
    policy = _json_doc_policy(b'{"name":"value","items":[1,true,null]}')
    source = _json_expression(
        "concat(json-doc('urn:test:json')?name, ':', array:size(json-doc('urn:test:json')?items))"
    )
    compiled = XsltProcessor(resource_policy=policy).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "value:3"
    assert policy.reads == [("urn:test:json", None, "text")]


def test_json_doc_invalid_json_is_a_dynamic_error() -> None:
    compiled = XsltProcessor(resource_policy=_json_doc_policy(b'{"broken"')).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json')?broken"))
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FOJS0001"


def test_json_doc_preserves_the_first_duplicate_member() -> None:
    policy = _json_doc_policy(b'{"a":1,"a":2}')
    compiled = XsltProcessor(resource_policy=policy).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json')?a = 1"))
    )
    assert compiled.transform().principal_tree.string_value == "true"


def test_json_doc_rejects_non_finite_constants() -> None:
    compiled = XsltProcessor(resource_policy=_json_doc_policy(b"NaN")).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json')"))
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FOJS0001"


def test_json_doc_empty_uri_is_an_empty_sequence() -> None:
    source = _json_expression("count(json-doc(()))")
    compiled = XsltProcessor().compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == "0"


def test_json_doc_maps_out_of_range_numbers_to_infinity() -> None:
    payload = b"[" + b"1" + b"0" * 400 + b",-1" + b"0" * 400 + b"]"
    policy = _json_doc_policy(payload)
    compiled = XsltProcessor(resource_policy=policy).compile(
        io.BytesIO(
            _json_expression(
                "json-doc('urn:test:json')?1 > 1e308 and json-doc('urn:test:json')?2 &lt; -1e308"
            )
        )
    )
    assert compiled.transform().principal_tree.string_value == "true"


def test_json_doc_accepts_an_empty_options_map() -> None:
    policy = _json_doc_policy(b'{"a":1}')
    compiled = XsltProcessor(resource_policy=policy).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json', map{})?a = 1"))
    )
    assert compiled.transform().principal_tree.string_value == "true"


def test_json_doc_rejects_invalid_options_before_reading() -> None:
    policy = _json_doc_policy(b'{"a":1}')
    compiled = XsltProcessor(resource_policy=policy).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json', map{'duplicates':'retain'})"))
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FOJS0005"
    assert policy.reads == []


def test_json_doc_options_share_text_resource_identity() -> None:
    text = rb'{"a":1,"\u0061":2,"special":"\u0000"}'
    policy = _json_doc_policy(text)
    source = _json_expression(
        r"""let $uri := 'urn:test:json' return string-join(("""
        r"""json-doc($uri, map{'duplicates':'use-last'})?a,"""
        r"""json-doc($uri, map{'escape':true()})?special,"""
        r"""json-doc($uri, map{'fallback':function($s){'invalid:' || $s}})?special,"""
        r"""contains(unparsed-text($uri), '\u0000')), '|')"""
    )
    compiled = XsltProcessor(resource_policy=policy).compile(io.BytesIO(source))
    assert compiled.transform().principal_tree.string_value == r"2|\u0000|invalid:\u0000|true"
    assert policy.reads == [("urn:test:json", None, "text")]


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ("map{'duplicates':'reject'}", "FOJS0003"),
        ("map{'escape':1}", "XPTY0004"),
        ("map{'escape':true(), 'fallback':string#1}", "FOJS0005"),
    ],
)
def test_json_doc_exact_option_errors(options: str, code: str) -> None:
    compiled = XsltProcessor(resource_policy=_json_doc_policy(b'{"a":1,"a":2}')).compile(
        io.BytesIO(_json_expression(f"json-doc('urn:test:json', {options})"))
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == code


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_json_doc_detects_encoding_and_handles_non_xml_resource_characters(encoding: str) -> None:
    policy = _json_doc_policy('"\uffff"'.encode(encoding))
    compiled = XsltProcessor(resource_policy=policy).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json', map{'fallback':function($s){$s}})"))
    )
    assert compiled.transform().principal_tree.string_value == r"\uFFFF"


def test_json_doc_requires_an_options_map() -> None:
    compiled = XsltProcessor().compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json', 'not a map')"))
    )
    with pytest.raises(Exception) as caught:
        compiled.transform()
    assert "XPTY0004" in str(caught.value)


def test_pure_json_functions_parse_convert_and_serialize() -> None:
    source = stylesheet(
        '<xsl:template name="xsl:initial-template"><out>'
        "<xsl:value-of select=\"parse-json('{&quot;a&quot;:[1,2]}')?a?2\"/>"
        "<xsl:value-of select=\"json-to-xml('{&quot;a&quot;:1}') "
        'instance of document-node()"/>'
        "<xsl:value-of select=\"xml-to-json(json-to-xml('{&quot;a&quot;:1}'))\"/>"
        "</out></xsl:template>"
    )
    assert transform(source).principal_tree.string_value == '2true{"a":1}'


def test_pure_json_functions_report_their_errors() -> None:
    parse_error = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"parse-json('{bad')\"/></out>"
        "</xsl:template>"
    )
    with pytest.raises(Exception, match="FOJS0001"):
        transform(parse_error)

    convert_error = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"json-to-xml('{bad')\"/></out>"
        "</xsl:template>"
    )
    with pytest.raises(Exception, match="FOJS0001"):
        transform(convert_error)

    serialize_error = stylesheet(
        '<xsl:template name="xsl:initial-template">'
        "<out><xsl:value-of select=\"xml-to-json(parse-json('1'))\"/></out>"
        "</xsl:template>"
    )
    with pytest.raises(Exception, match="XPTY0004"):
        transform(serialize_error)


@pytest.mark.parametrize(
    ("encoding", "bom"),
    [
        ("utf-8", b"\xef\xbb\xbf"),
        ("utf-16-le", b"\xff\xfe"),
        ("utf-16-be", b"\xfe\xff"),
        ("utf-32-le", b"\xff\xfe\x00\x00"),
        ("utf-32-be", b"\x00\x00\xfe\xff"),
    ],
)
def test_json_doc_accepts_a_byte_order_mark(encoding: str, bom: bytes) -> None:
    policy = _json_doc_policy(bom + '{"a":1}'.encode(encoding))
    compiled = XsltProcessor(resource_policy=policy).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json')?a = 1"))
    )
    assert compiled.transform().principal_tree.string_value == "true"


def test_json_doc_invalid_octets_are_a_dynamic_error() -> None:
    policy = _json_doc_policy(b'"\xff"')
    compiled = XsltProcessor(resource_policy=policy).compile(
        io.BytesIO(_json_expression("json-doc('urn:test:json')"))
    )
    with pytest.raises(XsltDynamicError) as caught:
        compiled.transform()
    assert caught.value.code == "FOUT1170"
    assert isinstance(caught.value.cause, UnicodeDecodeError)


def test_text_resource_budget_alarm_is_not_converted() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            stream = _stylesheet_stream(source)
            if stream is not None:
                return stream
            raise TimeoutError("budget expired")

    resources = DocumentResources({}, policy=Policy())
    with pytest.raises(TimeoutError, match="budget expired"):
        resources.read_text("urn:test:text", base=None)


class _RecordingPolicy:
    def __init__(self, mapping: dict[str, bytes]) -> None:
        self.mapping = dict(mapping)
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        return ResourceData(source, self.mapping[source])


@pytest.mark.parametrize(
    ("field", "limit", "exact", "over"),
    [
        ("max_bytes", 8, b"<a/>    ", b"<a/>     "),
        ("max_depth", 2, b"<a><b/></a>", b"<a><b><c/></b></a>"),
        ("max_elements", 2, b"<a><b/></a>", b"<a><b/><c/></a>"),
    ],
)
def test_application_policy_documents_honor_xml_limits(field, limit, exact, over) -> None:
    policy = _RecordingPolicy({"urn:exact": exact, "urn:over": over})
    resources = DocumentResources(
        {},
        policy=policy,
        _xml_limits=XmlLimits(**{field: limit}),
    )

    assert resources.resolve("urn:exact", base=None).root_element.name == "a"
    with pytest.raises(ResourcePolicyError, match=f"{field}={limit}"):
        resources.resolve("urn:over", base=None)
    assert [read[0] for read in policy.reads] == ["urn:exact", "urn:over"]


@pytest.mark.parametrize(
    "content",
    [
        b"<!DOCTYPE a><a/>",
        b'<!DOCTYPE a [<!ENTITY e "x">]><a>&e;</a>',
    ],
)
def test_application_policy_documents_honor_strict_parser_policy(content) -> None:
    policy = _RecordingPolicy({"urn:doc": content})
    resources = DocumentResources(
        {},
        policy=policy,
        _xml_policy=XmlParserPolicy.strict(),
    )

    with pytest.raises(ResourcePolicyError, match="DOCTYPE declarations are forbidden"):
        resources.resolve("urn:doc", base=None)
    policy.mapping["urn:doc"] = b"<a/>"
    assert resources.resolve("urn:doc", base=None).root_element.name == "a"


def test_application_policy_malformed_document_stays_fodc0002_under_parser_configuration() -> None:
    policy = _RecordingPolicy({"urn:bad": b"<doc>"})
    resources = DocumentResources(
        {},
        policy=policy,
        _xml_policy=XmlParserPolicy.strict(),
        _xml_limits=XmlLimits(max_bytes=100),
    )

    with pytest.raises(XsltDynamicError) as caught:
        resources.resolve("urn:bad", base=None)
    assert caught.value.code == "FODC0002"
    assert isinstance(caught.value.cause, PyXSDError)
    assert not isinstance(caught.value.cause, ResourcePolicyError)


def test_cached_document_skips_reread_reparse_and_second_resource_charge(monkeypatch) -> None:
    from pyxsd.xslt.runtime import resources as resources_module

    content = b"<root><child/></root>"
    policy = _RecordingPolicy({"urn:cached": content})
    budget = ExecutionBudget(ExecutionLimits(max_resource_bytes=len(content)))
    limits = XmlLimits(max_elements=2)
    resources = DocumentResources(
        {},
        policy=policy,
        budget=budget,
        _xml_policy=XmlParserPolicy.strict(),
        _xml_limits=limits,
    )
    calls = []
    actual = resources_module.parse_typed_document

    def record(*args, **kwargs):
        calls.append((args, kwargs))
        return actual(*args, **kwargs)

    monkeypatch.setattr(resources_module, "parse_typed_document", record)

    first = resources.resolve("urn:cached", base=None)
    second = resources.resolve("urn:cached", base=None)
    resources.resolve("urn:cached", base=None, package="urn:other")

    assert first is second
    assert [read[0] for read in policy.reads] == ["urn:cached"]
    assert len(calls) == 1
    assert calls[0][1]["_xml_policy"] == XmlParserPolicy.strict()
    assert calls[0][1]["_xml_limits"] == limits
    assert budget.resource_bytes == len(content)


def test_document_resource_budget_alarm_is_not_converted_under_parser_configuration() -> None:
    class Policy:
        def read(self, source, *, base, purpose):
            raise TimeoutError("budget expired")

    resources = DocumentResources(
        {},
        policy=Policy(),
        _xml_policy=XmlParserPolicy.strict(),
        _xml_limits=XmlLimits(max_bytes=100),
    )
    with pytest.raises(TimeoutError, match="budget expired"):
        resources.resolve("urn:doc", base=None)
