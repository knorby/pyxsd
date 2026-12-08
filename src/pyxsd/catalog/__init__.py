"""Catalog identities, immutable records, manifest reading, and errors."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "ActionSpec",
    "CatalogCompatibilityError",
    "CatalogConflict",
    "CatalogDefinitionError",
    "CatalogError",
    "CatalogId",
    "CatalogIdentityError",
    "CatalogKind",
    "CatalogLockError",
    "CatalogRecord",
    "CatalogRef",
    "FormatRecord",
    "Manifest",
    "ManifestProvenance",
    "ManifestReader",
    "PackageLocator",
    "ProfileRecord",
    "ProviderProbeError",
    "ProviderRecord",
    "ProviderRegistryError",
    "ResourceRecord",
    "ResourceUnavailable",
    "ResourceVerificationError",
    "SchemaRecord",
    "TransformRecord",
    "UnsupportedCatalogEntry",
    "validate_archive_entry",
]

if TYPE_CHECKING:
    from pyxsd.catalog.errors import (
        CatalogCompatibilityError,
        CatalogConflict,
        CatalogDefinitionError,
        CatalogError,
        CatalogIdentityError,
        CatalogLockError,
        ProviderProbeError,
        ProviderRegistryError,
        ResourceUnavailable,
        ResourceVerificationError,
        UnsupportedCatalogEntry,
    )
    from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef
    from pyxsd.catalog.manifest import Manifest, ManifestReader
    from pyxsd.catalog.records import (
        ActionSpec,
        CatalogRecord,
        FormatRecord,
        ManifestProvenance,
        PackageLocator,
        ProfileRecord,
        ProviderRecord,
        ResourceRecord,
        SchemaRecord,
        TransformRecord,
        validate_archive_entry,
    )


def __getattr__(name: str) -> Any:
    if name in ("Manifest", "ManifestReader"):
        from pyxsd.catalog import manifest

        return getattr(manifest, name)
    if name in ("CatalogId", "CatalogKind", "CatalogRef"):
        from pyxsd.catalog import ids

        return getattr(ids, name)
    if name in (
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
    ):
        from pyxsd.catalog import errors

        return getattr(errors, name)
    if name in (
        "ActionSpec",
        "CatalogRecord",
        "FormatRecord",
        "ManifestProvenance",
        "PackageLocator",
        "ProfileRecord",
        "ProviderRecord",
        "ResourceRecord",
        "SchemaRecord",
        "TransformRecord",
        "validate_archive_entry",
    ):
        from pyxsd.catalog import records

        return getattr(records, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
