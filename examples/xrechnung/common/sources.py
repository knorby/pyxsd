"""Select the verified catalog resources used by the XRechnung example."""

from __future__ import annotations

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
    resolve_cache_root,
)
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy

_SELECTION = tomllib.loads(
    (Path(__file__).resolve().parents[1] / "sources.toml").read_text(encoding="utf-8")
)
EN16931_RULES = "catalog:pyxsd.official/resource/en16931-ubl-validation@validation-1.3.16"
XRECHNUNG_RULES = "catalog:pyxsd.official/resource/xrechnung-ubl-validation@2.6.0"
SOURCE_IDS = {
    "ubl-schema": _SELECTION["ubl-schema"]["resource"],
    "ubl-data": _SELECTION["ubl-data"]["resource"],
    "en16931-rules": EN16931_RULES,
    "xrechnung-rules": XRECHNUNG_RULES,
}
#: Explicit cache-root override for this family; ``None`` follows *SETTINGS*.
CACHE_ROOT: Path | None = None
#: Catalog settings the family's store resolves against.
SETTINGS = CatalogSettings()
_ARCHIVE_BYTES = 80 * 1024 * 1024  # The UBL 2.3 distribution exceeds 64 MiB.


def _setup_hint(*names: str, refresh: bool = False) -> str:
    command = "uv run --with ./catalog python examples/xrechnung/download_sources.py"
    if refresh:
        command += " --force"
    options = " ".join(f"--only {name}" for name in names)
    refs = ", ".join(SOURCE_IDS[name] for name in names)
    return f"run: {command} {options} (pyxsd catalog fetch for {refs})"


SETUP_HINT = _setup_hint("ubl-schema", "ubl-data")


def cache_root() -> Path:
    """Return the cache root this family reads and writes."""
    return resolve_cache_root(SETTINGS, None if CACHE_ROOT is None else str(CACHE_ROOT))


def _store() -> VerifiedResourceStore:
    return VerifiedResourceStore(
        ResourceCache(cache_root()), ResourceLimits(source_bytes=_ARCHIVE_BYTES)
    )


def _authorize_pinned_origin(_record: ResourceRecord, _origins: tuple[ResourceOrigin, ...]) -> None:
    """Accept offline origins already matched by the store to an exact official pin."""


def resource(name: str) -> ResolvedResource:
    """Return the selected archive member from the verified cache, offline.

    :raises KeyError: *name* is not a family source.
    :raises FileNotFoundError: The official catalog or cached resource is missing.
    :raises ResourceVerificationError: The cached bytes fail verification.
    """
    ref = SOURCE_IDS[name]
    catalog = Catalog.discover()
    try:
        record = cast(ResourceRecord, catalog.get(ref))
    except KeyError as exc:
        raise FileNotFoundError(
            f"Official catalog resource {ref} not installed; {_setup_hint(name)}"
        ) from exc
    try:
        view = _store().cached(
            record, provenance=record.provenance, authorize=_authorize_pinned_origin
        )
    except ResourceVerificationError as exc:
        raise ResourceVerificationError(f"{exc}; {_setup_hint(name, refresh=True)}") from exc
    if view is None:
        raise FileNotFoundError(f"Missing verified resource {ref}; {_setup_hint(name)}")
    return view


@contextmanager
def materialize(name: str) -> Iterator[Path]:
    """Yield the selected file within its archive tree for the duration of the scope.

    Relative references retain their upstream paths. The path expires when
    the context exits. Errors from :func:`resource` and extraction propagate.
    """
    selected = resource(name)
    archive = cast(ResolvedArchive, selected.archive)
    with archive.materialize() as root:
        yield root / cast(str, selected.archive_entry)


def samples(name: str) -> tuple[ResolvedResource, ...]:
    """Return the selected corpus's UBL invoices in archive-member order.

    :raises KeyError: *name* does not select a sample corpus.
    """
    prefix = _SELECTION[name]["sample_prefix"]
    archive = cast(ResolvedArchive, resource(name).archive)
    return tuple(
        archive.read_member(entry)
        for entry in archive.entry_names
        if entry.startswith(prefix) and entry.endswith("INVOICE_ubl.xml")
    )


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
    """Explicitly fetch and verify the four pinned resources or the named subset.

    Cached content is verified and reused unless *force* requests a refresh.
    :raises KeyError: A name in *only* is not a family source.
    """
    refs = tuple(SOURCE_IDS[name] for name in (SOURCE_IDS if only is None else only))
    catalog = Catalog.discover()
    remote = RemoteResourcePolicy(
        allowed_origins=(
            "https://codeload.github.com",
            "https://release-assets.githubusercontent.com",
        ),
        limits=RemoteLimits(response_bytes=_ARCHIVE_BYTES),
    )
    store = _store()
    policy = CatalogResourcePolicy(catalog, remote, store=store)
    return catalog.fetch(refs, store, policy, refresh=force)
