"""Select the verified catalog resources used by the MusicXML example."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import cast

from pyxsd.catalog import (
    Catalog,
    CatalogResourcePolicy,
    CatalogSettings,
    ResolvedArchive,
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

_SELECTION = tomllib.loads(
    (Path(__file__).resolve().parents[1] / "sources.toml").read_text(encoding="utf-8")
)
FAMILY_ROOT = Path(__file__).resolve().parents[1]
FAMILY = FAMILY_ROOT.name
SOURCE_IDS = {name: spec["resource"] for name, spec in _SELECTION.items()}
#: The catalog's OASIS mapping for MusicXML's absolute XML/XLink imports.
OASIS_CATALOG_ID = "catalog:pyxsd-catalog/resource/musicxml-oasis-catalog@1"
OASIS_CATALOG_URI = "https://www.musicxml.org/xsd/catalog.xml"
#: Explicit cache-root override for this family; ``None`` follows *SETTINGS*.
CACHE_ROOT: Path | None = None
#: Catalog settings the family's store resolves against.
SETTINGS = CatalogSettings()
_ARCHIVE_BYTES = 80 * 1024 * 1024


def _setup_hint(*names: str, refresh: bool = False) -> str:
    command = "uv run --with pyxsd-catalog python examples/musicxml/download_sources.py"
    if refresh:
        command += " --force"
    options = " ".join(f"--only {name}" for name in names)
    refs = ", ".join(SOURCE_IDS[name] for name in names)
    return f"run: {command} {options} (pyxsd catalog fetch for {refs})"


SETUP_HINT = _setup_hint("musicxml-schema")


def cache_root() -> Path:
    """Return the cache root this family reads and writes."""
    return resolve_cache_root(SETTINGS, None if CACHE_ROOT is None else str(CACHE_ROOT))


def _store() -> VerifiedResourceStore:
    return VerifiedResourceStore(
        ResourceCache(cache_root()), ResourceLimits(source_bytes=_ARCHIVE_BYTES)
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
        raise FileNotFoundError(f"Missing verified resource {record.id}; {_setup_hint(name)}")
    return view


def resource(name: str) -> ResolvedResource:
    """Return the selected archive member from the verified cache, offline.

    :raises KeyError: *name* is not a family source.
    :raises FileNotFoundError: The installed catalog or cached resource is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    spec = _SELECTION[name]
    catalog = Catalog.discover()
    return _view(_catalog_record(catalog, spec["resource"], name), name)


def _schema_locations(text: str) -> Iterator[str]:
    for match in re.finditer(r'schemaLocation="(http[^"]+)"', text):
        yield match.group(1)


def _member_for(
    resolver: XmlCatalogResolver,
    catalog: Catalog,
    archive: ResolvedArchive,
    url: str,
) -> str | None:
    target = resolver.resolve_uri(url)
    if target is None or not target.startswith("catalog:"):
        return None
    record = cast(ResourceRecord, catalog.get(target))
    entry = record.archive_entry
    if entry is None or entry not in archive.entries:
        return None
    return entry


def _relative_target(source: Path, root: Path, entry: str) -> str:
    parents = source.parent.relative_to(root).parts
    return (Path(*[".."] * len(parents)) / entry).as_posix()


def _localize(archive: ResolvedArchive, root: Path) -> None:
    catalog = Catalog.discover()
    catalog_record = _catalog_record(catalog, OASIS_CATALOG_ID, "musicxml-schema")
    catalog_data = _view(catalog_record, "musicxml-schema").read_bytes()
    resolver = XmlCatalogResolver(XmlCatalog.parse(catalog_data, uri=OASIS_CATALOG_URI))
    for path in sorted(root.rglob("*.xsd")):
        raw = path.read_bytes()
        text = original = raw.decode("utf-8")
        for url in sorted(set(_schema_locations(text))):
            entry = _member_for(resolver, catalog, archive, url)
            if entry is None:
                continue
            relative = _relative_target(path, root, entry)
            text = text.replace(f'schemaLocation="{url}"', f'schemaLocation="{relative}"')
        if text != original:
            path.write_text(text, encoding="utf-8")


@contextmanager
def materialize(name: str) -> Iterator[Path]:
    """Yield the localized schema entry inside an archive tree for this scope.

    MusicXML's archive imports XML and XLink schema companions by absolute
    URL. The catalog's verified OASIS mapping identifies those members; a
    temporary rewrite of the materialized tree keeps every embedded import
    relative while the verified archive itself stays unchanged. The tree
    expires when the context exits.

    :raises KeyError: *name* is not a family source.
    :raises FileNotFoundError: The installed catalog or cached resource is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    selected = resource(name)
    archive = cast(ResolvedArchive, selected.archive)
    with archive.materialize() as root:
        _localize(archive, root)
        yield root / cast(str, selected.archive_entry)


def samples(name: str) -> tuple[ResolvedResource, ...]:
    """Return the archive's sample corpus; MusicXML 4.0 ships no scores.

    :raises KeyError: *name* is not a family source.
    """
    if name not in _SELECTION:
        raise KeyError(name)
    return ()


def resolve_sample(name: str, relative: str) -> ResolvedResource:
    """Return a verified archive member by its archive-relative POSIX path.

    :raises ValueError: *relative* uses a drive, a leading slash, a backslash,
        or a parent segment.
    :raises FileNotFoundError: The source or member is missing.
    """
    windows = PureWindowsPath(relative)
    if "\\" in relative or windows.drive or windows.anchor or ".." in relative.split("/"):
        raise ValueError(f"Unsafe sample path: {relative!r}")
    archive = cast(ResolvedArchive, resource(name).archive)
    try:
        return archive.read_member(relative)
    except KeyError as exc:
        raise FileNotFoundError(f"Missing {name} sample {relative!r}; {_setup_hint(name)}") from exc


def fetch_sources(
    *, only: Iterable[str] | None = None, force: bool = False
) -> tuple[ResolvedResource, ...]:
    """Explicitly fetch and verify the pinned MusicXML schema closure.

    Cached content is verified and reused unless *force* requests a refresh.
    The ``musicxml-schema`` selection includes the catalog's OASIS mapping that
    localizes MusicXML's absolute XML/XLink imports.
    :raises KeyError: A name in *only* is not a family source.
    """
    selected = tuple(SOURCE_IDS if only is None else only)
    refs = tuple(SOURCE_IDS[name] for name in selected)
    if "musicxml-schema" in selected:
        refs += (OASIS_CATALOG_ID,)
    catalog = Catalog.discover()
    remote = RemoteResourcePolicy(
        allowed_origins=(
            "https://codeload.github.com",
            "https://release-assets.githubusercontent.com",
            "https://github.com",
            "https://raw.githubusercontent.com",
        ),
        limits=RemoteLimits(response_bytes=_ARCHIVE_BYTES),
    )
    store = _store()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    return catalog.fetch(refs, store, policy, refresh=force)
