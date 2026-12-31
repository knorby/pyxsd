"""Inspect CSS stylesheets for rules, literal references, and encodings."""

from __future__ import annotations

from pyxsd.css._model import CssIssue, Reference, Rule, Stylesheet
from pyxsd.css._references import references_for_rule


def inspect_stylesheet(source: str | bytes, *, protocol_encoding: str | None = None) -> Stylesheet:
    """Inspect a CSS stylesheet without fetching resources or applying rules.

    Text input is parsed as Unicode with ``encoding=None``. Byte input uses
    CSS encoding precedence: BOM, then a recognized ``protocol_encoding``
    label, then a leading ``@charset`` rule, then UTF-8. ``protocol_encoding``
    is ignored for text input.

    Malformed tokens and rules produce :class:`~pyxsd.css.CssIssue` entries
    while remaining rules and declarations are still reported. Only literal
    ``@import`` targets and ``url()`` values become
    :class:`~pyxsd.css.Reference` entries; computed or dynamic URLs are not
    resolved, and URL values are never dereferenced or checked for safety.

    :param source: Stylesheet text (``str``) or bytes.
    :param protocol_encoding: Optional transport encoding label for bytes.
    :returns: A :class:`~pyxsd.css.Stylesheet` record.
    """
    import tinycss2

    if isinstance(source, bytes):
        nodes, encoding_info = tinycss2.parse_stylesheet_bytes(
            source, protocol_encoding=protocol_encoding
        )
        encoding: str | None = encoding_info.name
    else:
        nodes = tinycss2.parse_stylesheet(source)
        encoding = None

    rules: list[Rule] = []
    references: list[Reference] = []
    issues: list[CssIssue] = []
    for node in nodes:
        if node.type in ("whitespace", "comment"):
            continue
        if node.type == "error":
            issues.append(CssIssue(node.kind, node.message, node.source_line, node.source_column))
            continue
        is_import = node.type == "at-rule" and node.lower_at_keyword == "import"
        prelude = tinycss2.serialize(node.prelude)
        content = None if node.content is None else tinycss2.serialize(node.content)
        if node.type == "at-rule":
            rules.append(
                Rule(
                    "at-rule",
                    node.lower_at_keyword,
                    prelude,
                    content,
                    node.source_line,
                    node.source_column,
                )
            )
        else:
            rules.append(
                Rule(
                    "qualified-rule",
                    None,
                    prelude,
                    content,
                    node.source_line,
                    node.source_column,
                )
            )
        rule_refs, rule_issues = references_for_rule(
            node.prelude, node.content or [], is_import=is_import
        )
        references.extend(rule_refs)
        issues.extend(rule_issues)

    issues.sort(key=lambda issue: (issue.line, issue.column))
    return Stylesheet(source, encoding, tuple(rules), tuple(references), tuple(issues))
