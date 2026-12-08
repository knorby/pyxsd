"""Catalog identities, immutable records, sources, and resolution."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "ActionSpec",
    "ActionValue",
    "Catalog",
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
    "CatalogSettings",
    "CatalogSource",
    "FetchMode",
    "FileCatalogSource",
    "FormatRecord",
    "Manifest",
    "ManifestOffer",
    "ManifestProvenance",
    "ManifestReader",
    "ManifestStream",
    "NativeScalar",
    "NativeValue",
    "PackageCatalogSource",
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
        ActionValue,
        CatalogRecord,
        FormatRecord,
        ManifestProvenance,
        NativeScalar,
        NativeValue,
        PackageLocator,
        ProfileRecord,
        ProviderRecord,
        ResourceRecord,
        SchemaRecord,
        TransformRecord,
        validate_archive_entry,
    )
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.settings import CatalogSettings, FetchMode
    from pyxsd.catalog.sources import (
        CatalogSource,
        FileCatalogSource,
        ManifestOffer,
        ManifestStream,
        PackageCatalogSource,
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
        "ActionValue",
        "CatalogRecord",
        "FormatRecord",
        "ManifestProvenance",
        "NativeScalar",
        "NativeValue",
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
    if name == "Catalog":
        from pyxsd.catalog import registry

        return registry.Catalog
    if name in ("CatalogSettings", "FetchMode"):
        from pyxsd.catalog import settings

        return getattr(settings, name)
    if name in (
        "CatalogSource",
        "FileCatalogSource",
        "ManifestOffer",
        "ManifestStream",
        "PackageCatalogSource",
    ):
        from pyxsd.catalog import sources

        return getattr(sources, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
