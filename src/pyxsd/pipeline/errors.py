"""Exceptions raised when defining plans or handling pipeline resources."""

from pyxsd.exceptions import PyXSDError

__all__ = ["PlanDefinitionError", "ResourceFormatError", "ResourceLimitError", "ResourceUriError"]


class PlanDefinitionError(PyXSDError):
    """A processing plan violates a node or graph definition rule."""


class ResourceFormatError(PyXSDError):
    """A resource's format does not support the requested view."""


class ResourceLimitError(PyXSDError):
    """Admitting resources would exceed a resource bag limit."""


class ResourceUriError(PyXSDError):
    """A logical resource URI is invalid, duplicated, or collides with another URI."""
