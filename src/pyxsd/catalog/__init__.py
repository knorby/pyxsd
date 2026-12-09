"""Catalog identities, immutable records, sources, and resolution."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "ActionSpec",
    "ActionValue",
    "AddAction",
    "ArchiveEntry",
    "Catalog",
    "CatalogCompatibilityError",
    "CatalogConflict",
    "CatalogDefinitionError",
    "CatalogError",
    "CatalogId",
    "CatalogIdentityError",
    "CatalogKind",
    "CatalogLayer",
    "CatalogLock",
    "CatalogLockError",
    "CatalogRecord",
    "CatalogRef",
    "CatalogResolution",
    "CatalogResourcePolicy",
    "CatalogSettings",
    "CatalogSource",
    "FetchMode",
    "FileCatalogSource",
    "FormatRecord",
    "LayeredSettings",
    "LockChange",
    "LockUpdate",
    "LockedResolution",
    "Manifest",
    "ManifestOffer",
    "ManifestProvenance",
    "ManifestReader",
    "ManifestStream",
    "NativeScalar",
    "NativeValue",
    "PackageCatalogSource",
    "PackageLocator",
    "ProfileOverlay",
    "ProfileRecord",
    "ProviderProbeError",
    "ProviderRecord",
    "ProviderRegistryError",
    "RemoveAction",
    "ReplaceAction",
    "ResolvedArchive",
    "ResolvedProfile",
    "ResolvedResource",
    "ResourceCache",
    "ResourceFetcher",
    "ResourceLimits",
    "ResourceOrigin",
    "ResourceRecord",
    "ResourceUnavailable",
    "ResourceVerificationError",
    "SchemaRecord",
    "SettingsOverride",
    "TransformRecord",
    "UnsupportedCatalogEntry",
    "VerifiedResourceStore",
    "XmlCatalog",
    "XmlCatalogLimits",
    "XmlCatalogResolver",
    "validate_archive_entry",
]

if TYPE_CHECKING:
    from pyxsd.catalog.cache import ResourceCache, ResourceLimits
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
    from pyxsd.catalog.fetch import ResourceFetcher
    from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef
    from pyxsd.catalog.lock import CatalogLock, LockChange, LockedResolution, LockUpdate
    from pyxsd.catalog.manifest import Manifest, ManifestReader
    from pyxsd.catalog.oasis import (
        CatalogResolution,
        XmlCatalog,
        XmlCatalogLimits,
        XmlCatalogResolver,
    )
    from pyxsd.catalog.overlays import (
        AddAction,
        ProfileOverlay,
        RemoveAction,
        ReplaceAction,
        ResolvedProfile,
    )
    from pyxsd.catalog.policy import CatalogResourcePolicy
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
    from pyxsd.catalog.resources import (
        ArchiveEntry,
        ResolvedArchive,
        ResolvedResource,
        ResourceOrigin,
        VerifiedResourceStore,
    )
    from pyxsd.catalog.settings import (
        CatalogLayer,
        CatalogSettings,
        FetchMode,
        LayeredSettings,
        SettingsOverride,
    )
    from pyxsd.catalog.sources import (
        CatalogSource,
        FileCatalogSource,
        ManifestOffer,
        ManifestStream,
        PackageCatalogSource,
    )


def __getattr__(name: str) -> Any:
    if name == "CatalogResourcePolicy":
        from pyxsd.catalog import policy

        return policy.CatalogResourcePolicy
    if name == "ResourceFetcher":
        from pyxsd.catalog import fetch

        return fetch.ResourceFetcher
    if name in ("CatalogResolution", "XmlCatalog", "XmlCatalogLimits", "XmlCatalogResolver"):
        from pyxsd.catalog import oasis

        return getattr(oasis, name)
    if name in ("ResourceCache", "ResourceLimits"):
        from pyxsd.catalog import cache

        return getattr(cache, name)
    if name in (
        "ArchiveEntry",
        "ResolvedArchive",
        "ResolvedResource",
        "ResourceOrigin",
        "VerifiedResourceStore",
    ):
        from pyxsd.catalog import resources

        return getattr(resources, name)
    if name in ("Manifest", "ManifestReader"):
        from pyxsd.catalog import manifest

        return getattr(manifest, name)
    if name in ("AddAction", "ProfileOverlay", "RemoveAction", "ReplaceAction", "ResolvedProfile"):
        from pyxsd.catalog import overlays

        return getattr(overlays, name)
    if name in ("CatalogId", "CatalogKind", "CatalogRef"):
        from pyxsd.catalog import ids

        return getattr(ids, name)
    if name in ("CatalogLock", "LockChange", "LockedResolution", "LockUpdate"):
        from pyxsd.catalog import lock

        return getattr(lock, name)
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
    if name in (
        "CatalogLayer",
        "CatalogSettings",
        "FetchMode",
        "LayeredSettings",
        "SettingsOverride",
    ):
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
