import subprocess
import sys

import pytest

import pyxsd.catalog as catalog
from pyxsd.catalog import (
    bundles,
    cache,
    errors,
    extension_resolution,
    extensions,
    fetch,
    formulas,
    ids,
    lock,
    manifest,
    oasis,
    overlays,
    policy,
    preflight,
    records,
    registry,
    release,
    resources,
    schema_source,
    settings,
    sources,
)
from pyxsd.exceptions import PyXSDError
from pyxsd.pipeline.errors import Remediation

EXPORTS = {
    bundles: (
        "BundleCodecUnavailable",
        "BundleError",
        "BundleIndex",
        "BundleLicense",
        "BundleReport",
        "BundleResource",
        "build_bundle",
        "import_bundle",
        "install_bundle",
    ),
    release: ("ReleaseAsset", "ReleaseIndex", "load_release_index", "release_url"),
    cache: ("ResourceCache", "ResourceLimits", "resolve_cache_root"),
    fetch: ("ResourceFetcher",),
    policy: ("CatalogResourcePolicy",),
    preflight: (
        "FormulaPreflight",
        "SetupCandidate",
        "SetupInstruction",
        "SetupMode",
        "SetupProvider",
        "SetupReport",
        "SetupResource",
        "SetupRoute",
        "SetupRouteStep",
    ),
    extensions: (
        "CollectionDefault",
        "CollectionSelection",
        "ExtensionClaim",
        "ExtensionCollection",
        "ExtensionIndex",
    ),
    extension_resolution: ("ExtensionDecision", "ResolvedExtensions", "VerifiedGrammar"),
    errors: (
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
    ),
    ids: ("CatalogId", "CatalogKind", "CatalogRef"),
    lock: ("CatalogLock", "LockChange", "LockedResolution", "LockUpdate"),
    manifest: ("Manifest", "ManifestReader"),
    oasis: (
        "CatalogResolution",
        "ResolutionStep",
        "XmlCatalog",
        "XmlCatalogLimits",
        "XmlCatalogResolver",
    ),
    overlays: (
        "AddAction",
        "ExtensionScope",
        "ProfileOverlay",
        "RemoveAction",
        "ReplaceAction",
        "ResolvedProfile",
    ),
    records: (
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
    ),
    schema_source: ("SchemaSource",),
    formulas: ("ResolvedFormula", "resolve_formula"),
    registry: ("Catalog",),
    resources: (
        "ArchiveEntry",
        "ResolvedArchive",
        "ResolvedResource",
        "ResourceOrigin",
        "VerifiedResourceStore",
    ),
    settings: (
        "CatalogLayer",
        "CatalogSettings",
        "ExtensionGrant",
        "FetchMode",
        "LayeredSettings",
        "SettingsOverride",
    ),
    sources: (
        "CatalogSource",
        "FileCatalogSource",
        "ManifestOffer",
        "ManifestStream",
        "PackageCatalogSource",
        "core_catalog_source",
    ),
}


def test_import_only_loads_catalog_facade():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
import pyxsd
before = set(sys.modules)
import pyxsd.catalog
added = set(sys.modules) - before
assert added == {"pyxsd.catalog"}, added
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_facade_exports_and_unknown_attribute():
    assert sorted(catalog.__all__) == sorted(name for names in EXPORTS.values() for name in names)
    for module, names in EXPORTS.items():
        for name in names:
            assert getattr(catalog, name) is getattr(module, name)
    with pytest.raises(AttributeError, match=r"pyxsd\.catalog.*unknown_export"):
        _ = catalog.unknown_export


@pytest.mark.parametrize("name", EXPORTS[errors])
def test_catalog_error_hierarchy_and_messages(name):
    error_type = getattr(catalog, name)
    error = error_type("invalid catalog data")
    assert isinstance(error, PyXSDError)
    expected_base = PyXSDError if name == "CatalogError" else catalog.CatalogError
    assert error_type.__bases__ == (expected_base,)
    assert error.message == str(error) == "invalid catalog data"


def test_definition_error_pointer():
    assert catalog.CatalogDefinitionError("invalid").pointer is None
    error = catalog.CatalogDefinitionError("invalid", pointer="/resources/a~1b/sha256")
    assert str(error) == "invalid"
    assert error.pointer == "/resources/a~1b/sha256"


@pytest.mark.parametrize(
    "error_type",
    [
        catalog.ResourceVerificationError,
        catalog.ResourceUnavailable,
        catalog.ProviderRegistryError,
        catalog.ProviderProbeError,
    ],
)
def test_resource_and_provider_error_remediation(error_type):
    class DerivedRemediation(Remediation):
        pass

    remediation = Remediation("Install the optional adapter")
    assert error_type("invalid").remediation is None
    assert error_type("invalid", remediation=remediation).remediation is remediation
    for value in ("install", DerivedRemediation("install")):
        with pytest.raises(TypeError, match=r"remediation.*Remediation"):
            error_type("invalid", remediation=value)
