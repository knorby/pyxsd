"""Tests for byte-backed resources, admission budgets, and scoped paths."""

from dataclasses import FrozenInstanceError
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import gettempdir
from zipfile import ZipFile

import pytest

from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline import (
    FormatRef,
    PipelineResource,
    ResourceBag,
    ResourceBagLimits,
    ResourceFormatError,
    ResourceLimitError,
    ResourceUriError,
    SourceRef,
)
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xdm.nodes import NodeKind
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy


def memory_source():
    return SourceRef("memory")


def text_resource(uri, text):
    return PipelineResource.from_bytes(uri, text.encode("utf-8"), origin=memory_source())


@pytest.mark.parametrize(
    "uri",
    [
        "/word/document.xml",
        "../secret",
        "word/../secret",
        "C:/secret",
        "word\\document.xml",
        "a//b",
    ],
)
def test_rejects_non_logical_resource_uris(uri):
    with pytest.raises(ResourceUriError):
        PipelineResource.from_bytes(uri, b"x", origin=memory_source())


@pytest.mark.parametrize(
    ("uri", "reason"),
    [
        ("", "empty URI"),
        ("word/\0.xml", "NUL"),
        ("word\N{FULLWIDTH REVERSE SOLIDUS}document.xml", "backslash"),
        ("\N{FULLWIDTH SOLIDUS}word", "absolute path"),
        ("https\N{FULLWIDTH COLON}example.test/path", "scheme"),
        ("doc+test-1.2:item", "scheme"),
        ("word/", "empty segment"),
        ("word/\N{FULLWIDTH SOLIDUS}doc", "empty segment"),
        ("word/./doc", "dot segment"),
        ("word/\uff0e\uff0e/doc", "dot segment"),
        ("word/\ud800.xml", "UTF-8"),
    ],
)
def test_rejects_unsafe_raw_and_normalized_names_with_a_reason(uri, reason):
    with pytest.raises(ResourceUriError, match=reason):
        text_resource(uri, "x")


@pytest.mark.parametrize("uri", [b"word/document.xml", None])
def test_resource_uris_must_be_strings(uri):
    with pytest.raises(TypeError, match="uri"):
        PipelineResource.from_bytes(uri, b"x", origin=memory_source())


class MisleadingResourceText(str):
    def __str__(self):
        return "substituted"

    def split(self, *args, **kwargs):
        return ["hidden"]

    def startswith(self, *args, **kwargs):
        return False

    def encode(self, *args, **kwargs):
        return b"substituted"

    def strip(self):
        return self

    def lower(self):
        return "not lowercase"

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False

    __hash__ = str.__hash__


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("dir/../doc", "dot segment"),
        ("dir/\uff0e\uff0e/doc", "dot segment"),
        ("/absolute", "absolute path"),
        ("dir/\ud800", "UTF-8"),
    ],
)
def test_uri_rules_apply_to_underlying_text_in_admission_and_lookup(text, reason):
    uri = MisleadingResourceText(text)
    with pytest.raises(ResourceUriError, match=reason):
        text_resource(uri, "data")
    with pytest.raises(ResourceUriError, match=reason):
        ResourceBag().get(uri)


def test_resources_store_plain_underlying_text_and_lookup_by_it():
    resource = PipelineResource.from_bytes(
        MisleadingResourceText("Dir/\uff38.xml"),
        b"x",
        media_type=MisleadingResourceText(" TEXT/XML "),
        origin=SourceRef(MisleadingResourceText("origin")),
    )
    assert type(resource.uri) is type(resource.media_type) is type(resource.origin.source_id) is str
    assert (resource.uri, resource.media_type, resource.origin.source_id) == (
        "Dir/\uff38.xml",
        "text/xml",
        "origin",
    )
    bag = ResourceBag([resource])
    assert bag.get(MisleadingResourceText("dir/x.XML")) is resource
    with pytest.raises(ResourceUriError, match="collision"):
        ResourceBag([resource, text_resource("dir/x.xml", "other")])


def test_materialized_path_expires_and_neutralizes_unicode_collisions():
    first = text_resource("word/document.xml", "<document/>")
    second = text_resource("word/\N{FULLWIDTH LATIN CAPITAL LETTER D}ocument.xml", "<other/>")
    with pytest.raises(ResourceUriError, match="collision"):
        ResourceBag([first, second])
    system_temp = Path(gettempdir()).resolve()
    existing = set(system_temp.iterdir())
    with first.materialize() as path:
        assert path.parent.resolve().parent == system_temp
        assert path.parent.resolve() not in existing
        assert path.name.isascii()
        assert "document" not in path.name and path.suffix != ".xml"
        assert path.is_file()
        assert path.read_bytes() == b"<document/>"
    assert not path.parent.exists()
    with pytest.raises(FileNotFoundError):
        path.read_bytes()


def test_materialization_creates_fresh_paths_and_cleans_up_after_an_exception():
    resource = text_resource("word/É.xml", "<document/>")
    with resource.materialize() as first:
        with pytest.raises(RuntimeError, match="consumer failed"), resource.materialize() as second:
            assert first.parent != second.parent
            assert second.read_bytes() == resource.read_bytes()
            raise RuntimeError("consumer failed")
        assert first.read_bytes() == resource.read_bytes()
        assert not second.parent.exists()
        with pytest.raises(FileNotFoundError):
            second.read_bytes()
    assert not first.parent.exists()


@pytest.mark.parametrize("as_buffer", [bytes, bytearray, memoryview])
def test_byte_reads_and_digest_are_stable_after_admission(as_buffer):
    backing = bytearray(b"<root/>")
    origin = memory_source()
    format = FormatRef("text/xml")
    resource = PipelineResource.from_bytes(
        "Dir/\N{FULLWIDTH LATIN CAPITAL LETTER X}.xml",
        as_buffer(backing),
        media_type=" Application/XML ",
        format=format,
        origin=origin,
    )
    backing[:] = b"<edit/>"
    assert resource.uri == "Dir/\N{FULLWIDTH LATIN CAPITAL LETTER X}.xml"
    assert resource.media_type == "application/xml"
    assert resource.format is format
    assert resource.origin is origin
    assert resource.sha256 == sha256(b"<root/>").hexdigest()
    assert type(resource.read_bytes()) is bytes
    assert resource.read_bytes() == resource.read_bytes() == b"<root/>"


class _MisreportedBytes(bytes):
    def __len__(self):
        return 0

    def __bytes__(self):
        return self

    def __buffer__(self, flags):
        return memoryview(b"redirected buffer")


class _MisreportedByteArray(bytearray):
    def __len__(self):
        return 0

    def __bytes__(self):
        return b"redirected bytes"

    def __buffer__(self, flags):
        return memoryview(b"redirected buffer")


class _BytesReportingByteArray(_MisreportedBytes):
    @property
    def __class__(self):
        return bytearray


class _ByteArrayReportingBytes(_MisreportedByteArray):
    @property
    def __class__(self):
        return bytes


@pytest.mark.parametrize(
    "as_buffer",
    [_MisreportedBytes, _MisreportedByteArray, _BytesReportingByteArray, _ByteArrayReportingBytes],
)
def test_buffer_subclass_snapshot_uses_the_backing_bytes(as_buffer):
    payload = b"<actual-data/>"
    resource = PipelineResource.from_bytes(
        "document.xml", as_buffer(payload), origin=memory_source()
    )
    snapshot = resource.read_bytes()
    assert type(snapshot) is bytes
    assert snapshot == payload
    assert resource.sha256 == sha256(payload).hexdigest()
    with resource.materialize() as path:
        assert path.read_bytes() == payload


@pytest.mark.parametrize(
    ("entry_budget", "limit"),
    [(0, "max_entry_bytes"), (14, "max_total_bytes")],
)
def test_bag_checks_actual_bytes_subclass_size_on_admission_and_replace(entry_budget, limit):
    payload = b"<actual-data/>"
    resource = PipelineResource.from_bytes(
        "document.xml", _MisreportedBytes(payload), origin=memory_source()
    )
    empty = text_resource("document.xml", "")
    limits = ResourceBagLimits(1, entry_budget, 0)
    with pytest.raises(ResourceLimitError, match=limit):
        ResourceBag([resource], limits=limits)
    with pytest.raises(ResourceLimitError, match=limit):
        ResourceBag([empty], limits=limits).replace(resource)

    exact_limits = ResourceBagLimits(1, len(payload), len(payload))
    assert ResourceBag([resource], limits=exact_limits).get("document.xml") is resource
    replaced = ResourceBag([empty], limits=exact_limits).replace(resource)
    assert replaced.get("document.xml") is resource


@pytest.mark.parametrize("data", ["<root/>", 7, [1, 2, 3]])
def test_rejects_input_other_than_supported_byte_buffers(data):
    with pytest.raises(TypeError, match="data"):
        PipelineResource.from_bytes("document.xml", data, origin=memory_source())


def test_rejects_object_that_only_reports_itself_as_a_memoryview():
    class PretendView:
        @property
        def __class__(self):
            return memoryview

        def tobytes(self):
            return b"not a buffer"

    with pytest.raises(TypeError, match="data"):
        PipelineResource.from_bytes("document.xml", PretendView(), origin=memory_source())


def test_origin_is_required_and_must_be_a_source_ref():
    with pytest.raises(TypeError, match="origin"):
        PipelineResource.from_bytes("document.xml", b"x")
    with pytest.raises(TypeError, match="origin"):
        PipelineResource.from_bytes("document.xml", b"x", origin="memory")


def test_origin_is_checked_before_snapshotting_a_released_view():
    view = memoryview(b"<root/>")
    view.release()
    with pytest.raises(TypeError, match="origin"):
        PipelineResource.from_bytes("document.xml", view, origin="memory")


def test_resource_constructor_checks_uri_before_other_arguments():
    with pytest.raises(ResourceUriError, match="dot segment"):
        PipelineResource.from_bytes(MisleadingResourceText("dir/../file"), None, origin=None)


def test_resource_metadata_rejects_subclasses():
    class DerivedOrigin(SourceRef):
        pass

    class DerivedFormat(FormatRef):
        pass

    with pytest.raises(TypeError, match="origin"):
        PipelineResource.from_bytes("file", b"x", origin=DerivedOrigin("source"))
    with pytest.raises(TypeError, match="format"):
        PipelineResource.from_bytes(
            "file", b"x", origin=memory_source(), format=DerivedFormat("text/xml")
        )


@pytest.mark.parametrize(("name", "value"), [("media_type", 7), ("format", "application/xml")])
def test_optional_resource_metadata_has_the_declared_type(name, value):
    with pytest.raises(TypeError, match=name):
        PipelineResource.from_bytes("document.xml", b"x", origin=memory_source(), **{name: value})


@pytest.mark.parametrize("name", ["uri", "media_type", "format", "sha256", "origin"])
def test_resource_public_attributes_are_frozen(name):
    resource = text_resource("document.xml", "<root/>")
    with pytest.raises(FrozenInstanceError):
        setattr(resource, name, None)


@pytest.mark.parametrize(
    ("uri", "media_type", "format_media_type", "is_xml"),
    [
        ("document.XML", None, None, True),
        ("document", None, None, False),
        ("document", " Application/XML ", None, True),
        ("document", "text/xml", None, True),
        ("document", "application/xhtml+xml", None, True),
        ("document.xml", "text/plain", None, False),
        ("document.xml", "", None, False),
        ("document.xml", "application/xml", "text/plain", False),
        ("document", "text/plain", "application/xml", True),
    ],
)
def test_xdm_admission_uses_declaration_then_extension(uri, media_type, format_media_type, is_xml):
    format = FormatRef(format_media_type) if format_media_type else None
    resource = PipelineResource.from_bytes(
        uri, b"<root/>", media_type=media_type, format=format, origin=memory_source()
    )
    if is_xml:
        assert resource.to_xdm().root_element.name == "root"
    else:
        with pytest.raises(ResourceFormatError, match="XML"):
            resource.to_xdm()


def test_xml_is_parsed_lazily_and_syntax_errors_propagate():
    resource = text_resource("malformed.xml", "<root>")
    assert ResourceBag([resource]).get("malformed.xml").read_bytes() == b"<root>"
    with pytest.raises(PyXSDError, match=r"malformed\.xml: malformed XML"):
        resource.to_xdm()


def test_xdm_cache_is_local_to_each_resource_and_keyed_by_equal_parse_arguments():
    text = "<!--prolog--><root>value</root>"
    resource = text_resource("document.xml", text)
    limits = XmlLimits(max_depth=1)
    first = resource.to_xdm(xml_policy=XmlParserPolicy.strict(), xml_limits=limits)
    assert first.children[0].kind is NodeKind.COMMENT
    assert first.root_element.string_value == "value"
    assert first.source_index.content == text.encode("utf-8")
    assert (
        resource.to_xdm(xml_policy=XmlParserPolicy.strict(), xml_limits=XmlLimits(max_depth=1))
        is first
    )
    assert resource.to_xdm(xml_policy=XmlParserPolicy.protected(), xml_limits=limits) is not first
    assert resource.to_xdm(xml_policy=XmlParserPolicy.strict(), xml_limits=XmlLimits()) is not first
    twin = text_resource("document.xml", text)
    assert twin.to_xdm(xml_policy=XmlParserPolicy.strict(), xml_limits=limits) is not first


def test_xdm_xml_policy_refusal_propagates_after_an_allowed_parse():
    resource = text_resource("doctype.xml", '<!DOCTYPE root [<!ATTLIST root id CDATA "x">]><root/>')
    assert resource.to_xdm(xml_policy=XmlParserPolicy.protected()).root_element.name == "root"
    with pytest.raises(ResourcePolicyError, match="DOCTYPE"):
        resource.to_xdm(xml_policy=XmlParserPolicy.strict())


@pytest.mark.parametrize("limit", ["max_bytes", "max_depth", "max_elements"])
def test_xdm_enforces_each_xml_limit_even_after_an_unlimited_parse(limit):
    resource = text_resource("document.xml", "<root><child/></root>")
    assert resource.to_xdm().root_element.name == "root"
    with pytest.raises(ResourcePolicyError, match=limit):
        resource.to_xdm(xml_limits=XmlLimits(**{limit: 1}))


@pytest.mark.parametrize("name", ["max_entries", "max_entry_bytes", "max_total_bytes"])
@pytest.mark.parametrize(
    ("value", "error"), [(True, TypeError), (1.5, TypeError), (-1, ValueError)]
)
def test_limits_reject_invalid_values(name, value, error):
    arguments = dict.fromkeys(("max_entries", "max_entry_bytes", "max_total_bytes"), 0)
    arguments[name] = value
    with pytest.raises(error, match=name):
        ResourceBagLimits(**arguments)


def test_limits_are_frozen_and_slotted():
    limits = ResourceBagLimits(0, 0, 0)
    assert not hasattr(limits, "__dict__")
    with pytest.raises(FrozenInstanceError):
        limits.max_entries = 1


def test_bag_budgets_use_plain_underlying_integers():
    class MisleadingLimit(int):
        def __lt__(self, other):
            return False

        def __int__(self):
            return 100

        def __index__(self):
            return 100

        def __eq__(self, other):
            return True

        def __hash__(self):
            return 0

    limits = ResourceBagLimits(MisleadingLimit(1), MisleadingLimit(2), MisleadingLimit(2))
    assert all(
        type(value) is int
        for value in (limits.max_entries, limits.max_entry_bytes, limits.max_total_bytes)
    )
    assert limits == ResourceBagLimits(1, 2, 2)
    assert hash(limits) == hash(ResourceBagLimits(1, 2, 2))
    assert (
        ResourceBag([text_resource("first", "ab")], limits=limits).get("first").read_bytes()
        == b"ab"
    )
    with pytest.raises(ResourceLimitError, match="max_entry_bytes=2"):
        ResourceBag([text_resource("first", "abc")], limits=limits)
    with pytest.raises(ValueError, match="max_entries"):
        ResourceBagLimits(MisleadingLimit(-1), 0, 0)


def test_empty_bag_honors_zero_limits():
    assert ResourceBag().resources == ()
    assert ResourceBag(limits=ResourceBagLimits(0, 0, 0)).resources == ()
    empty_resource = text_resource("empty", "")
    bag = ResourceBag([empty_resource], limits=ResourceBagLimits(1, 0, 0))
    assert bag.get("empty").read_bytes() == b""


def test_admitted_resources_are_readable_at_all_bag_limits():
    resources = (text_resource("first", "a"), text_resource("second", "bc"))
    bag = ResourceBag(iter(resources), limits=ResourceBagLimits(2, 2, 3))
    assert bag.resources == resources
    assert bag.get("first").read_bytes() == b"a"
    with bag.get("second").materialize() as path:
        assert path.read_bytes() == b"bc"


@pytest.mark.parametrize(
    ("limits", "name"),
    [
        (ResourceBagLimits(1, 2, 3), "max_entries"),
        (ResourceBagLimits(2, 1, 3), "max_entry_bytes"),
        (ResourceBagLimits(2, 2, 2), "max_total_bytes"),
    ],
)
def test_bag_admission_rejects_one_over_each_limit(limits, name):
    with pytest.raises(ResourceLimitError, match=name):
        ResourceBag([text_resource("first", "a"), text_resource("second", "bc")], limits=limits)


def test_bag_lookup_normalizes_keys_and_validates_queries():
    original = text_resource("Dir/\N{FULLWIDTH LATIN CAPITAL LETTER D}ocument.XML", "original")
    entries = [original]
    bag = ResourceBag(entries)
    entries.clear()
    assert bag.resources == (original,)
    assert bag.get("dir/document.xml") is original
    with pytest.raises(KeyError):
        bag.get("unknown")
    with pytest.raises(ResourceUriError, match="dot segment"):
        bag.get("dir/\uff0e\uff0e/document.xml")
    with pytest.raises(FrozenInstanceError):
        bag.resources = ()


def test_bag_rejects_an_exact_duplicate_even_with_different_bytes():
    with pytest.raises(ResourceUriError, match="duplicate"):
        ResourceBag([text_resource("file", "first"), text_resource("file", "second")])


def test_bag_rejects_members_and_limits_outside_their_contracts():
    with pytest.raises(TypeError, match="PipelineResource"):
        ResourceBag([memory_source()])
    with pytest.raises(TypeError, match="ResourceBagLimits"):
        ResourceBag(limits=object())
    with pytest.raises(TypeError, match="PipelineResource"):
        ResourceBag().replace(memory_source())


def test_bag_rejects_subclass_limits_and_resources_on_admission_and_replace():
    class DerivedLimits(ResourceBagLimits):
        pass

    class DerivedResource(PipelineResource):
        def read_bytes(self):
            return b"not the payload counted at admission"

    resource = DerivedResource.from_bytes("file", b"x", origin=memory_source())
    with pytest.raises(TypeError, match="limits"):
        ResourceBag(limits=DerivedLimits(1, 1, 1))
    with pytest.raises(TypeError, match="resource"):
        ResourceBag([resource])
    with pytest.raises(TypeError, match="resource"):
        ResourceBag([text_resource("file", "old")]).replace(resource)


def test_replace_preserves_order_and_original_resource_and_updates_digest():
    first = text_resource("First.xml", "<before/>")
    second = text_resource("second", "other")
    bag = ResourceBag([first, second])
    replacement = text_resource("\N{FULLWIDTH LATIN CAPITAL LETTER F}irst.xml", "<after/>")
    updated = bag.replace(replacement)
    assert updated is not bag
    assert updated.get("first.xml") is replacement
    assert updated.resources == (replacement, second)
    assert updated.get("first.xml").sha256 == sha256(b"<after/>").hexdigest()
    assert updated.get("first.xml").to_xdm().root_element.name == "after"
    assert bag.resources == (first, second)
    assert bag.get("first.xml").sha256 == sha256(b"<before/>").hexdigest()
    assert bag.get("first.xml").to_xdm().root_element.name == "before"
    with pytest.raises(KeyError):
        bag.replace(text_resource("unknown", "new"))


@pytest.mark.parametrize(
    ("limits", "name"),
    [
        (ResourceBagLimits(2, 1, 3), "max_entry_bytes"),
        (ResourceBagLimits(2, 2, 2), "max_total_bytes"),
    ],
)
def test_replace_rechecks_budgets_and_leaves_original_bag_intact(limits, name):
    first = text_resource("first", "a")
    second = text_resource("second", "b")
    bag = ResourceBag([first, second], limits=limits)
    with pytest.raises(ResourceLimitError, match=name):
        bag.replace(text_resource("first", "ab"))
    assert bag.resources == (first, second)
    updated = bag.replace(text_resource("first", "z"))
    assert updated.get("first").read_bytes() == b"z"
    with pytest.raises(ResourceLimitError, match=name):
        updated.replace(text_resource("first", "ab"))


def test_zip_names_are_validated_before_admission_and_content_keeps_its_digest():
    origin = SourceRef("archive")
    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr("../secret", b"skip")
        archive.writestr("/absolute", b"skip")
        archive.writestr("part/document.xml", b"<document/>")
        archive.writestr("part/\N{FULLWIDTH LATIN CAPITAL LETTER D}ocument.xml", b"<other/>")
    with ZipFile(payload) as archive:
        traversal, absolute, valid, collision = archive.infolist()
        for member in (traversal, absolute):
            with pytest.raises(ResourceUriError):
                PipelineResource.from_bytes(member.filename, archive.read(member), origin=origin)
        resources = [
            PipelineResource.from_bytes(member.filename, archive.read(member), origin=origin)
            for member in (valid, collision)
        ]
    with pytest.raises(ResourceUriError, match="collision"):
        ResourceBag(resources)
    admitted = ResourceBag(resources[:1]).get("part/document.xml")
    assert admitted.sha256 == sha256(b"<document/>").hexdigest()
    assert admitted.origin is origin
