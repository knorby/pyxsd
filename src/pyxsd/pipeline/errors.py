"""Exceptions raised when admitting or viewing pipeline resources."""

from pyxsd.exceptions import PyXSDError

__all__ = ["ResourceFormatError", "ResourceLimitError", "ResourceUriError"]


class ResourceFormatError(PyXSDError):
    """A resource's format does not support the requested view."""


class ResourceLimitError(PyXSDError):
    """Admitting resources would exceed a resource bag limit."""


class ResourceUriError(PyXSDError):
    """A logical resource URI is invalid, duplicated, or collides with another URI."""
