from __future__ import annotations

import socket
import urllib.request
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from pyxsd import css


def test_literal_references():
    source = (
        r'@import url("a.css"); @import "b.css"; @unknown {'
        r'p { fill:var(--paint,u\72l(#g)); content:"url(fake)"; /*url(x)*/ }}'
    )
    s = css.inspect_stylesheet(source)
    assert s.source == source and s.encoding is None
    assert [r.name for r in s.rules] == ["import", "import", "unknown"]
    assert [(r.kind, r.href) for r in s.references] == [
        ("import", "a.css"),
        ("import", "b.css"),
        ("url", "#g"),
    ]
    assert s.rules[0].content is None and s.rules[-1].content
    assert s.issues == ()
    assert css.inspect_stylesheet("p{}").rules[0].kind == "qualified-rule"
    assert css.inspect_stylesheet("p{} broken").issues[0].line == 1


def test_byte_precedence():
    raw = b'@charset "ISO-8859-1";p{content:"\x80"}'
    s = css.inspect_stylesheet(raw)
    assert s.encoding == "windows-1252" and "\u20ac" in s.rules[-1].content
    assert s.source == raw
    assert css.inspect_stylesheet(raw, protocol_encoding="utf-8").encoding == "utf-8"
    bom = css.inspect_stylesheet(b"\xef\xbb\xbf" + raw, protocol_encoding="latin1")
    assert bom.encoding == "utf-8" and "\ufffd" in bom.rules[-1].content
    assert css.inspect_stylesheet(b"p{}").encoding == "utf-8"


def test_inert_resources(monkeypatch: pytest.MonkeyPatch):
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("CSS inspection must not perform I/O")

    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)

    s = css.inspect_stylesheet('@import "https://example.invalid/a";p{fill:url(file:///paint)}')
    assert [r.href for r in s.references] == [
        "https://example.invalid/a",
        "file:///paint",
    ]
    bad = css.inspect_stylesheet("p{fill:url(bad value)}")
    assert bad.issues and bad.references == ()


def test_protocol_encoding_ignored_for_text():
    s = css.inspect_stylesheet("p { color: red }", protocol_encoding="latin1")
    assert s.encoding is None and s.source == "p { color: red }"
    assert s.rules == (css.Rule("qualified-rule", None, "p ", " color: red ", 1, 1),)


def test_import_targets_consumed_once():
    s = css.inspect_stylesheet(
        "@import url(a.css);\n"
        '@import url( "b.css" );\n'
        '@import url("c" /*note*/);\n'
        '@import "d.css" screen, url(other.css);\n'
        "@import url(a.css);\n"
    )
    assert [(r.kind, r.href, r.line) for r in s.references] == [
        ("import", "a.css", 1),
        ("import", "b.css", 2),
        ("import", "c", 3),
        ("import", "d.css", 4),
        ("url", "other.css", 4),
        ("import", "a.css", 5),
    ]

    # No literal target, or non-literal url() target: nothing to consume.
    none_s = css.inspect_stylesheet(
        "@import ;\n"
        "@import screen;\n"
        "@import var(--sheet) url(extra.css);\n"
        '@import url("a" "b");\n'
        "@import url(bad value);\n"
        '@import "c.css" { p { x: url(inblock) } }'
    )
    assert [(r.kind, r.href) for r in none_s.references] == [
        ("url", "extra.css"),
        ("import", "c.css"),
        ("url", "inblock"),
    ]
    assert [(i.code, i.line) for i in none_s.issues] == [("bad-url", 5)]


def test_url_functions_blocks_and_order():
    s = css.inspect_stylesheet(
        'p { a: url(); b: url( "x" ); c: url("a" "b"); '
        "grid-area: [a url(x)]; transform: translate(url(y)); "
        "z: url(../img.png); w: url(../img.png) } broken"
    )
    assert [(r.kind, r.href) for r in s.references] == [
        ("url", ""),
        ("url", "x"),
        ("url", "x"),
        ("url", "y"),
        ("url", "../img.png"),
        ("url", "../img.png"),
    ]
    positions = [(r.line, r.column) for r in s.references]
    assert positions == sorted(positions)
    assert s.rules[0].prelude == "p " and s.rules[0].line == 1 and s.rules[0].column == 1
    assert [i.code for i in s.issues] == ["invalid"]


def test_nested_prelude_error_keeps_rule():
    s = css.inspect_stylesheet("p [href=url(bad value)] { color: red }\n/*c*/ broken")
    assert len(s.rules) == 1 and s.rules[0].kind == "qualified-rule"
    assert [(i.code, i.line) for i in s.issues] == [("bad-url", 1), ("invalid", 2)]
    assert s.issues[0].line < s.issues[1].line


def test_records_are_immutable():
    rule = css.Rule("at-rule", "import", " 'a.css'", None, 1, 1)
    ref = css.Reference("import", "a.css", 1, 9)
    sheet = css.Stylesheet("a", None, (rule,), (ref,), ())
    with pytest.raises(FrozenInstanceError):
        rule.kind = "qualified-rule"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        ref.href = "b.css"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        sheet.encoding = "utf-8"  # type: ignore[misc]
