"""Adapter around tinycss2 block-content parsing for declaration lists."""

from __future__ import annotations

from pyxsd.css._model import CssIssue, Declaration, DeclarationList


def inspect_declarations(text: str) -> DeclarationList:
    """Inspect a CSS declaration list such as a ``style`` attribute value.

    Parses *text* with tinycss2 in CSS error-recovery mode. Returns
    declarations in source order with duplicates preserved, custom-property
    case retained, ``!important`` reported separately, and serialized value
    component values (serialization may normalize token spelling). The
    original *text* is retained on ``result.source``.

    Malformed items are reported in ``result.issues`` alongside usable
    declarations; qualified rules and at-rules inside a declaration list are
    reported with code ``"unexpected-rule"``. Comments and top-level
    whitespace are ignored. No cascade, resource loading, or property-value
    validation is performed.
    """
    import tinycss2

    declarations: list[Declaration] = []
    issues: list[CssIssue] = []
    for node in tinycss2.parse_blocks_contents(text):
        kind = node.type
        if kind in ("whitespace", "comment"):
            continue
        if kind == "declaration":
            declarations.append(
                Declaration(
                    node.name,
                    tinycss2.serialize(node.value),
                    bool(node.important),
                    node.source_line,
                    node.source_column,
                )
            )
        elif kind == "error":
            issues.append(CssIssue(node.kind, node.message, node.source_line, node.source_column))
        elif kind == "at-rule":
            issues.append(
                CssIssue(
                    "unexpected-rule",
                    f"unexpected at-rule @{node.at_keyword} in declaration list",
                    node.source_line,
                    node.source_column,
                )
            )
        else:
            issues.append(
                CssIssue(
                    "unexpected-rule",
                    "unexpected qualified rule in declaration list",
                    node.source_line,
                    node.source_column,
                )
            )
    return DeclarationList(text, tuple(declarations), tuple(issues))
