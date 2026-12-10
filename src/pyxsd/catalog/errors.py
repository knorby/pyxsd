"""Errors raised while defining and using a catalog."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, time
from typing import NoReturn

from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline.errors import Remediation

__all__ = [
    "CatalogCompatibilityError",
    "CatalogConflict",
    "CatalogDefinitionError",
    "CatalogError",
    "CatalogIdentityError",
    "CatalogLockError",
    "ProviderProbeError",
    "ProviderRegistryError",
    "ResourceUnavailable",
    "ResourceVerificationError",
    "UnsupportedCatalogEntry",
]


class CatalogError(PyXSDError):
    """Base catalog error with a human-readable ``message``."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class CatalogIdentityError(CatalogError):
    """A catalog identity or reference does not follow the identity grammar.

    ``pointer`` locates the error in a manifest, if available. ``path`` holds
    the keys and array indices relative to a constructor's input table.

    :raises TypeError: ``pointer`` is neither a string nor ``None``.
    """

    def __init__(
        self, message: str, *, pointer: str | None = None, path: tuple[str | int, ...] = ()
    ) -> None:
        if pointer is not None and not isinstance(pointer, str):
            raise TypeError("pointer must be a string or None")
        super().__init__(message)
        self.pointer = pointer
        self.path = path


class CatalogDefinitionError(CatalogError):
    """A manifest or record violates the catalog contract.

    ``pointer`` is the RFC 6901 pointer into the manifest when available.
    Records constructed in code have no manifest pointer. ``path`` holds the
    keys and array indices relative to a constructor's input table; it is
    empty when no individual field can be identified.

    :raises TypeError: ``pointer`` is neither a string nor ``None``.
    """

    def __init__(
        self, message: str, *, pointer: str | None = None, path: tuple[str | int, ...] = ()
    ) -> None:
        if pointer is not None and not isinstance(pointer, str):
            raise TypeError("pointer must be a string or None")
        super().__init__(message)
        self.pointer = pointer
        self.path = path


class CatalogConflict(CatalogError):
    """Catalog definitions conflict."""


class CatalogCompatibilityError(CatalogError):
    """A catalog entry or operation has incompatible requirements."""


class CatalogLockError(CatalogError):
    """A catalog lock is invalid or cannot be honored.

    ``pointer`` is an RFC 6901 JSON Pointer into the lock document, or
    ``None`` if no location is available. The empty string denotes the whole
    document.

    :raises TypeError: ``pointer`` is neither a string nor ``None``.
    """

    def __init__(self, message: str, *, pointer: str | None = None) -> None:
        if pointer is not None and not isinstance(pointer, str):
            raise TypeError("pointer must be a string or None")
        super().__init__(message)
        self.pointer = pointer


class UnsupportedCatalogEntry(CatalogError):
    """The catalog declares an entry or extension that is not supported."""


def _check_remediation(remediation: Remediation | None) -> None:
    if remediation is not None and type(remediation) is not Remediation:
        raise TypeError("remediation must be a Remediation or None")


class ResourceVerificationError(CatalogError):
    """Resource bytes do not match their catalog evidence.

    Optional ``remediation`` must be an exact :class:`~pyxsd.pipeline.Remediation`
    or this constructor raises :exc:`TypeError`.
    """

    def __init__(self, message: str, *, remediation: Remediation | None = None) -> None:
        super().__init__(message)
        _check_remediation(remediation)
        self.remediation = remediation


class ResourceUnavailable(CatalogError):
    """A resource is unavailable, with optional display-only ``remediation``.

    A non-exact :class:`~pyxsd.pipeline.Remediation` raises :exc:`TypeError`.
    """

    def __init__(self, message: str, *, remediation: Remediation | None = None) -> None:
        super().__init__(message)
        _check_remediation(remediation)
        self.remediation = remediation


class ProviderRegistryError(CatalogError):
    """A provider registry operation failed.

    Optional ``remediation`` must be an exact :class:`~pyxsd.pipeline.Remediation`
    or this constructor raises :exc:`TypeError`.
    """

    def __init__(self, message: str, *, remediation: Remediation | None = None) -> None:
        super().__init__(message)
        _check_remediation(remediation)
        self.remediation = remediation


class ProviderProbeError(CatalogError):
    """A probe for a provider or capability failed.

    Optional ``remediation`` must be an exact :class:`~pyxsd.pipeline.Remediation`
    or this constructor raises :exc:`TypeError`.
    """

    def __init__(self, message: str, *, remediation: Remediation | None = None) -> None:
        super().__init__(message)
        _check_remediation(remediation)
        self.remediation = remediation


_NATIVE_SCALARS = (str, int, float, bool, date, time)


def _is_native(value: object, ancestors: frozenset[int] = frozenset()) -> bool:
    if isinstance(value, _NATIVE_SCALARS):
        return True
    if id(value) in ancestors:
        return False
    ancestors = ancestors | {id(value)}
    if isinstance(value, (list, tuple)):
        return all(_is_native(item, ancestors) for item in value)
    if isinstance(value, Mapping):
        return all(
            isinstance(key, str) and _is_native(item, ancestors) for key, item in value.items()
        )
    return False


def _invalid_type(
    value: object, field: str, expected: str, error: type[CatalogError] = CatalogDefinitionError
) -> NoReturn:
    message = f"{field} must be {expected}"
    if _is_native(value):
        raise error(message)
    raise TypeError(message)
