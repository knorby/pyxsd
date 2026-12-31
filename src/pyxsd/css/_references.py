"""Token traversal for literal stylesheet references and token errors."""

from __future__ import annotations

from typing import Any

from pyxsd.css._model import CssIssue, Reference

_TRIVIA = ("whitespace", "comment")


def _literal_string(arguments: list[Any]) -> Any | None:
    values = [arg for arg in arguments if arg.type not in _TRIVIA]
    if len(values) == 1 and values[0].type == "string":
        return values[0]
    return None


def _import_target(prelude: list[Any]) -> tuple[Reference, int] | None:
    for index, token in enumerate(prelude):
        if token.type in _TRIVIA:
            continue
        if token.type in ("string", "url"):
            return (
                Reference("import", token.value, token.source_line, token.source_column),
                index,
            )
        if token.type == "function" and token.lower_name == "url":
            string = _literal_string(token.arguments)
            if string is not None:
                return (
                    Reference("import", string.value, string.source_line, string.source_column),
                    index,
                )
        return None
    return None


def _walk_references(
    tokens: list[Any],
    references: list[Reference],
    *,
    skip_index: int | None = None,
) -> None:
    for index, token in enumerate(tokens):
        if index == skip_index or token.type in _TRIVIA:
            continue
        if token.type == "url":
            references.append(Reference("url", token.value, token.source_line, token.source_column))
        elif token.type == "function":
            if token.lower_name == "url":
                string = _literal_string(token.arguments)
                if string is not None:
                    references.append(
                        Reference("url", string.value, string.source_line, string.source_column)
                    )
                    continue
            _walk_references(token.arguments, references)
        elif token.type.endswith(" block"):
            _walk_references(token.content, references)


def token_issues(tokens: list[Any]) -> list[CssIssue]:
    """Collect component-value parser errors recursively from tokens."""
    issues: list[CssIssue] = []
    for token in tokens:
        if token.type == "error":
            issues.append(
                CssIssue(token.kind, token.message, token.source_line, token.source_column)
            )
        elif token.type == "function":
            issues.extend(token_issues(token.arguments))
        elif token.type.endswith(" block"):
            issues.extend(token_issues(token.content))
    return issues


def references_for_rule(
    prelude: list[Any],
    content: list[Any],
    *,
    is_import: bool,
) -> tuple[list[Reference], list[CssIssue]]:
    """Collect literal references and nested token errors for one rule.

    An ``@import``'s leading literal target is emitted once with kind
    ``"import"`` and skipped during general ``url`` token traversal.
    """
    references: list[Reference] = []
    skip_index: int | None = None
    if is_import:
        target = _import_target(prelude)
        if target is not None:
            ref, skip_index = target
            references.append(ref)
    _walk_references(prelude, references, skip_index=skip_index)
    _walk_references(content, references)
    return references, token_issues(prelude) + token_issues(content)
