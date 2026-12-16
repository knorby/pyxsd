"""The package reader admits logical entries and never extracts archives."""

import zipfile
from array import array
from dataclasses import FrozenInstanceError
from hashlib import sha256
from io import BytesIO
from stat import S_IFLNK
from struct import pack_into
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from pyxsd.formats.package import PackageContents, PackageError, PackageLimitError, PackageLimits
from pyxsd.pipeline import ResourceBagLimits, SourceRef
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy


def zip_bytes(entries, *, compression=ZIP_STORED):
    stream = BytesIO()
    with ZipFile(stream, "w", compression=compression) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return stream.getvalue()


def change_headers(data, *, local=None, central=None):
    """Replace fields at offsets in the fixture's local and central headers."""
    result = bytearray(data)
    for start, fields in ((0, local), (data.index(b"PK\x01\x02"), central)):
        for offset, fmt, value in fields or ():
            pack_into("<" + fmt, result, start + offset, value)
    return bytes(result)


@pytest.fixture
def no_extraction(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("format adapters must not extract package files")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ZipFile, "extract", forbidden)
    monkeypatch.setattr(ZipFile, "extractall", forbidden)
    yield
    assert not list(tmp_path.iterdir())


def assert_rejected(data, expected_error=PackageError, *, limits=None, read=None):
    mutable = bytearray(data)
    with pytest.raises(expected_error):
        contents = PackageContents.from_bytes(mutable, limits=limits)
        if read is not None:
            contents.read(read)
    assert mutable == data


@pytest.mark.parametrize("wrap", [bytes, bytearray, memoryview])
def test_package_entries_and_resources_preserve_bytes_and_digest(wrap, no_extraction):
    data = zip_bytes(
        [("word/document.xml", b"<doc/>"), ("word/asset.blob", b""), ("word/styles.xml", b"<s/>")],
        compression=ZIP_DEFLATED,
    )
    contents = PackageContents.from_bytes(wrap(data), media_type="application/zip")
    assert contents.media_type == "application/zip"
    assert contents.archive_sha256 == sha256(data).hexdigest()
    main, asset, styles = contents.entries
    assert contents.entry(main.name) is main
    assert len(contents.read(main.name)) == main.uncompressed_size == 6
    assert main.compressed_size > 0 and main.compression_method == ZIP_DEFLATED
    assert main.media_type == "application/xml"
    assert main.sha256 == sha256(b"<doc/>").hexdigest()
    assert asset.read() == b""
    assert contents.resolve(styles.name, "./document.xml") == main.name
    prefix = f"package/{contents.archive_sha256}"
    bag = contents.resource_bag()
    assert tuple(resource.uri for resource in bag.resources) == tuple(
        f"{prefix}/{entry.name}" for entry in contents.entries
    )
    document = bag.get(f"{prefix}/{main.name}")
    assert document.read_bytes() == b"<doc/>"
    assert document.origin == SourceRef(document.uri, document.uri, main.sha256)
    assert asset.media_type == "application/octet-stream"
    with pytest.raises(FrozenInstanceError):
        main.name = "other"


def test_mutable_input_is_snapshotted():
    data = bytearray(zip_bytes([("entry", b"original")]))
    contents = PackageContents.from_bytes(data)
    data[:] = b""
    assert contents.media_type is None
    assert contents.read("entry") == b"original"


def test_safe_directories_are_not_parts_and_count_toward_the_budget():
    data = zip_bytes([("word/", b""), ("word/part.xml", b"<p/>")])
    assert [entry.name for entry in PackageContents.from_bytes(data).entries] == ["word/part.xml"]
    assert_rejected(data, PackageLimitError, limits=PackageLimits(max_entries=1))


def test_directory_markers_cannot_contain_data(no_extraction):
    assert_rejected(zip_bytes([("word/", b"not a directory")]))


def test_counts_actual_entries_before_constructing_the_zip_index(monkeypatch, no_extraction):
    data = bytearray(zip_bytes([("first", b""), ("second", b"")]))
    end = data.index(b"PK\x05\x06")
    pack_into("<HH", data, end + 8, 1, 1)

    def no_index(*args, **kwargs):
        pytest.fail("the counted central directory exceeds the budget")

    monkeypatch.setattr(ZipFile, "__init__", no_index)
    assert_rejected(data, PackageLimitError, limits=PackageLimits(max_entries=1))


@pytest.mark.parametrize(
    "record,offset,fmt,value",
    [
        (b"PK\x05\x06", 20, "H", 999),
        (b"PK\x05\x06", 4, "H", 1),
        (b"PK\x05\x06", 12, "I", 999_999),
        (b"PK\x01\x02", 0, "4s", b"junk"),
        (b"PK\x01\x02", 32, "H", 1000),
        (b"PK\x01\x02", 34, "H", 1),
        (b"PK\x01\x02", 42, "I", 999_999),
        (b"PK\x01\x02", 20, "II", (1000, 1000)),
    ],
)
def test_rejects_malformed_zip_record_boundaries(record, offset, fmt, value, no_extraction):
    data = bytearray(zip_bytes([("first", b"first")]))
    values = value if isinstance(value, tuple) else (value,)
    pack_into("<" + fmt, data, data.index(record) + offset, *values)
    assert_rejected(data)


def test_accepts_small_zip64_archives_and_rejects_invalid_zip64_metadata(
    monkeypatch, no_extraction
):
    with monkeypatch.context() as patch:
        patch.setattr(zipfile, "ZIP64_LIMIT", 1)
        data = zip_bytes([("part.xml", b"<root/>")])
    assert PackageContents.from_bytes(data).read("part.xml") == b"<root/>"
    for record, offset, fmt in ((b"PK\x06\x07", 4, "I"), (b"PK\x06\x06", 4, "Q")):
        malformed = bytearray(data)
        pack_into("<" + fmt, malformed, malformed.index(record) + offset, 2)
        assert_rejected(malformed)


def test_rejects_relocated_zip64_directory_before_indexing(monkeypatch, no_extraction):
    with monkeypatch.context() as patch:
        patch.setattr(zipfile, "ZIP64_LIMIT", 1)
        data = zip_bytes([("first", b"a"), ("second", b"b"), ("third", b"c")])
    assert_rejected(data, PackageLimitError, limits=PackageLimits(max_entries=2))

    def no_index(*args, **kwargs):
        pytest.fail("a displaced ZIP64 end record must be rejected before ZIP indexing")

    monkeypatch.setattr(ZipFile, "__init__", no_index)
    relocated = b"prefix" + data
    assert_rejected(relocated, limits=PackageLimits(max_entries=3))
    assert_rejected(relocated, limits=PackageLimits(max_entries=2))


@pytest.mark.parametrize(
    "zip64,signature,field_offset,fmt",
    [(False, b"PK\x05\x06", 16, "I"), (True, b"PK\x06\x06", 48, "Q")],
    ids=["zip", "zip64"],
)
def test_preflight_rejects_inconsistent_directory_offsets(
    zip64, signature, field_offset, fmt, monkeypatch, no_extraction
):
    with monkeypatch.context() as patch:
        if zip64:
            patch.setattr(zipfile, "ZIP64_LIMIT", 1)
        data = bytearray(zip_bytes([("part.xml", b"<root/>")]))
    central = data.index(b"PK\x01\x02")
    pack_into("<" + fmt, data, data.index(signature) + field_offset, central + 1)

    def no_index(*args, **kwargs):
        pytest.fail("inconsistent ZIP directory offsets must be rejected before ZIP indexing")

    monkeypatch.setattr(ZipFile, "__init__", no_index)
    assert_rejected(data)


def test_index_rechecks_the_number_of_parsed_entries(monkeypatch, no_extraction):
    data = zip_bytes([("first", b"a")])
    larger = zip_bytes([("first", b"a"), ("second", b"b"), ("third", b"c")])
    with ZipFile(BytesIO(larger)) as archive:
        infos = archive.infolist()
    monkeypatch.setattr(ZipFile, "infolist", lambda archive: infos)

    assert_rejected(data, PackageLimitError, limits=PackageLimits(max_entries=2))


def test_rejects_bad_utf8_in_central_directory(no_extraction):
    data = change_headers(
        zip_bytes([("file", b"data")]), central=[(8, "H", 0x800), (46, "4s", b"\xffile")]
    )
    assert_rejected(data)


def test_requires_one_of_the_declared_byte_buffers():
    with pytest.raises(TypeError, match="bytes"):
        PackageContents.from_bytes(array("B", zip_bytes([])))


@pytest.mark.parametrize(
    "name",
    [
        "/root",
        "../parent",
        "word/../parent",
        "word//entry",
        "word/./entry",
        "word\\file",
        "C:/drive",
        "word/\uff0e\uff0e/file",
        "word/a?b",
        "word/a#b",
    ],
)
def test_unsafe_names_are_refused(name, no_extraction):
    assert_rejected(zip_bytes([(name, b"data")]))


@pytest.mark.parametrize("name", [b"\0ile", b"fi\0e"])
def test_nul_names_are_refused_before_zipfile_can_truncate_them(name, no_extraction):
    data = change_headers(zip_bytes([("file", b"data")]), central=[(46, "4s", name)])
    assert_rejected(data)


def test_empty_names_are_refused(no_extraction):
    data = bytearray(zip_bytes([("x", b"data")]))
    central = data.index(b"PK\x01\x02")
    pack_into("<H", data, central + 28, 0)
    del data[central + 46]
    end = data.index(b"PK\x05\x06")
    pack_into("<I", data, end + 12, 46)
    assert_rejected(data)


@pytest.mark.parametrize("names", [("File", "file"), ("café", "cafe\u0301"), ("doc", "doc")])
def test_duplicate_names_are_refused(names, no_extraction):
    if names[0] == names[1]:
        with pytest.warns(UserWarning, match="Duplicate name"):
            data = zip_bytes((name, b"data") for name in names)
    else:
        data = zip_bytes((name, b"data") for name in names)
    assert_rejected(data)


def test_link_entries_are_refused(no_extraction):
    link = ZipInfo("link")
    link.create_system = 3
    link.external_attr = (S_IFLNK | 0o777) << 16
    assert_rejected(zip_bytes([(link, b"destination")]))


@pytest.mark.parametrize(
    "locals_,central",
    [
        ([(6, "H", 1)], [(8, "H", 1)]),
        ([(6, "H", 1)], []),
        ([], [(10, "H", 99)]),
        ([], [(20, "I", 0)]),
        ([(30, "4s", b"else")], []),
    ],
    ids=["encrypted", "local-encryption", "unknown-method", "missing-data", "different-name"],
)
def test_unsafe_zip_metadata_is_refused(locals_, central, no_extraction):
    data = change_headers(zip_bytes([("file", b"data")]), local=locals_, central=central)
    assert_rejected(data)


@pytest.mark.parametrize(
    "limit",
    [
        PackageLimits(max_archive_bytes=1),
        PackageLimits(max_entries=1),
        PackageLimits(max_entry_bytes=3),
        PackageLimits(max_total_bytes=6),
    ],
)
def test_package_budgets_are_applied_before_reading(limit, no_extraction):
    assert_rejected(
        zip_bytes([("one", b"1234"), ("two", b"5678")]), PackageLimitError, limits=limit
    )


def test_ratio_budget_is_applied_to_deflated_members(no_extraction):
    data = zip_bytes([("file", b"\0" * 4096)], compression=ZIP_DEFLATED)
    assert_rejected(data, PackageLimitError, limits=PackageLimits(max_ratio=2))


@pytest.mark.parametrize("changes", [(16, "I", 0), (24, "I", 3), (24, "I", 5)])
def test_bad_crc_and_declared_size_fail_on_lazy_read(changes, no_extraction):
    data = zip_bytes([("file", b"data")], compression=ZIP_DEFLATED)
    data = change_headers(data, central=[changes])
    assert PackageContents.from_bytes(data).entries[0].name == "file"
    assert_rejected(data, read="file")


def test_malformed_deflate_fails_on_lazy_read(no_extraction):
    data = bytearray(zip_bytes([("file", b"data")], compression=ZIP_DEFLATED))
    data[34] = 7  # Invalid deflate block type.
    assert PackageContents.from_bytes(data).entries[0].name == "file"
    assert_rejected(data, read="file")


def test_truncated_deflate_fails_on_lazy_read(no_extraction):
    data = change_headers(
        zip_bytes([("file", b"data")], compression=ZIP_DEFLATED), central=[(20, "I", 1)]
    )
    entry = PackageContents.from_bytes(data).entry("file")
    with pytest.raises(PackageError, match="deflate boundary"):
        entry.read()


@pytest.mark.parametrize(
    "updates",
    [
        {"max_archive_bytes": True},
        {"max_entry_bytes": 0},
        {"max_entries": 1.5},
        {"max_total_bytes": -1},
        {"max_xml_bytes": None},
        {"max_xml_depth": False},
        {"max_ratio": True},
        {"max_ratio": 0.5},
        {"max_ratio": float("inf")},
        {"max_ratio": float("nan")},
        {"max_ratio": "100"},
    ],
)
def test_invalid_limits_are_refused(updates):
    with pytest.raises(ValueError):
        PackageLimits(**updates)


def test_limits_and_entries_at_their_inclusive_bounds():
    data = zip_bytes([("file", b"data"), ("empty", b"")])
    limits = PackageLimits(
        max_archive_bytes=len(data),
        max_entries=2,
        max_entry_bytes=4,
        max_total_bytes=4,
        max_ratio=1,
    )
    assert PackageContents.from_bytes(data, limits=limits).read("file") == b"data"


def test_extensionless_part_name_is_not_a_media_type_hint():
    package = PackageContents.from_bytes(zip_bytes([("png", b"not a PNG")]))
    assert package.entry("png").media_type == "application/octet-stream"


def test_bag_can_apply_a_tighter_budget():
    contents = PackageContents.from_bytes(zip_bytes([("a", b"abc")]))
    with pytest.raises(PackageLimitError, match="max_entry_bytes"):
        contents.resource_bag(limits=ResourceBagLimits(1, 2, 3))


def test_resolution_is_relative_to_the_source_part():
    contents = PackageContents.from_bytes(
        zip_bytes([("a/source.xml", b"<s/>"), ("target.xml", b"<t/>")])
    )
    assert contents.resolve("a/source.xml", "../target.xml") == "target.xml"
    assert contents.resolve("", "target.xml") == "target.xml"
    for reference in ("../../target.xml", "/target.xml", "https://example.test/x", "missing.xml"):
        with pytest.raises(PackageError):
            contents.resolve("a/source.xml", reference)
    with pytest.raises(PackageError):
        contents.entry("missing.xml")
    with pytest.raises(PackageError):
        contents.resolve("../base.xml", "target.xml")


def test_xml_retains_original_bytes_and_logical_base_uri():
    data = '<?xml version="1.0" encoding="UTF-16"?><r>é</r>'.encode("utf-16")
    contents = PackageContents.from_bytes(zip_bytes([("part.xml", data)]))
    entry = contents.entry("part.xml")
    document = entry.as_xdm(xml_policy=XmlParserPolicy.strict(), xml_limits=XmlLimits())
    assert document.root_element.string_value == "é"
    assert document.source_index.content == data
    assert document.document_uri == f"package/{contents.archive_sha256}/part.xml"


def test_explicit_xml_policy_cannot_enable_dtds():
    package = PackageContents.from_bytes(zip_bytes([("root.xml", b"<!DOCTYPE root><root/>")]))
    with pytest.raises(ValueError, match="strict"):
        package.entry("root.xml").as_xdm(xml_policy=XmlParserPolicy.default())


@pytest.mark.parametrize(
    "payload,limits,requested,error",
    [
        (b"<r>", PackageLimits(), None, PackageError),
        (b"<!DOCTYPE r><r/>", PackageLimits(), None, PackageError),
        (b"<r/>", PackageLimits(max_xml_bytes=3), None, PackageLimitError),
        (b"<r><a/></r>", PackageLimits(max_xml_depth=1), None, PackageLimitError),
        (b"<r/>", PackageLimits(), XmlLimits(max_bytes=3), PackageLimitError),
        (b"<r><a/></r>", PackageLimits(), XmlLimits(max_depth=1), PackageLimitError),
        (b"<r><a/></r>", PackageLimits(), XmlLimits(max_elements=1), PackageLimitError),
        (
            b"<r><a/></r>",
            PackageLimits(max_xml_depth=1),
            XmlLimits(max_depth=10),
            PackageLimitError,
        ),
    ],
)
def test_rejects_malformed_unsafe_or_over_budget_xml(
    payload, limits, requested, error, no_extraction
):
    data = bytearray(zip_bytes([("part.xml", payload)]))
    original = bytes(data)
    with pytest.raises(error):
        PackageContents.from_bytes(data, limits=limits).entry("part.xml").as_xdm(
            xml_limits=requested,
        )
    assert data == original
