"""Exceptions raised when defining or executing a processing plan."""

from pyxsd.exceptions import PyXSDError

__all__ = [
    "AdapterExecutionError",
    "PlanDefinitionError",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "SelectionError",
]


class AdapterExecutionError(PyXSDError):
    """An adapter could not assess validity or produce a binding.

    ``adapter_id`` identifies the adapter kind. ``reason`` is ``"shape"`` for
    an incompatible XDM input, ``"conversion"`` for a failed conversion, or
    ``"view"`` for an incompatible prior validation view. Other reasons raise
    :exc:`ValueError`. A native failure is retained as ``__cause__`` when
    available.
    """

    def __init__(self, message: str, *, adapter_id: str, reason: str) -> None:
        from pyxsd.pipeline.values import _nonempty_string

        adapter_id = _nonempty_string(adapter_id, "adapter_id")
        checked_reason = str.__str__(reason) if isinstance(reason, str) else None
        if checked_reason not in ("shape", "conversion", "view"):
            raise ValueError("reason must be 'shape', 'conversion', or 'view'")
        super().__init__(message)
        self.adapter_id = adapter_id
        self.reason = checked_reason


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
