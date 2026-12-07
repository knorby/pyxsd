"""Exceptions raised when defining plans or handling pipeline resources."""

from pyxsd.exceptions import PyXSDError

__all__ = [
    "PlanDefinitionError",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "SelectionError",
]


class PlanDefinitionError(PyXSDError):
    """A processing plan violates a node or graph definition rule."""


class ResourceFormatError(PyXSDError):
    """A resource's format does not support the requested view."""


class ResourceLimitError(PyXSDError):
    """Admitting resources would exceed a resource bag limit."""


class ResourceUriError(PyXSDError):
    """A logical resource URI is invalid, duplicated, or collides with another URI."""


class SelectionError(PyXSDError):
    """An XPath selector failed to compile or violated a selection contract.

    ``reason`` is one of ``"compile"``, ``"namespace"``, ``"empty"``, or
    ``"cardinality"``. ``expression`` is the selector's source text.
    ``action_id`` names the evaluation-time action (``None`` at compile time).
    ``expected`` is the cardinality literal and ``actual`` the selected item
    count when the cardinality rule failed. A compile-time failure keeps the
    engine's exception as ``__cause__``.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        expression: str,
        action_id: str | None = None,
        expected: str | None = None,
        actual: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.expression = expression
        self.action_id = action_id
        self.expected = expected
        self.actual = actual
