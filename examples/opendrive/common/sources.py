"""Select the verified catalog resources used by the OpenDRIVE example."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Iterator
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
    resolve_cache_root,
)
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy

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
#: Explicit cache-root override for this family; ``None`` follows *SETTINGS*.
CACHE_ROOT: Path | None = None
#: Catalog settings the family's store resolves against.
SETTINGS = CatalogSettings()
_SOURCE_BYTES = 80 * 1024 * 1024


def _setup_hint(*names: str, refresh: bool = False) -> str:
    command = "uv run --with ./catalog python examples/opendrive/download_sources.py"
    if refresh:
        command += " --force"
    options = " ".join(f"--only {name}" for name in names)
    refs = ", ".join(ref for name in names for ref in SOURCE_IDS[name])
    return f"run: {command} {options} (pyxsd catalog fetch for {refs})"


SETUP_HINT = _setup_hint("opendrive-schema", "opendrive-data")


def cache_root() -> Path:
    """Return the cache root this family reads and writes."""
    return resolve_cache_root(SETTINGS, None if CACHE_ROOT is None else str(CACHE_ROOT))


def _store() -> VerifiedResourceStore:
    return VerifiedResourceStore(
        ResourceCache(cache_root()), ResourceLimits(source_bytes=_SOURCE_BYTES)
    )


def _authorize_pinned_origin(_record: ResourceRecord, _origins: tuple[ResourceOrigin, ...]) -> None:
    """Accept offline origins already matched by the store to an exact official pin."""


def _official_record(catalog: Catalog, ref: str, name: str) -> ResourceRecord:
    try:
        return cast(ResourceRecord, catalog.get(ref))
    except KeyError as exc:
        raise FileNotFoundError(
            f"Official catalog resource {ref} not installed; {_setup_hint(name)}"
        ) from exc


def _view(record: ResourceRecord, name: str) -> ResolvedResource:
    store = _store()
    try:
        view = store.cached(
            record, provenance=record.provenance, authorize=_authorize_pinned_origin
        )
    except ResourceVerificationError as exc:
        raise ResourceVerificationError(f"{exc}; {_setup_hint(name, refresh=True)}") from exc
    if view is None:
        raise FileNotFoundError(f"Missing verified resource {record.id}; {_setup_hint(name)}")
    return view


def resource(name: str) -> ResolvedResource:
    """Return the selected entry resource from the verified cache, offline.

    :raises KeyError: *name* is not a family source.
    :raises FileNotFoundError: The official catalog or cached resource is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    ref = _ENTRY_REFS[name]
    catalog = Catalog.discover()
    return _view(_official_record(catalog, ref, name), name)


@contextmanager
def materialize(name: str) -> Iterator[Path]:
    """Yield the section's entry file inside a temporary verified tree.

    Selected files are written under their selected names so relative schema
    imports resolve in place. The tree expires when the context exits.

    :raises KeyError: *name* is not a family source.
    :raises FileNotFoundError: The official catalog or cached resource is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    files = SECTION_FILES[name]
    with TemporaryDirectory() as directory:
        root = Path(directory)
        catalog = Catalog.discover()
        for relative, ref in files:
            selected = _view(_official_record(catalog, ref, name), name)
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(selected.read_bytes())
        yield root / SECTION_ENTRIES[name]


def samples(name: str) -> tuple[ResolvedResource, ...]:
    """Return the selected networks' verified resources in selection order.

    The schema closure ships no samples, so its result is empty.

    :raises KeyError: *name* is not a family source.
    """
    if name not in SECTION_FILES:
        raise KeyError(name)
    if name != "opendrive-data":
        return ()
    catalog = Catalog.discover()
    return tuple(_view(_official_record(catalog, ref, name), name) for ref in SOURCE_IDS[name])


def resolve_sample(name: str, relative: str) -> ResolvedResource:
    """Return a verified selected resource by its section-relative file name.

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
    return _view(_official_record(catalog, ref, name), name)


def fetch_sources(
    *, only: Iterable[str] | None = None, force: bool = False
) -> tuple[ResolvedResource, ...]:
    """Explicitly fetch and verify the selected OpenDRIVE resources.

    Cached content is verified and reused unless *force* requests a refresh.

    :raises KeyError: A name in *only* is not a family source.
    """
    names = tuple(SOURCE_IDS if only is None else only)
    refs = tuple(ref for name in names for ref in SOURCE_IDS[name])
    catalog = Catalog.discover()
    remote = RemoteResourcePolicy(
        allowed_origins=("https://raw.githubusercontent.com",),
        limits=RemoteLimits(response_bytes=_SOURCE_BYTES),
    )
    store = _store()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    return catalog.fetch(refs, store, policy, refresh=force)
