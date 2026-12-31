"""CSS selector compilation and matching over a projected bound XML tree."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from pyxsd.exceptions import PyXSDError


class SelectorError(PyXSDError):
    """Raised when a CSS selector cannot be parsed or compiled.

    - ``line`` and ``column``: one-based position of the offending token
      when cssselect2 reported one, otherwise ``None``.
    - ``message``: human-readable reason without the offending token repr.
    """

    def __init__(
        self,
        message: str,
        *,
        line: int | None = None,
        column: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.line = line
        self.column = column


def _selector_error(exc: Exception) -> SelectorError:
    line: int | None = None
    column: int | None = None
    message = str(exc) or "invalid CSS selector"
    if len(exc.args) == 2 and isinstance(exc.args[1], str):
        token, detail = exc.args
        message = detail
        raw_line = getattr(token, "source_line", None)
        raw_column = getattr(token, "source_column", None)
        if isinstance(raw_line, int):
            line = raw_line
        if isinstance(raw_column, int):
            column = raw_column
    return SelectorError(message, line=line, column=column)


def _compile(selector: str, namespaces: Mapping[str | None, str] | None) -> list[Any]:
    from cssselect2 import SelectorError as UpstreamSelectorError
    from cssselect2 import compile_selector_list

    try:
        return compile_selector_list(
            selector, namespaces=dict(namespaces) if namespaces is not None else None
        )
    except UpstreamSelectorError as exc:
        raise _selector_error(exc) from exc
    except NotImplementedError as exc:
        raise SelectorError(f"unsupported CSS selector feature in {selector!r}") from exc


def iter_matches(
    root: Any,
    selector: str,
    namespaces: Mapping[str | None, str] | None = None,
) -> Iterator[Any]:
    """Yield original bound nodes matching *selector* in document order.

    Projects the current bound tree once and matches in XML mode. Callers
    that stop early (such as ``querySelector``) only scan until the first
    match. Invalid or unsupported selectors raise
    :class:`pyxsd.css.SelectorError`.
    """
    compiled = _compile(selector, namespaces)

    from cssselect2 import ElementWrapper

    from pyxsd.xpath_api import project

    et_root, mapping = project(root)
    wrapper = ElementWrapper.from_xml_root(et_root)
    try:
        for match in wrapper.query_all(*compiled):
            yield mapping[match.etree_element]
    except NotImplementedError as exc:
        raise SelectorError(f"unsupported CSS selector feature in {selector!r}") from exc
