"""Read the installed release index that names exact catalog bundle assets."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import quote, urlsplit

from pyxsd.catalog.bundles import BundleError
from pyxsd.catalog.errors import CatalogDefinitionError, CatalogIdentityError
from pyxsd.catalog.ids import CatalogId, CatalogKind
from pyxsd.catalog.records import FormulaRecord, _resource_url
from pyxsd.catalog.sources import _package_resource_bytes

__all__ = [
    "ReleaseAsset",
    "ReleaseIndex",
    "load_release_index",
    "release_url",
]

_RELEASE_LIMIT = 1024 * 1024
_TAG = re.compile(r"[A-Za-z0-9._-]+")
_ASSET_NAME = re.compile(r"[A-Za-z0-9._-]+\.tar\.zst")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_INDEX_KEYS = frozenset({"version", "tag", "origin", "assets"})
_ASSET_KEYS = frozenset({"name", "sha256", "size"})


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    """One downloadable bundle asset pinned by a release index."""

    name: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class ReleaseIndex:
    """The release assets one installed catalog package offers for download.

    ``assets`` maps canonical formula IDs to their single pinned asset. The
    mapping is copied in formula ID order and exposed read-only.
    """

    version: int
    tag: str
    origin: str
    assets: Mapping[str, ReleaseAsset]

    def __post_init__(self) -> None:
        ordered = {key: self.assets[key] for key in sorted(self.assets)}
        object.__setattr__(self, "assets", MappingProxyType(ordered))


def _tag(value: object) -> str:
    """Validate one release tag token."""
    if (
        not isinstance(value, str)
        or _TAG.fullmatch(value) is None
        or ".." in value
        or value == "latest"
    ):
        raise BundleError(
            f"release tag {value!r} must be a nonblank token matching [A-Za-z0-9._-]+"
            " with no '..', and must not be 'latest'"
        )
    return value


def _origin(value: object) -> str:
    """Validate one release origin base URL."""
    if not isinstance(value, str) or not value.strip():
        raise BundleError("release origin must be a nonblank HTTPS URL string")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise BundleError(
            f"release origin {value!r} must be an absolute HTTPS URL with a valid host"
            " and no userinfo, query, or fragment"
        ) from exc
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise BundleError(
            f"release origin {value!r} must be an absolute HTTPS URL with a valid host"
            " and no userinfo, query, or fragment"
        )
    try:
        _resource_url(value)
    except CatalogDefinitionError as exc:
        raise BundleError(f"release origin {value!r} is invalid: {exc.message}") from exc
    return value


def _asset_name(value: object, formula_id: str) -> str:
    """Validate one release asset file name."""
    if not isinstance(value, str) or _ASSET_NAME.fullmatch(value) is None:
        raise BundleError(
            f"release asset name {value!r} for {formula_id} must be a .tar.zst file name"
            " without a path separator"
        )
    return value


def _digest(value: object, formula_id: str) -> str:
    """Validate one release asset digest."""
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise BundleError(
            f"release asset sha256 {value!r} for {formula_id} must be 64 lowercase hex digits"
        )
    return value


def _size(value: object, formula_id: str) -> int:
    """Validate one release asset size."""
    if type(value) is not int or value < 0:
        raise BundleError(
            f"release asset size {value!r} for {formula_id} must be a non-negative integer"
        )
    return value


def _parse_index(raw: bytes, anchor: str, distribution_version: str | None) -> ReleaseIndex:
    """Parse and validate one release.json document."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleError("release.json is not valid UTF-8") from exc

    def no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise BundleError(f"release.json repeats key {key!r}")
            result[key] = value
        return result

    def reject_constant(constant: str) -> object:
        raise BundleError(f"release.json contains {constant}")

    try:
        document = json.loads(text, object_pairs_hook=no_duplicates, parse_constant=reject_constant)
    except BundleError:
        raise
    except (ValueError, RecursionError) as exc:
        raise BundleError(f"release.json is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise BundleError("release.json must be a JSON object")
    if set(document) != _INDEX_KEYS:
        raise BundleError(
            f"release.json keys {sorted(document)} do not match the version 1 release index keys"
        )
    version = document["version"]
    if type(version) is not int or version != 1:
        raise BundleError(
            f"unsupported release index version {version!r}; this pyxsd reads version 1"
        )
    tag = _tag(document["tag"])
    origin = _origin(document["origin"])
    raw_assets = document["assets"]
    if not isinstance(raw_assets, dict):
        raise BundleError("release assets must be a JSON object")
    assets: dict[str, ReleaseAsset] = {}
    for formula_id, entry in raw_assets.items():
        try:
            parsed = CatalogId.parse(formula_id)
        except CatalogIdentityError as exc:
            raise BundleError(
                f"release asset formula {formula_id!r} is not a canonical formula ID: {exc.message}"
            ) from exc
        if parsed.kind is not CatalogKind.FORMULA:
            raise BundleError(
                f"release asset formula {formula_id} is a {parsed.kind.value}, not a formula"
            )
        if not isinstance(entry, dict) or set(entry) != _ASSET_KEYS:
            raise BundleError(
                f"release asset for {formula_id} must be an object with name, sha256, and size"
            )
        assets[formula_id] = ReleaseAsset(
            _asset_name(entry["name"], formula_id),
            _digest(entry["sha256"], formula_id),
            _size(entry["size"], formula_id),
        )
    if distribution_version is not None and tag.removeprefix("v") != distribution_version:
        raise BundleError(
            f"release tag {tag!r} for package {anchor!r} does not match installed"
            f" distribution version {distribution_version!r}"
        )
    return ReleaseIndex(version=1, tag=tag, origin=origin, assets=assets)


def load_release_index(formula: FormulaRecord) -> ReleaseIndex | None:
    """Load the release index shipped with one formula's installed package.

    ``release.json`` is read from the package anchor recorded in the
    formula's provenance; it is an installed package resource trusted with
    the installed catalog and is never fetched. A formula without package
    provenance, or a package without the resource, returns ``None``. A
    declared package that cannot be imported or read raises
    :class:`~pyxsd.catalog.bundles.BundleError` naming the package.

    :raises TypeError: ``formula`` is not a :class:`FormulaRecord`.
    :raises BundleError: The release index is malformed, oversized, or
        names a tag that does not match the installed distribution version.
    """
    if not isinstance(formula, FormulaRecord):
        raise TypeError("formula must be a FormulaRecord")
    provenance = formula.provenance
    if provenance is None or provenance.package is None:
        return None
    anchor = provenance.package.anchor
    try:
        raw = _package_resource_bytes(anchor, "release.json", _RELEASE_LIMIT)
    except ImportError as exc:
        raise BundleError(f"release index package {anchor!r} is not importable: {exc}") from exc
    except (CatalogDefinitionError, OSError) as exc:
        raise BundleError(f"release index in package {anchor!r} cannot be read: {exc}") from exc
    except ValueError as exc:
        raise BundleError(str(exc)) from exc
    if raw is None:
        return None
    return _parse_index(raw, anchor, provenance.distribution_version)


def release_url(index: ReleaseIndex, formula: str | CatalogId) -> str:
    """Build the exact download URL of one formula's asset in a release index.

    The URL is ``<origin>/<tag>/<asset name>`` with the tag and name quoted
    as single path segments; the tag is always the index's exact tag.

    :raises TypeError: ``formula`` is neither a string nor a
        :class:`~pyxsd.catalog.CatalogId`.
    :raises BundleError: The index has no asset for ``formula``.
    """
    if isinstance(formula, CatalogId):
        formula_id = str(formula)
    elif isinstance(formula, str):
        formula_id = formula
    else:
        raise TypeError("formula must be a string or CatalogId")
    asset = index.assets.get(formula_id)
    if asset is None:
        raise BundleError(f"release {index.tag!r} has no asset for formula {formula_id}")
    return f"{index.origin.rstrip('/')}/{quote(index.tag, safe='')}/{quote(asset.name, safe='')}"
