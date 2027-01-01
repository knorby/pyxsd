"""Verify the XMLTS download boundary without network access."""

import hashlib
import io
import stat
import zipfile

import pytest
from tests.xmlts import support


def archive(*names):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        for name in names:
            z.writestr(name, b"content")
    return stream.getvalue()


def test_verify_before_extract(tmp_path):
    data = archive("xmlconf/xmlconf.xml")
    with pytest.raises(ValueError, match="SHA-256"):
        support.extract(data, tmp_path, support.DIGEST)
    assert not list(tmp_path.iterdir())
    support.extract(data, tmp_path, hashlib.sha256(data).hexdigest())
    assert (tmp_path / "xmlconf/xmlconf.xml").read_bytes() == b"content"


@pytest.mark.parametrize(
    "bad", ["../escape", "/abs", "C:/abs", r"..\escape", "xmlconf/../../escape"]
)
def test_unsafe_paths_rejected_before_writing(tmp_path, bad):
    data = archive("ok", bad)
    with pytest.raises(ValueError, match="unsafe"):
        support.extract(data, tmp_path, hashlib.sha256(data).hexdigest())
    assert not list(tmp_path.iterdir())


def test_links_and_duplicates_rejected(tmp_path):
    info = zipfile.ZipInfo("link")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.warns(UserWarning, match="Duplicate"):
        duplicate = archive("x", "x")
    for data in (archive(info), duplicate):
        with pytest.raises(ValueError, match="unsafe"):
            support.extract(data, tmp_path, hashlib.sha256(data).hexdigest())
    assert not list(tmp_path.iterdir())


def test_absent_cache_is_optional(tmp_path):
    assert support.cases(tmp_path) == []


def test_edition_and_exclusion_selection():
    assert (
        dict.fromkeys(
            (
                "invalid--002",
                "ibm-invalid-P49-ibm49i01.xml",
                "ibm-invalid-P50-ibm50i01.xml",
                "ibm-invalid-P51-ibm51i01.xml",
            ),
            "proper-group-pe-nesting",
        )
        == support.EXCLUSIONS
    )
    for name in ("invalid--005", "invalid--006", "valid-group"):
        assert support.selected(
            {"ID": name, "TYPE": "valid" if name == "valid-group" else "invalid"}
        )
    for attrs in (
        {"EDITION": "1 2 3 4"},
        {"RECOMMENDATION": "XML1.1"},
        {"VERSION": "1.1"},
        {"TYPE": "error"},
        {"RECOMMENDATION": "NS1.0"},
        {"ID": "invalid--002"},
    ):
        assert not support.selected({"TYPE": "invalid", "ID": "sample", **attrs})
