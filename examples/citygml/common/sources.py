"""Select the verified catalog resources used by the CityGML example."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import cast

from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    CatalogSettings,
    ResolvedResource,
    ResourceCache,
    ResourceLimits,
    ResourceOrigin,
    ResourceRecord,
    ResourceVerificationError,
    VerifiedResourceStore,
    XmlCatalog,
    XmlCatalogResolver,
    resolve_cache_root,
)
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

_SELECTION = tomllib.loads(
    (Path(__file__).resolve().parents[1] / "sources.toml").read_text(encoding="utf-8")
)
FAMILY_ROOT = Path(__file__).resolve().parents[1]
FAMILY = FAMILY_ROOT.name
#: Selection section -> ordered ``(file name, catalog resource ID)`` pairs.
SECTION_FILES = {
    name: tuple((item["path"], item["resource"]) for item in spec["files"])
    for name, spec in _SELECTION.items()
}
#: Selection section -> entry file name.
SECTION_ENTRIES = {name: spec["entry"] for name, spec in _SELECTION.items()}
#: Selection section -> canonical catalog resource IDs in selection order.
SOURCE_IDS = {
    name: tuple(item["resource"] for item in spec["files"]) for name, spec in _SELECTION.items()
}
_SECTION_RESOURCES = {name: dict(files) for name, files in SECTION_FILES.items()}
_ENTRY_REFS = {name: _SECTION_RESOURCES[name][entry] for name, entry in SECTION_ENTRIES.items()}
_SELECTED_PATHS = {resource: path for files in SECTION_FILES.values() for path, resource in files}
#: The catalog's OASIS mapping for CityGML, GML, W3C, and OASIS schema URLs.
OASIS_CATALOG_ID = "catalog:pyxsd-catalog/resource/citygml-oasis-catalog@1"
OASIS_CATALOG_URI = "https://schemas.opengis.net/citygml/catalog.xml"
#: Environment hook pointing at a local pyxsd-catalog checkout for seeding the
#: catalog-owned component while its pinned URL is publication-gated.
COMPONENT_ROOT_ENV = "PYXSD_CATALOG_COMPONENT_ROOT"
COMPONENT_RELATIVE = "citygml/catalog.xml"
OASIS_PUBLICATION_GATE = (
    "The catalog-owned CityGML OASIS mapping URL is unpublished before the "
    "pyxsd-catalog component publication commit; seed the verified bytes offline "
    f"from a local pyxsd-catalog checkout with {COMPONENT_ROOT_ENV}=/path/to/pyxsd-catalog."
)
#: Explicit cache-root override for this family; ``None`` follows *SETTINGS*.
CACHE_ROOT: Path | None = None
#: Catalog settings the family's store resolves against.
SETTINGS = CatalogSettings()
_SOURCE_BYTES = 80 * 1024 * 1024
_ALLOWED_ORIGINS = (
    "https://schemas.opengis.net",
    "https://www.w3.org",
    "https://docs.oasis-open.org",
    "https://raw.githubusercontent.com",
)


def _setup_hint(*names: str, refresh: bool = False) -> str:
    command = "uv run --with pyxsd-catalog python examples/citygml/download_sources.py"
    if refresh:
        command += " --force"
    options = " ".join(f"--only {name}" for name in names)
    return f"run: {command} {options} (pyxsd catalog fetch for {', '.join(names)})"


SETUP_HINT = _setup_hint("citygml-schema", "citygml-samples")


def cache_root() -> Path:
    """Return the cache root this family reads and writes."""
    return resolve_cache_root(SETTINGS, None if CACHE_ROOT is None else str(CACHE_ROOT))


def _store() -> VerifiedResourceStore:
    return VerifiedResourceStore(
        ResourceCache(cache_root()), ResourceLimits(source_bytes=_SOURCE_BYTES)
    )


def _authorize_pinned_origin(_record: ResourceRecord, _origins: tuple[ResourceOrigin, ...]) -> None:
    """Accept offline origins already matched by the store to an exact catalog pin."""


def _catalog_record(catalog: Catalog, ref: str, name: str) -> ResourceRecord:
    try:
        return cast(ResourceRecord, catalog.get(ref))
    except KeyError as exc:
        raise FileNotFoundError(
            f"Catalog resource {ref} not installed; {_setup_hint(name)}"
        ) from exc


def _view(record: ResourceRecord, name: str) -> ResolvedResource:
    store = _store()
    try:
        if record.url is None:
            return store.read_local(record, provenance=record.provenance)
        view = store.cached(
            record, provenance=record.provenance, authorize=_authorize_pinned_origin
        )
    except ResourceVerificationError as exc:
        raise ResourceVerificationError(f"{exc}; {_setup_hint(name, refresh=True)}") from exc
    if view is None:
        reason = f"Missing verified resource {record.id}; {_setup_hint(name)}"
        if record.id == OASIS_CATALOG_ID:
            reason += f". {OASIS_PUBLICATION_GATE}"
        raise FileNotFoundError(reason)
    return view


def resource(name: str) -> ResolvedResource:
    """Return the selected entry resource from the verified cache, offline.

    :raises KeyError: *name* is not a family source.
    :raises FileNotFoundError: The installed catalog or cached resource is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    ref = _ENTRY_REFS[name]
    catalog = Catalog.discover()
    return _view(_catalog_record(catalog, ref, name), name)


def _schema_locations(text: str) -> Iterator[str]:
    for match in re.finditer(r'schemaLocation="(http[^"]+)"', text):
        yield match.group(1)


def _mapped_path(
    resolver: XmlCatalogResolver, selected_paths: Mapping[str, str], url: str
) -> str | None:
    target = resolver.resolve_uri(url)
    if target is None:
        return None
    return selected_paths.get(target)


def _relative_target(source: Path, root: Path, entry: str) -> str:
    parents = source.parent.relative_to(root).parts
    return (Path(*[".."] * len(parents)) / entry).as_posix()


def _localize(root: Path, catalog: Catalog) -> None:
    catalog_record = _catalog_record(catalog, OASIS_CATALOG_ID, "citygml-schema")
    catalog_data = _view(catalog_record, "citygml-schema").read_bytes()
    resolver = XmlCatalogResolver(XmlCatalog.parse(catalog_data, uri=OASIS_CATALOG_URI))
    for path in sorted(root.rglob("*.xsd")):
        raw = path.read_bytes()
        text = original = raw.decode("utf-8")
        for url in sorted(set(_schema_locations(text))):
            target = _mapped_path(resolver, _SELECTED_PATHS, url)
            if target is None:
                continue
            relative = _relative_target(path, root, target)
            text = text.replace(f'schemaLocation="{url}"', f'schemaLocation="{relative}"')
        if text != original:
            path.write_text(text, encoding="utf-8")


@contextmanager
def materialize(name: str) -> Iterator[Path]:
    """Yield the schema entry inside a temporary localized verified tree.

    The selected files are written under their selected paths so relative and
    absolute schema imports resolve in place. Absolute schema URLs are mapped
    through the verified OASIS catalog to temporary relative paths; the
    verified cache bytes are never modified. The tree expires when the scope
    exits.

    :raises KeyError: *name* is not a family source.
    :raises FileNotFoundError: The installed catalog or cached resource is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    files = SECTION_FILES[name]
    with TemporaryDirectory() as directory:
        root = Path(directory)
        catalog = Catalog.discover()
        for relative, ref in files:
            selected = _view(_catalog_record(catalog, ref, name), name)
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(selected.read_bytes())
        _localize(root, catalog)
        yield root / SECTION_ENTRIES[name]


def samples(name: str) -> tuple[ResolvedResource, ...]:
    """Return the selected OGC sample models in selection order.

    The schema closure section ships no samples, so its result is empty.

    :raises KeyError: *name* is not a family source.
    """
    if name not in SECTION_FILES:
        raise KeyError(name)
    if name != "citygml-samples":
        return ()
    catalog = Catalog.discover()
    return tuple(_view(_catalog_record(catalog, ref, name), name) for ref in SOURCE_IDS[name])


def resolve_sample(name: str, relative: str) -> ResolvedResource:
    """Return a verified selected resource by its section-relative path.

    :raises KeyError: *name* is not a family source.
    :raises ValueError: *relative* uses a drive, a leading slash, a backslash,
        or a parent segment.
    :raises FileNotFoundError: The source or selected file is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    windows = PureWindowsPath(relative)
    if "\\" in relative or windows.drive or windows.anchor or ".." in relative.split("/"):
        raise ValueError(f"Unsafe sample path: {relative!r}")
    files = _SECTION_RESOURCES[name]
    try:
        ref = files[relative]
    except KeyError as exc:
        raise FileNotFoundError(f"Missing {name} sample {relative!r}; {_setup_hint(name)}") from exc
    catalog = Catalog.discover()
    return _view(_catalog_record(catalog, ref, name), name)


def _component_root(component_root: Path | None = None) -> Path | None:
    """Return an explicit component checkout root or the environment hook."""
    if component_root is not None:
        return Path(component_root)
    raw = os.environ.get(COMPONENT_ROOT_ENV)
    return Path(raw) if raw else None


def component_path(component_root: Path | None = None) -> Path:
    """Return the catalog-owned OASIS mapping inside a local checkout.

    :raises FileNotFoundError: No checkout hook is set or the component is absent.
    """
    root = _component_root(component_root)
    if root is None:
        raise FileNotFoundError(
            f"{OASIS_PUBLICATION_GATE} Set {COMPONENT_ROOT_ENV} to a pyxsd-catalog checkout."
        )
    path = root / "components" / COMPONENT_RELATIVE
    if not path.is_file():
        raise FileNotFoundError(
            f"Missing catalog component {path}. {OASIS_PUBLICATION_GATE} "
            f"Set {COMPONENT_ROOT_ENV} to a pyxsd-catalog checkout containing "
            f"components/{COMPONENT_RELATIVE}."
        )
    return path


def seed_component(
    *, component_root: Path | None = None, refresh: bool = False
) -> ResolvedResource:
    """Verify and store the OASIS mapping bytes from a local checkout.

    The pinned digest is checked by :meth:`VerifiedResourceStore.put` before
    admission, so altered local bytes fail closed.

    :raises FileNotFoundError: No checkout hook is set or the component is absent.
    :raises ResourceVerificationError: The local bytes do not match the pin.
    """
    catalog = Catalog.discover()
    record = _catalog_record(catalog, OASIS_CATALOG_ID, "citygml-schema")
    path = component_path(component_root)
    assert record.url is not None
    store = _store()
    store.put(
        record,
        ResourceData(record.url, path.read_bytes()),
        provenance=record.provenance,
        refresh=refresh,
    )
    return _view(record, "citygml-schema")


def missing_resources(name: str) -> tuple[str, ...]:
    """Return the closure resource IDs of *name* absent from the verified cache.

    :raises KeyError: *name* is not a family source.
    """
    if name not in SOURCE_IDS:
        raise KeyError(name)
    catalog = Catalog.discover()
    store = _store()
    refs = list(SOURCE_IDS[name])
    if name == "citygml-schema":
        refs.append(OASIS_CATALOG_ID)
    missing = []
    for ref in refs:
        record = _catalog_record(catalog, ref, name)
        if record.url is None:
            try:
                store.read_local(record, provenance=record.provenance)
            except (FileNotFoundError, ResourceVerificationError):
                missing.append(ref)
            continue
        if not store.contains(record):
            missing.append(ref)
    return tuple(missing)


def readiness_error(name: str) -> str | None:
    """Return a skip/fetch reason for *name*, or ``None`` when it is cached.

    A missing CityGML OASIS mapping names its pre-publication gate and the
    local component checkout hook.
    """
    missing = missing_resources(name)
    if not missing:
        return None
    reason = f"Missing verified resources {', '.join(missing)}; {_setup_hint(name)}"
    if OASIS_CATALOG_ID in missing:
        reason += f". {OASIS_PUBLICATION_GATE}"
    return reason


def fetch_sources(
    *,
    only: Iterable[str] | None = None,
    force: bool = False,
    component_root: Path | None = None,
) -> tuple[ResolvedResource, ...]:
    """Explicitly fetch and verify the selected CityGML closure and samples.

    Cached content is verified and reused unless *force* requests a refresh.
    HTTP upstreams are represented by separately verified HTTPS locators with
    the same pinned SHA-256, and every allowed origin is authorized explicitly.
    The ``citygml-schema`` selection includes the catalog's OASIS mapping;
    while its catalog-owned URL is publication-gated, pass *component_root* or
    set ``PYXSD_CATALOG_COMPONENT_ROOT`` to a local pyxsd-catalog checkout to
    seed the verified bytes from ``components/citygml/catalog.xml``.

    :raises KeyError: A name in *only* is not a family source.
    :raises FileNotFoundError: The publication-gated mapping is missing and no
        local checkout hook was supplied.
    """
    names = tuple(SOURCE_IDS if only is None else only)
    refs = [ref for name in names for ref in SOURCE_IDS[name]]
    include_oasis = "citygml-schema" in names
    catalog = Catalog.discover()
    remote = RemoteResourcePolicy(
        allowed_origins=_ALLOWED_ORIGINS,
        limits=RemoteLimits(response_bytes=_SOURCE_BYTES),
    )
    store = _store()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    seeded = None
    if include_oasis:
        root = _component_root(component_root)
        if root is not None:
            seeded = seed_component(component_root=root, refresh=force)
        else:
            refs.append(OASIS_CATALOG_ID)
    try:
        views = catalog.fetch(refs, store, policy, refresh=force)
    except ResourcePolicyError as exc:
        if include_oasis and COMPONENT_RELATIVE in str(exc):
            raise FileNotFoundError(
                f"{OASIS_CATALOG_ID}: {OASIS_PUBLICATION_GATE} ({exc})"
            ) from exc
        raise
    if seeded is not None:
        views = (*views, seeded)
    return views
