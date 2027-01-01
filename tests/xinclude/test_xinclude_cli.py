import json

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
