"""Inspection of inline CSS declaration lists via pyxsd.css."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import FrozenInstanceError

import pytest

from pyxsd import lexical_attribute
from pyxsd.schemaless import parse_xml


def test_declaration_recovery():
    from pyxsd import css

    text = "--MiX:1;\nbad;\n--MiX:2!important; fill:red; fill:blue"
    result = css.inspect_declarations(text)
    assert result.source == text
    assert [(d.name, d.value, d.important) for d in result.declarations] == [
        ("--MiX", "1", False),
        ("--MiX", "2", True),
        ("fill", "red", False),
        ("fill", "blue", False),
    ]
    assert [(i.line, i.column) for i in result.issues] == [(2, 4)]
    assert result.declarations[1].line == 3
    assert result.issues[0].code == "invalid"
    assert result.issues[0].message
    assert css.inspect_declarations("/* only */").declarations == ()
    assert css.inspect_declarations("@media print {}").issues[0].code == "unexpected-rule"


def test_unexpected_rule_kinds_and_positions():
    from pyxsd import css

    result = css.inspect_declarations("@media print {}\n.sel { fill: red }")
    assert result.declarations == ()
    assert [i.code for i in result.issues] == ["unexpected-rule", "unexpected-rule"]
    assert [(i.line, i.column) for i in result.issues] == [(1, 1), (2, 1)]
    assert "@media" in result.issues[0].message
    assert result.issues[1].message


def test_nested_value_token_errors_reported_alongside_declarations():
    from pyxsd import css

    bad_url = css.inspect_declarations("fill:url(bad value); stroke:red")
    assert [d.name for d in bad_url.declarations] == ["fill", "stroke"]
    assert bad_url.declarations[1].value == "red"
    assert [(i.code, i.line, i.column) for i in bad_url.issues] == [("bad-url", 1, 6)]
    assert bad_url.issues[0].message

    mixed = css.inspect_declarations("fill: var(--x, url(bad value)); bad;\nstroke: red")
    assert [d.name for d in mixed.declarations] == ["fill", "stroke"]
    assert [(i.code, i.line, i.column) for i in mixed.issues] == [
        ("bad-url", 1, 16),
        ("invalid", 1, 36),
    ]

    nested_block = css.inspect_declarations("transform: translate([a=url(bad value)]); opacity: 1")
    assert [d.name for d in nested_block.declarations] == ["transform", "opacity"]
    assert [(i.code, i.line, i.column) for i in nested_block.issues] == [("bad-url", 1, 25)]


def test_value_whitespace_and_important_preserved():
    from pyxsd import css

    text = "color: red ; background : url( a.png ) ! important ;\n--Custom: var(--x, 1)"
    result = css.inspect_declarations(text)
    assert result.issues == ()
    assert [(d.name, d.value, d.important) for d in result.declarations] == [
        ("color", " red ", False),
        ("background", " url(a.png) ", True),
        ("--Custom", " var(--x, 1)", False),
    ]


def test_records_are_frozen_slotted_and_positional():
    from pyxsd import css

    issue = css.CssIssue("invalid", "bad", 1, 2)
    decl = css.Declaration("fill", "red", False, 1, 1)
    listing = css.DeclarationList("fill:red", (decl,), (issue,))
    assert (listing.source, listing.declarations, listing.issues) == (
        "fill:red",
        (decl,),
        (issue,),
    )
    for record, field_name in ((issue, "line"), (decl, "value"), (listing, "source")):
        assert not hasattr(record, "__dict__")
        with pytest.raises(FrozenInstanceError):
            setattr(record, field_name, 99)


def test_lexical_attribute_integration():
    from pyxsd import css

    doc = parse_xml(b'<rect style="fill:red; stroke:blue!important"/>')
    style = lexical_attribute(doc.root, "style")
    assert style is not None
    result = css.inspect_declarations(style)
    assert [(d.name, d.value, d.important) for d in result.declarations] == [
        ("fill", "red", False),
        ("stroke", "blue", True),
    ]
    bare = parse_xml(b"<rect/>")
    assert lexical_attribute(bare.root, "style") is None


def test_css_module_imports_stay_lazy():
    code = (
        "import sys\n"
        "import pyxsd.css as css\n"
        "assert 'tinycss2' not in sys.modules and 'cssselect2' not in sys.modules\n"
        "css.inspect_declarations('fill:red')\n"
        "assert 'tinycss2' in sys.modules and 'cssselect2' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
