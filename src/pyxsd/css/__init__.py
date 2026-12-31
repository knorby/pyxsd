"""CSS selector queries and CSS syntax inspection for bound XML trees."""

from pyxsd.css._declarations import inspect_declarations
from pyxsd.css._model import CssIssue, Declaration, DeclarationList
from pyxsd.css._selectors import SelectorError

__all__ = [
    "CssIssue",
    "Declaration",
    "DeclarationList",
    "SelectorError",
    "inspect_declarations",
]
