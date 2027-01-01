"""Read original values at an Expat start-tag byte position."""

import pytest

from pyxsd.dtd.errors import DTDLimitError, DTDSyntaxError


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-be", "iso-8859-1"])
def test_quoted_literals_are_bounded_by_the_tag(encoding):
    from pyxsd.dtd.raw_attributes import read_raw_attributes

    prefix = "<outer>é"
    tag = """<r a = 'é> &amp; &#32;' b="  two  " />"""
    data = (prefix + tag).encode(encoding) + b"\xff"
    offset = len(prefix.encode(encoding))
    size = len(data) - offset - 1
    result = read_raw_attributes(data, offset, encoding=encoding, max_bytes=size)
    assert [(a.name, a.value) for a in result] == [("a", "é> &amp; &#32;"), ("b", "  two  ")]
    with pytest.raises(DTDLimitError, match="max_expanded_bytes"):
        read_raw_attributes(data, offset, encoding=encoding, max_bytes=size - 1)


@pytest.mark.parametrize("source", [b"<r", b"<r a=1>", b"<r a='oops>", b"bad>", b"<r a='a'b='b'>"])
def test_malformed_tags_are_not_partial_evidence(source):
    from pyxsd.dtd.raw_attributes import read_raw_attributes

    with pytest.raises(DTDSyntaxError):
        read_raw_attributes(source, 0, encoding="utf-8")


def test_empty_tag_and_big_endian_bom():
    from pyxsd.dtd.raw_attributes import read_raw_attributes

    assert read_raw_attributes(b"\xfe\xff" + "<r>".encode("utf-16-be"), 2, encoding="UTF-16") == ()
