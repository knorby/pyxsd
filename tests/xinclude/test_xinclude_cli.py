import json
import os

import pytest

from pyxsd.__main__ import main
from pyxsd.xinclude import Source, compose

XI = "http://www.w3.org/2001/XInclude"


def test_explicit_cli_matches_python(tmp_path, capsysbinary):
    book = tmp_path / "book.xml"
    chapter = tmp_path / "chapter.xml"
    xml = f'<book xmlns:xi="{XI}"><xi:include href="chapter.xml"/></book>'.encode()
    book.write_bytes(xml)
    chapter.write_bytes(b"<chapter/>")
    args = [str(book), "--version", "1.1"]
    assert main(["xinclude", "inspect", *args]) == 0
    assert json.loads(capsysbinary.readouterr().out)[0]["href"] == "chapter.xml"
    assert main(["xinclude", "compose", *args]) == 1
    assert capsysbinary.readouterr().out == b""
    assert main(["xinclude", "compose", *args, "--source-root", str(tmp_path)]) == 0
    expected = compose(
        Source(xml, book.as_uri()), version="1.1", resources={chapter.as_uri(): b"<chapter/>"}
    )
    assert capsysbinary.readouterr().out == expected.to_bytes()


def test_cli_failure_does_not_publish_partial_xml(tmp_path, capsysbinary):
    book = tmp_path / "book.xml"
    book.write_text(f'<book xmlns:xi="{XI}"><xi:include href="missing"/></book>')
    output = tmp_path / "output.xml"
    output.write_bytes(b"previous")
    assert main(["xinclude", "compose", str(book), "--version", "1.0", "-o", str(output)]) == 1
    assert output.read_bytes() == b"previous"
    capture = capsysbinary.readouterr()
    assert not capture.out
    assert b"resource-unavailable" in capture.err


def test_cli_can_publish_fallback_with_no_source_root(tmp_path, capsysbinary):
    book = tmp_path / "book"
    book.write_text(
        f'<book xmlns:xi="{XI}"><xi:include href="missing"><xi:fallback>'
        "<safe/></xi:fallback></xi:include></book>"
    )
    assert main(["xinclude", "compose", str(book), "--version", "1.1"]) == 0
    assert b"<safe" in capsysbinary.readouterr().out


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFOs")
def test_cli_confined_reader_does_not_read_fifo(tmp_path, capsysbinary):
    os.mkfifo(tmp_path / "pipe")
    book = tmp_path / "book"
    book.write_text(
        f'<book xmlns:xi="{XI}"><xi:include href="pipe"><xi:fallback>'
        "<safe/></xi:fallback></xi:include></book>"
    )
    assert (
        main(["xinclude", "compose", str(book), "--version", "1.1", "--source-root", str(tmp_path)])
        == 0
    )
    assert b"<safe" in capsysbinary.readouterr().out


def test_cli_no_root_no_secondary_reads(tmp_path, capsysbinary):
    root = tmp_path / "root"
    root.mkdir()
    source = root / "book"
    sibling = tmp_path / "outside"
    sibling.write_bytes(b"<outside/>")
    (root / "link").symlink_to(sibling)
    for href in ("../outside", "link", "https://books.example/unused"):
        source.write_text(
            f'<book xmlns:xi="{XI}"><xi:include href="{href}"><xi:fallback><safe/></xi:fallback></xi:include></book>'
        )
        assert (
            main(
                ["xinclude", "compose", str(source), "--version", "1.1", "--source-root", str(root)]
            )
            == 0
        )
        assert b"<safe" in capsysbinary.readouterr().out


def test_cli_writes_nested_file_composition(tmp_path):
    book = tmp_path / "book"
    (tmp_path / "chapters").mkdir()
    (tmp_path / "chapters" / "intro").write_bytes(b"<intro/>")
    book.write_text(f'<book xmlns:xi="{XI}"><xi:include href="chapters/intro"/></book>')
    output = tmp_path / "result"
    args = [str(book), "--version", "1.1", "--source-root", str(tmp_path)]
    assert main(["xinclude", "compose", *args, "--output", str(output)]) == 0
    assert b"<intro" in output.read_bytes()


@pytest.mark.parametrize("href", [".", "%00name", "chapters"])
def test_cli_confined_reader_rejects_non_file_targets(tmp_path, capsysbinary, href):
    book = tmp_path / "book"
    (tmp_path / "chapters").mkdir()
    book.write_text(
        f'<book xmlns:xi="{XI}"><xi:include href="{href}"><xi:fallback>'
        "<safe/></xi:fallback></xi:include></book>"
    )
    args = [str(book), "--version", "1.1", "--source-root", str(tmp_path)]
    assert main(["xinclude", "compose", *args]) == 0
    assert b"<safe" in capsysbinary.readouterr().out


def test_cli_reports_no_local_authority_when_platform_cannot_confine(
    tmp_path, capsysbinary, monkeypatch
):
    book = tmp_path / "book"
    book.write_bytes(b"<book/>")
    monkeypatch.setattr(os, "supports_dir_fd", set())
    assert (
        main(["xinclude", "compose", str(book), "--version", "1.1", "--source-root", str(tmp_path)])
        == 1
    )
    assert b"unsupported-platform" in capsysbinary.readouterr().err


def test_cli_inspection_redacts_uri_credentials_and_query(tmp_path, capsysbinary):
    book = tmp_path / "book"
    book.write_text(
        f'<book xmlns:xi="{XI}"><xi:include href="https://u:p@example.test/doc?token=opaque"/>'
        '<xi:include href="https://[malformed"/><xi:include xpointer="part"/></book>'
    )
    assert main(["xinclude", "inspect", str(book), "--version", "1.1"]) == 0
    observations = json.loads(capsysbinary.readouterr().out)
    assert [item["href"] for item in observations] == [
        "https://example.test/doc?redacted",
        "<invalid URI>",
        None,
    ]


def test_cli_reports_missing_primary_input(tmp_path, capsysbinary):
    assert main(["xinclude", "compose", str(tmp_path / "missing"), "--version", "1.1"]) == 1
    result = capsysbinary.readouterr()
    assert not result.out
    assert b"could not read input" in result.err
