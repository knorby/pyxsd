"""Declare catalog records in native TOML and resolve verified resources offline.

A version-1 catalog manifest declares catalog records in declarative TOML and
requires a clean package-relative logical ``manifest_id``. :func:`resolve_formula`
resolves one formula's ports, profile, resources, and requirements without
probing any tool.
Explicit sources are the default; installed entry points are enumerated only
by :meth:`Catalog.discover`. Resolution is deterministic: canonical records
are indexed before named overrides and aliases, so source enumeration order
never selects a duplicate. :class:`VerifiedResourceStore` reuses verified
bytes offline from a content-addressed cache, and :class:`CatalogLock`
records the selected manifest, record, overlay, and resource identity for a
later run. :func:`build_bundle` writes one formula's declared content
closure as a verified ``.tar.zst`` bundle, and :func:`import_bundle`
verifies the whole bundle against trusted catalog records before importing
it offline. :func:`install_bundle` downloads the one release asset pinned
for the installed catalog release and imports it through the same
verification.
:class:`XmlCatalogResolver` maps identifiers through the supported OASIS XML
Catalogs 1.1 URI subset without fetching anything.

Importing this package performs no provider enumeration, network access, or
installation. Use the names exported here or the setup API in
:mod:`pyxsd.catalog.preflight`. Other implementation modules are not supported
deep import paths.

A :class:`Catalog` is immutable and read-only after :meth:`Catalog.load` or
:meth:`Catalog.discover`, and it is safe to share for lookups. One catalog
object must not be parsed concurrently or reentrantly; concurrent work uses
separate objects, though independent builds may run concurrently.
:class:`ResourceCache` and :class:`VerifiedResourceStore` may be shared by
threads and processes. A path from ``materialize()`` is unusable after its
scope ends. A resource digest proves integrity, not publisher trust.
"""

from typing import TYPE_CHECKING, Any

__all__ = [
    "ActionSpec",
    "ActionValue",
    "AddAction",
    "ArchiveEntry",
    "BundleCodecUnavailable",
    "BundleError",
    "BundleIndex",
    "BundleLicense",
    "BundleReport",
    "BundleResource",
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
    "CollectionDefault",
    "CollectionSelection",
    "ExtensionClaim",
    "ExtensionCollection",
    "ExtensionDecision",
    "ExtensionGrant",
    "ExtensionIndex",
    "ExtensionScope",
    "FetchMode",
    "FileCatalogSource",
    "FormatRecord",
    "FormulaPreflight",
    "FormulaRecord",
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
    "ReleaseAsset",
    "ReleaseIndex",
    "RemoveAction",
    "ReplaceAction",
    "RequirementRecord",
    "ResolutionStep",
    "ResolvedArchive",
    "ResolvedExtensions",
    "ResolvedFormula",
    "ResolvedProfile",
    "ResolvedResource",
    "ResourceCache",
    "ResourceFetcher",
    "ResourceLimits",
    "ResourceOrigin",
    "ResourceRecord",
    "ResourceUnavailable",
    "ResourceVerificationError",
    "SchemaAcquisition",
    "SchemaBinding",
    "SchemaRecord",
    "SchemaResolver",
    "SchemaSource",
    "SettingsOverride",
    "SetupCandidate",
    "SetupInstruction",
    "SetupMode",
    "SetupProvider",
    "SetupReport",
    "SetupResource",
    "SetupRoute",
    "SetupRouteStep",
    "TransformMode",
    "TransformRecord",
    "UnsupportedCatalogEntry",
    "VerifiedGrammar",
    "VerifiedResourceStore",
    "XmlCatalog",
    "XmlCatalogLimits",
    "XmlCatalogResolver",
    "build_bundle",
    "core_catalog_source",
    "import_bundle",
    "install_bundle",
    "load_release_index",
    "release_url",
    "resolve_cache_root",
    "resolve_formula",
    "validate_archive_entry",
]

if TYPE_CHECKING:
    from pyxsd.catalog.bundles import (
        BundleCodecUnavailable,
        BundleError,
        BundleIndex,
        BundleLicense,
        BundleReport,
        BundleResource,
        build_bundle,
        import_bundle,
        install_bundle,
    )
    from pyxsd.catalog.cache import ResourceCache, ResourceLimits, resolve_cache_root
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
    from pyxsd.catalog.extension_resolution import (
        ExtensionDecision,
        ResolvedExtensions,
        VerifiedGrammar,
    )
    from pyxsd.catalog.extensions import (
        CollectionDefault,
        CollectionSelection,
        ExtensionClaim,
        ExtensionCollection,
        ExtensionIndex,
    )
    from pyxsd.catalog.fetch import ResourceFetcher
    from pyxsd.catalog.formulas import ResolvedFormula, resolve_formula
    from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef
    from pyxsd.catalog.lock import CatalogLock, LockChange, LockedResolution, LockUpdate
    from pyxsd.catalog.manifest import Manifest, ManifestReader
    from pyxsd.catalog.oasis import (
        CatalogResolution,
        ResolutionStep,
        XmlCatalog,
        XmlCatalogLimits,
        XmlCatalogResolver,
    )
    from pyxsd.catalog.overlays import (
        AddAction,
        ExtensionScope,
        ProfileOverlay,
        RemoveAction,
        ReplaceAction,
        ResolvedProfile,
    )
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.preflight import (
        FormulaPreflight,
        SetupCandidate,
        SetupInstruction,
        SetupMode,
        SetupProvider,
        SetupReport,
        SetupResource,
        SetupRoute,
        SetupRouteStep,
    )
    from pyxsd.catalog.records import (
        ActionSpec,
        ActionValue,
        CatalogRecord,
        FormatRecord,
        FormulaRecord,
        ManifestProvenance,
        NativeScalar,
        NativeValue,
        PackageLocator,
        ProfileRecord,
        ProviderRecord,
        RequirementRecord,
        ResourceRecord,
        SchemaAcquisition,
        SchemaBinding,
        SchemaRecord,
        SchemaResolver,
        TransformMode,
        TransformRecord,
        validate_archive_entry,
    )
    from pyxsd.catalog.registry import Catalog
    from pyxsd.catalog.release import ReleaseAsset, ReleaseIndex, load_release_index, release_url
    from pyxsd.catalog.resources import (
        ArchiveEntry,
        ResolvedArchive,
        ResolvedResource,
        ResourceOrigin,
        VerifiedResourceStore,
    )
    from pyxsd.catalog.schema_source import SchemaSource
    from pyxsd.catalog.settings import (
        CatalogLayer,
        CatalogSettings,
        ExtensionGrant,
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
        core_catalog_source,
    )


def __getattr__(name: str) -> Any:
    if name in (
        "BundleCodecUnavailable",
        "BundleError",
        "BundleIndex",
        "BundleLicense",
        "BundleReport",
        "BundleResource",
        "build_bundle",
        "import_bundle",
        "install_bundle",
    ):
        from pyxsd.catalog import bundles

        return getattr(bundles, name)
    if name in ("ReleaseAsset", "ReleaseIndex", "load_release_index", "release_url"):
        from pyxsd.catalog import release

        return getattr(release, name)
    if name in (
        "CollectionDefault",
        "CollectionSelection",
        "ExtensionClaim",
        "ExtensionCollection",
        "ExtensionIndex",
    ):
        from pyxsd.catalog import extensions

        return getattr(extensions, name)
    if name in ("ExtensionDecision", "ResolvedExtensions", "VerifiedGrammar"):
        from pyxsd.catalog import extension_resolution

        return getattr(extension_resolution, name)
    if name == "CatalogResourcePolicy":
        from pyxsd.catalog import policy

        return policy.CatalogResourcePolicy
    if name == "ResourceFetcher":
        from pyxsd.catalog import fetch

        return fetch.ResourceFetcher
    if name in ("ResolvedFormula", "resolve_formula"):
        from pyxsd.catalog import formulas

        return getattr(formulas, name)
    if name in (
        "FormulaPreflight",
        "SetupCandidate",
        "SetupInstruction",
        "SetupMode",
        "SetupProvider",
        "SetupReport",
        "SetupResource",
        "SetupRoute",
        "SetupRouteStep",
    ):
        from pyxsd.catalog import preflight

        return getattr(preflight, name)
    if name in (
        "CatalogResolution",
        "ResolutionStep",
        "XmlCatalog",
        "XmlCatalogLimits",
        "XmlCatalogResolver",
    ):
        from pyxsd.catalog import oasis

        return getattr(oasis, name)
    if name in ("ResourceCache", "ResourceLimits", "resolve_cache_root"):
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
    if name in (
        "AddAction",
        "ExtensionScope",
        "ProfileOverlay",
        "RemoveAction",
        "ReplaceAction",
        "ResolvedProfile",
    ):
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
        "FormulaRecord",
        "ManifestProvenance",
        "NativeScalar",
        "NativeValue",
        "PackageLocator",
        "ProfileRecord",
        "ProviderRecord",
        "RequirementRecord",
        "ResourceRecord",
        "SchemaAcquisition",
        "SchemaBinding",
        "SchemaRecord",
        "SchemaResolver",
        "TransformMode",
        "TransformRecord",
        "validate_archive_entry",
    ):
        from pyxsd.catalog import records

        return getattr(records, name)
    if name == "SchemaSource":
        from pyxsd.catalog import schema_source

        return schema_source.SchemaSource
    if name == "Catalog":
        from pyxsd.catalog import registry

        return registry.Catalog
    if name in (
        "CatalogLayer",
        "CatalogSettings",
        "ExtensionGrant",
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
        "core_catalog_source",
    ):
        from pyxsd.catalog import sources

        return getattr(sources, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
