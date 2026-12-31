"""CSS selector support and CSS syntax inspection."""

from pyxsd.css._declarations import inspect_declarations
from pyxsd.css._model import (
    CssIssue,
    Declaration,
    DeclarationList,
    Reference,
    Rule,
    Stylesheet,
)
from pyxsd.css._selectors import SelectorError
from pyxsd.css._stylesheet import inspect_stylesheet

__all__ = [
    "CssIssue",
    "Declaration",
    "DeclarationList",
    "Reference",
    "Rule",
    "SelectorError",
    "Stylesheet",
    "inspect_declarations",
    "inspect_stylesheet",
]
