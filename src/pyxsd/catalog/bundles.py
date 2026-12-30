"""Build and import verified offline content bundles for catalog formulas."""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import os
import re
import stat
import sys
import tarfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import IO, Any, cast
from urllib.parse import urlsplit

from pyxsd.catalog.errors import CatalogError, CatalogIdentityError, ResourceUnavailable
from pyxsd.catalog.formulas import (
    ResolvedFormula,
    _route_transforms,
    _select_route_transports,
    formula_closure,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind
from pyxsd.catalog.lock import CatalogLock
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import FormulaRecord, ResourceRecord
from pyxsd.catalog.registry import Catalog
from pyxsd.catalog.resources import ResolvedArchive, VerifiedResourceStore, _package_path
from pyxsd.catalog.settings import FetchMode
from pyxsd.extension_policy import _PolicyInput
from pyxsd.pipeline.errors import Remediation
from pyxsd.resource_policy import ResourceData

__all__ = [
    "BundleCodecUnavailable",
    "BundleError",
    "BundleIndex",
    "BundleLicense",
    "BundleReport",
    "BundleResource",
    "build_bundle",
    "import_bundle",
    "install_bundle",
]

_CHUNK = 65_536
_WINDOW_LOG_MAX = 23
_DIGEST = re.compile(r"[0-9a-f]{64}")
_LICENSE_MEMBER = re.compile(r"licenses/[A-Za-z0-9][A-Za-z0-9._-]*")
_INDEX_KEYS = frozenset(
    {
        "version",
        "formula",
        "namespace",
        "manifest_revision",
        "release",
        "records",
        "resources",
        "notice",
        "licenses",
    }
)
_RESOURCE_KEYS = frozenset(
    {
        "resource_id",
        "member",
        "digest",
        "size",
        "archive_entry",
        "entry_sha256",
        "license",
        "source_url",
    }
)
_LICENSE_KEYS = frozenset({"resource_id", "member", "license"})


class BundleError(CatalogError):
    """A bundle cannot be built, read, or imported.

    Optional ``remediation`` must be an exact :class:`~pyxsd.pipeline.Remediation`
    or this constructor raises :exc:`TypeError`.
    """

    def __init__(self, message: str, *, remediation: Remediation | None = None) -> None:
        super().__init__(message)
        if remediation is not None and type(remediation) is not Remediation:
            raise TypeError("remediation must be a Remediation or None")
        self.remediation = remediation


class BundleCodecUnavailable(BundleError):
    """The Zstandard codec for this Python is not installed."""


@dataclass(frozen=True, slots=True)
class BundleResource:
    """One resource entry in a version 1 bundle index."""

    resource_id: str
    member: str
    digest: str
    size: int
    archive_entry: str | None
    entry_sha256: str | None
    license: str | None
    source_url: str | None


@dataclass(frozen=True, slots=True)
class BundleLicense:
    """One upstream license member listed by a bundle index."""

    resource_id: str
    member: str
    license: str


@dataclass(frozen=True, slots=True)
class BundleIndex:
    """The deterministic version 1 index stored in bundle.json."""

    version: int
    formula: str
    namespace: str
    manifest_revision: str
    release: str | None
    records: tuple[str, ...]
    resources: tuple[BundleResource, ...]
    notice: str
    licenses: tuple[BundleLicense, ...]


@dataclass(frozen=True, slots=True)
class BundleReport:
    """The outcome of importing one verified bundle."""

    formula: str
    records: tuple[str, ...]
    resources: tuple[str, ...]
    imported: tuple[str, ...]
    existing: tuple[str, ...]
    index_digest: str
    notice: str


# ---------------------------------------------------------------------------
# Zstandard codec adapter


def _codec_guidance() -> str:
    """Return copy-pastable setup guidance for a missing bundle codec."""
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    return (
        f"Zstandard codec is not installed for Python {version}.\n"
        'Install it with: python -m pip install "pyxsd[bundles]"\n'
        "For an offline environment, provision the wheel for backports.zstd and install:\n"
        '  python -m pip install --no-index --find-links <wheel-dir> "pyxsd[bundles]"'
    )


def _load_codec() -> Any:
    """Load stdlib Zstandard on Python 3.14+ and backports.zstd below it."""
    module = "compression.zstd" if sys.version_info >= (3, 14) else "backports.zstd"
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise BundleCodecUnavailable(_codec_guidance()) from exc


def _codec_version(module: Any) -> str:
    """Return the reported Zstandard library version of one codec module."""
    version = getattr(module, "zstd_version", None)
    if callable(version):
        return str(version())
    if isinstance(version, str):
        return version
    return str(getattr(module, "__version__", "unknown"))


def _bundle_codec_status() -> tuple[bool, str]:
    """Report whether the bundle codec is available, with version or guidance."""
    try:
        module = _load_codec()
    except BundleCodecUnavailable as exc:
        return False, str(exc)
    return True, _codec_version(module)


def _compress_writer(fileobj: IO[bytes]) -> IO[bytes]:
    """Wrap a binary stream with deterministic level-3 Zstandard compression."""
    module = _load_codec()
    return cast(IO[bytes], module.open(fileobj, "wb", level=3))


class _BoundedReader:
    """Count decompressed bytes and fail once a budget is exceeded."""

    def __init__(self, raw: IO[bytes], max_expanded: int) -> None:
        self._raw = raw
        self._max_expanded = max_expanded
        self._count = 0

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(size)
        self._count += len(data)
        if self._count > self._max_expanded:
            raise BundleError(
                f"bundle expands beyond {self._max_expanded} bytes (ResourceLimits.total_bytes)"
            )
        return data

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def close(self) -> None:
        self._raw.close()


def _decompress_reader(fileobj: IO[bytes], *, max_expanded: int) -> IO[bytes]:
    """Wrap a stream with bounded-window Zstandard decompression and counting."""
    module = _load_codec()
    raw = cast(
        IO[bytes],
        module.open(
            fileobj,
            "rb",
            options={module.DecompressionParameter.window_log_max: _WINDOW_LOG_MAX},
        ),
    )
    return cast(IO[bytes], _BoundedReader(raw, max_expanded))


# ---------------------------------------------------------------------------
# shared helpers


def _path_argument(value: str | os.PathLike[str], label: str) -> Path:
    """Return one path argument as a :class:`Path` or raise :exc:`TypeError`."""
    if not isinstance(value, (str, os.PathLike)):
        raise TypeError(f"{label} must be a path")
    text = os.fspath(value)
    if not isinstance(text, str):
        raise TypeError(f"{label} must be a text path")
    return Path(text)


def _allow_cached(record: ResourceRecord, origins: object) -> None:
    """Accept cached bytes whose origins the store already matched to the record URL."""
    return None


def _license_label(record: ResourceRecord) -> str:
    return record.license or "NOASSERTION"


def _is_license_entry(name: str) -> bool:
    basename = name.rsplit("/", 1)[-1].lower()
    return basename in ("license", "copying") or basename.startswith(("license.", "copying."))


def _notice_text(
    *,
    formula: str,
    namespace: str,
    manifest_revision: str,
    release: str | None,
    records: tuple[str, ...],
    resources: tuple[BundleResource, ...],
) -> str:
    """Render the deterministic NOTICE text for one bundle index."""
    lines = [
        "pyxsd catalog bundle",
        f"formula: {formula}",
        f"namespace: {namespace}",
        f"manifest_revision: {manifest_revision}",
        f"release: {release or 'unreleased'}",
        "records:",
        *(f"  {record}" for record in records),
        "resources:",
        *(
            f"  {item.resource_id}  {item.license or 'NOASSERTION'}  {item.source_url or 'package'}"
            for item in resources
        ),
    ]
    return "\n".join(lines) + "\n"


def _index_document(index: BundleIndex) -> dict[str, object]:
    """Project one bundle index to its bundle.json document."""
    return {
        "version": index.version,
        "formula": index.formula,
        "namespace": index.namespace,
        "manifest_revision": index.manifest_revision,
        "release": index.release,
        "records": list(index.records),
        "resources": [
            {
                "resource_id": item.resource_id,
                "member": item.member,
                "digest": item.digest,
                "size": item.size,
                "archive_entry": item.archive_entry,
                "entry_sha256": item.entry_sha256,
                "license": item.license,
                "source_url": item.source_url,
            }
            for item in index.resources
        ],
        "notice": index.notice,
        "licenses": [
            {
                "resource_id": item.resource_id,
                "member": item.member,
                "license": item.license,
            }
            for item in index.licenses
        ],
    }


def _canonical_bytes(document: object) -> bytes:
    """Encode one JSON document canonically with a final newline."""
    text = json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
    return (text + "\n").encode("utf-8")


def _tarinfo(name: str, size: int) -> tarfile.TarInfo:
    """Create one deterministic regular-file tar member header."""
    info = tarfile.TarInfo(name)
    info.size = size
    info.mtime = 0
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.type = tarfile.REGTYPE
    return info


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    tar.addfile(_tarinfo(name, len(data)), io.BytesIO(data))


def _add_file(tar: tarfile.TarFile, name: str, path: Path) -> None:
    with path.open("rb") as stream:
        tar.addfile(_tarinfo(name, path.stat().st_size), stream)


# ---------------------------------------------------------------------------
# building


def build_bundle(
    formula: ResolvedFormula,
    store: VerifiedResourceStore,
    destination: Path,
    *,
    catalog: Catalog,
    transforms: Iterable[object] = (),
    transports: Mapping[Any, str] | None = None,
    providers: Any = None,
    policy: CatalogResourcePolicy | None = None,
    trusted: bool = True,
    extension_policy: _PolicyInput = None,
) -> BundleIndex:
    """Write the selected content closure of one resolved formula as a verified bundle.

    The bundle carries the formula's declared closure plus the dependencies
    and content of the exact ordered ``transforms`` selected for its route;
    unselected transform alternatives contribute nothing. ``transports``
    selects one declared mode for each route transform; when omitted, the
    first locally available declared mode is selected with the shared
    requirement inspection, provider transport support, policy, store, and
    trusted-local restriction used by route planning and locking. Unmapped
    non-step transforms such as profile actions use their declared default
    mode. ``extension_policy`` selects any additional content requirements.
    The selection is not written to the version 1 index; the matching
    :class:`~pyxsd.catalog.CatalogLock` records it.

    Only verified cache bytes are read; nothing is fetched, installed, or
    executed. Archive-backed resources are bundled as their complete
    verified source archives, and identical bytes are stored once by
    digest. Package-backed resources are verified against their local
    package reads and included in the closure with a null ``source_url``,
    so a bundle always carries the whole declared content of its selection.
    The destination is replaced atomically only after the whole
    bundle is written.

    :raises TypeError: An argument has an unsupported type.
    :raises BundleCodecUnavailable: The Zstandard codec is not installed.
    :raises BundleError: A closure resource is neither URL-backed nor
        package-backed, or is not in the verified cache, the formula lacks
        manifest provenance, or the bundle cannot be written.
    """
    if not isinstance(formula, ResolvedFormula):
        raise TypeError("formula must be a ResolvedFormula")
    if type(store) is not VerifiedResourceStore:
        raise TypeError("store must be a VerifiedResourceStore")
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")
    dest = _path_argument(destination, "destination")
    if dest.is_dir():
        raise BundleError(f"bundle destination {dest} is a directory")
    provenance = formula.formula.provenance
    if provenance is None:
        raise BundleError(f"formula {formula.formula.id} has no manifest provenance to bundle")
    _load_codec()
    selected = _route_transforms(catalog, formula.formula, transforms)
    selected_transports = _select_route_transports(
        catalog,
        formula,
        selected,
        transports=transports,
        providers=providers,
        policy=policy,
        store=store,
        trusted=trusted,
    )
    closure = formula_closure(
        formula,
        catalog=catalog,
        extension_policy=extension_policy,
        transforms=selected,
        transports=selected_transports,
    )

    with TemporaryDirectory(prefix="pyxsd-bundle-") as stage_dir:
        stage = Path(stage_dir)
        objects: dict[str, Path] = {}
        license_files: dict[str, tuple[str, Path]] = {}
        seen_licenses: set[tuple[str, str]] = set()
        licenses: list[BundleLicense] = []
        resources: list[BundleResource] = []
        for record in closure.resources:
            if record.url is None:
                assert record.path is not None
                if _package_path(record.path, record.provenance) is None:
                    raise BundleError(
                        f"resource {record.id} is not URL-backed; "
                        "release bundles require HTTPS-pinned content"
                    )
                view = store.read_local(record, provenance=record.provenance)
            else:
                cached_view = store.cached(
                    record, provenance=record.provenance, authorize=_allow_cached
                )
                if cached_view is None:
                    raise BundleError(
                        f"resource {record.id} is not in the verified cache; "
                        f"run: pyxsd catalog fetch {record.id}"
                    )
                view = cached_view
            if record.archive_entry is not None:
                archive = cast(ResolvedArchive, view.archive)
                content = archive.read_bytes()
                entry_sha256 = record.entry_sha256
            else:
                content = view.read_bytes()
                entry_sha256 = None
            digest = record.sha256
            if digest not in objects:
                staged = stage / f"object-{digest}"
                staged.write_bytes(content)
                objects[digest] = staged
            resources.append(
                BundleResource(
                    str(record.id),
                    f"objects/{digest}",
                    digest,
                    len(content),
                    record.archive_entry,
                    entry_sha256,
                    record.license,
                    record.url,
                )
            )
            if record.archive_entry is not None:
                for entry_name in archive.entry_names:
                    if not _is_license_entry(entry_name):
                        continue
                    data = archive.read_member(entry_name).read_bytes()
                    license_digest = sha256(data).hexdigest()
                    if license_digest not in license_files:
                        member = f"licenses/{record.name.lower()[:64]}-{license_digest[:12]}"
                        staged = stage / f"license-{license_digest}"
                        staged.write_bytes(data)
                        license_files[license_digest] = (member, staged)
                    if (str(record.id), license_digest) not in seen_licenses:
                        seen_licenses.add((str(record.id), license_digest))
                        licenses.append(
                            BundleLicense(
                                str(record.id),
                                license_files[license_digest][0],
                                _license_label(record),
                            )
                        )

        sorted_resources = tuple(sorted(resources, key=lambda item: item.resource_id))
        sorted_licenses = tuple(sorted(licenses, key=lambda item: (item.member, item.resource_id)))
        records = tuple(sorted(str(record.id) for record in closure.records))
        notice = _notice_text(
            formula=str(formula.formula.id),
            namespace=formula.formula.namespace,
            manifest_revision=provenance.manifest_revision,
            release=None,
            records=records,
            resources=sorted_resources,
        )
        index = BundleIndex(
            version=1,
            formula=str(formula.formula.id),
            namespace=formula.formula.namespace,
            manifest_revision=provenance.manifest_revision,
            release=None,
            records=records,
            resources=sorted_resources,
            notice="NOTICE",
            licenses=sorted_licenses,
        )
        index_bytes = _canonical_bytes(_index_document(index))

        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                dir=dest.parent,
                prefix=f"{dest.name}.",
                suffix=".tmp",
                delete=False,
            ) as raw:
                temporary = Path(raw.name)
                writer = _compress_writer(raw)
                try:
                    with tarfile.open(
                        fileobj=writer, mode="w|", format=tarfile.USTAR_FORMAT
                    ) as tar:
                        _add_bytes(tar, "bundle.json", index_bytes)
                        _add_bytes(tar, "NOTICE", notice.encode("utf-8"))
                        for member, staged in sorted(
                            license_files.values(), key=lambda item: item[0]
                        ):
                            _add_file(tar, member, staged)
                        for digest in sorted(objects):
                            _add_file(tar, f"objects/{digest}", objects[digest])
                finally:
                    writer.close()
                raw.flush()
                os.fsync(raw.fileno())
            assert temporary is not None
            os.replace(temporary, dest)
        except (BundleError, OSError) as exc:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            if isinstance(exc, BundleError):
                raise
            raise BundleError(f"could not write bundle {dest}: {exc}") from exc
    return index


# ---------------------------------------------------------------------------
# importing


def _bundle_id(text: object, label: str) -> CatalogId:
    """Parse one bundle index identity or raise :exc:`BundleError`."""
    if not isinstance(text, str):
        raise BundleError(f"bundle {label} must be a string")
    try:
        return CatalogId.parse(text)
    except CatalogIdentityError as exc:
        raise BundleError(f"bundle {label} {text!r} is invalid: {exc.message}") from exc


def _string_tuple(value: object, label: str) -> tuple[str, ...]:
    """Validate one bundle index string array."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise BundleError(f"bundle {label} must be an array of strings")
    return tuple(value)


def _parse_index(
    raw: bytes, catalog: Catalog
) -> tuple[BundleIndex, dict[str, ResourceRecord], list[str]]:
    """Parse and validate bundle.json against the trusted catalog records."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleError("bundle.json is not valid UTF-8") from exc

    def no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise BundleError(f"bundle.json repeats key {key!r}")
            result[key] = value
        return result

    def reject_constant(constant: str) -> object:
        raise BundleError(f"bundle.json contains {constant}")

    try:
        document = json.loads(text, object_pairs_hook=no_duplicates, parse_constant=reject_constant)
    except BundleError:
        raise
    except (ValueError, RecursionError) as exc:
        raise BundleError(f"bundle.json is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise BundleError("bundle.json must be a JSON object")
    if _canonical_bytes(document) != raw:
        raise BundleError("bundle.json is not canonical JSON")
    if set(document) != _INDEX_KEYS:
        raise BundleError(
            f"bundle.json keys {sorted(document)} do not match the version 1 bundle index keys"
        )
    version = document["version"]
    if type(version) is not int or version != 1:
        raise BundleError(f"unsupported bundle version {version!r}; this pyxsd reads version 1")
    formula_id = _bundle_id(document["formula"], "formula")
    if formula_id.kind is not CatalogKind.FORMULA:
        raise BundleError(
            f"bundle formula {formula_id} is a {formula_id.kind.value}, not a formula"
        )
    namespace = document["namespace"]
    if namespace != formula_id.namespace:
        raise BundleError(
            f"bundle namespace {namespace!r} does not match formula namespace {formula_id.namespace!r}"
        )
    revision = document["manifest_revision"]
    if not isinstance(revision, str) or not revision.strip():
        raise BundleError("bundle manifest_revision must be a nonblank string")
    if document["release"] is not None:
        raise BundleError("version 1 bundles record no release; release must be null")
    if document["notice"] != "NOTICE":
        raise BundleError(f"bundle notice must be 'NOTICE', got {document['notice']!r}")

    formula_record = catalog.records.get(formula_id)
    if not isinstance(formula_record, FormulaRecord):
        raise BundleError(f"bundle formula {formula_id} is not a formula record in the catalog")
    record_revision = getattr(formula_record.provenance, "manifest_revision", None)
    if record_revision != revision:
        raise BundleError(
            f"bundle manifest_revision {revision!r} does not match catalog formula "
            f"{formula_id} revision {record_revision!r}"
        )

    records = _string_tuple(document["records"], "records")
    if list(records) != sorted(records):
        raise BundleError("bundle records must be sorted by canonical ID")
    if len(set(records)) != len(records):
        raise BundleError("bundle records repeat an ID")
    for record_id in records:
        parsed = _bundle_id(record_id, "record")
        if parsed not in catalog.records:
            raise BundleError(f"bundle record {record_id} is not in the catalog")

    raw_resources = document["resources"]
    if not isinstance(raw_resources, list):
        raise BundleError("bundle resources must be an array")
    resources: list[BundleResource] = []
    by_id: dict[str, ResourceRecord] = {}
    for item in raw_resources:
        if not isinstance(item, dict) or set(item) != _RESOURCE_KEYS:
            raise BundleError(f"bundle resource entry {item!r} has the wrong keys")
        resource_id = item["resource_id"]
        parsed = _bundle_id(resource_id, "resource_id")
        if parsed.kind is not CatalogKind.RESOURCE:
            raise BundleError(
                f"bundle resource {resource_id} is a {parsed.kind.value}, not a resource"
            )
        if str(parsed) in by_id:
            raise BundleError(f"bundle repeats resource {resource_id}")
        record = catalog.records.get(parsed)
        if not isinstance(record, ResourceRecord):
            raise BundleError(
                f"bundle resource {resource_id} is not a resource record in the catalog"
            )
        if record.url is None:
            assert record.path is not None
            if _package_path(record.path, record.provenance) is None:
                raise BundleError(
                    f"bundle resource {resource_id} is not URL-backed; "
                    "release bundles require HTTPS-pinned content"
                )
        digest = item["digest"]
        if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
            raise BundleError(f"bundle resource {resource_id} digest {digest!r} is not SHA-256")
        size = item["size"]
        if type(size) is not int or size < 0:
            raise BundleError(
                f"bundle resource {resource_id} size {size!r} is not a non-negative integer"
            )
        if item["member"] != f"objects/{digest}":
            raise BundleError(
                f"bundle resource {resource_id} member {item['member']!r} is not its objects/<digest> path"
            )
        if item["source_url"] != record.url:
            raise BundleError(
                f"bundle resource {resource_id} source_url does not match the catalog record"
            )
        if digest != record.sha256:
            raise BundleError(
                f"bundle resource {resource_id} digest does not match the catalog record"
            )
        if item["archive_entry"] != record.archive_entry:
            raise BundleError(
                f"bundle resource {resource_id} archive_entry does not match the catalog record"
            )
        if item["entry_sha256"] != record.entry_sha256:
            raise BundleError(
                f"bundle resource {resource_id} entry_sha256 does not match the catalog record"
            )
        if record.byte_size is not None and size != record.byte_size:
            raise BundleError(
                f"bundle resource {resource_id} size does not match the catalog byte_size"
            )
        if item["license"] != record.license:
            raise BundleError(
                f"bundle resource {resource_id} license does not match the catalog record"
            )
        resources.append(
            BundleResource(
                str(parsed),
                cast(str, item["member"]),
                digest,
                size,
                cast("str | None", item["archive_entry"]),
                cast("str | None", item["entry_sha256"]),
                cast("str | None", item["license"]),
                record.url,
            )
        )
        by_id[str(parsed)] = record
    if [item.resource_id for item in resources] != sorted(item.resource_id for item in resources):
        raise BundleError("bundle resources must be sorted by canonical ID")

    raw_licenses = document["licenses"]
    if not isinstance(raw_licenses, list):
        raise BundleError("bundle licenses must be an array")
    licenses: list[BundleLicense] = []
    seen_licenses: set[tuple[str, str]] = set()
    for item in raw_licenses:
        if not isinstance(item, dict) or set(item) != _LICENSE_KEYS:
            raise BundleError(f"bundle license entry {item!r} has the wrong keys")
        resource_id = item["resource_id"]
        if not isinstance(resource_id, str) or resource_id not in by_id:
            raise BundleError(f"bundle license names undeclared resource {resource_id!r}")
        member = item["member"]
        if not isinstance(member, str) or _LICENSE_MEMBER.fullmatch(member) is None:
            raise BundleError(
                f"bundle license member {member!r} is not a safe licenses/<name> path"
            )
        if (resource_id, member) in seen_licenses:
            raise BundleError(f"bundle repeats license {resource_id} {member}")
        seen_licenses.add((resource_id, member))
        if item["license"] != _license_label(by_id[resource_id]):
            raise BundleError(f"bundle license {member} does not match the catalog record")
        licenses.append(BundleLicense(resource_id, member, cast(str, item["license"])))
    if [item.member for item in licenses] != sorted(item.member for item in licenses):
        raise BundleError("bundle licenses must be sorted by member")

    index = BundleIndex(
        version=1,
        formula=str(formula_id),
        namespace=formula_id.namespace,
        manifest_revision=revision,
        release=None,
        records=records,
        resources=tuple(resources),
        notice="NOTICE",
        licenses=tuple(licenses),
    )
    expected = [
        "bundle.json",
        "NOTICE",
        *sorted({item.member for item in licenses}),
        *sorted({item.member for item in resources}),
    ]
    return index, by_id, expected


def _check_lock(index: BundleIndex, lock: CatalogLock | None) -> None:
    """Require one bundle index to be contained in a trusted lock selection."""
    if lock is None:
        return
    if lock._formula is None or str(lock._formula) != index.formula:
        raise BundleError(
            f"lock records formula {lock._formula}, not bundle formula {index.formula}"
        )
    missing_records = sorted(set(index.records) - set(lock._records))
    if missing_records:
        raise BundleError(f"lock does not record bundle record {missing_records[0]}")
    resource_ids = {item.resource_id for item in index.resources}
    omitted = sorted(lock._resources.keys() - resource_ids)
    if omitted:
        raise BundleError(f"bundle does not carry locked resource {omitted[0]}")
    for referenced in lock._resource_refs.values():
        if referenced not in resource_ids:
            raise BundleError(
                f"lock resource_refs names {referenced}, which the bundle does not carry"
            )
    for item in index.resources:
        locked = lock._resources.get(item.resource_id)
        if locked is None or locked.sha256 != item.digest:
            raise BundleError(
                f"lock does not record bundle resource {item.resource_id} with its digest"
            )


def _read_member_bytes(stream: IO[bytes], maximum: int, label: str) -> bytes:
    """Read one tar member with a size bound."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > maximum:
            raise BundleError(
                f"bundle member {label} exceeds the {maximum}-byte member limit",
                remediation=Remediation(
                    "A bundle member exceeds the ZIP member byte budget.",
                    configuration_keys=("member_bytes",),
                ),
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _stage_member(
    tar: tarfile.TarFile, member: tarfile.TarInfo, destination: Path, maximum: int
) -> tuple[str, int]:
    """Stream one tar member to a staged file, hashing as it goes."""
    stream = cast(IO[bytes], tar.extractfile(member))
    hasher = hashlib.sha256()
    size = 0
    with destination.open("xb") as output:
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            size += len(chunk)
            if size > maximum:
                raise BundleError(
                    f"bundle member {member.name} exceeds the {maximum}-byte member limit",
                    remediation=Remediation(
                        "A bundle member exceeds the ZIP member byte budget.",
                        configuration_keys=("member_bytes",),
                    ),
                )
            hasher.update(chunk)
            output.write(chunk)
    return hasher.hexdigest(), size


def import_bundle(
    source: Path,
    *,
    catalog: Catalog,
    store: VerifiedResourceStore,
    lock: CatalogLock | None = None,
) -> BundleReport:
    """Import one verified bundle into a resource store without network access.

    The whole input is verified against the catalog records and, when
    given, the lock before any object is published. Members are streamed
    to staged files by content digest; archive-supplied paths are never
    extracted. Publication then reuses the verified store admission one
    object at a time, so a publication failure leaves already verified
    objects available and a retry is safe.

    :raises TypeError: An argument has an unsupported type.
    :raises BundleCodecUnavailable: The Zstandard codec is not installed.
    :raises BundleError: The source is not a regular bounded file, the
        index or a member fails validation, the lock disagrees, or
        publication fails partway.
    """
    if type(store) is not VerifiedResourceStore:
        raise TypeError("store must be a VerifiedResourceStore")
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")
    if lock is not None and not isinstance(lock, CatalogLock):
        raise TypeError("lock must be a CatalogLock or None")
    path = _path_argument(source, "source")
    try:
        info = path.lstat()
    except OSError as exc:
        raise BundleError(f"bundle {path} cannot be read: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise BundleError(f"bundle {path} is not a regular file")
    if info.st_size > store.limits.source_bytes:
        raise BundleError(
            f"bundle {path} is {info.st_size} bytes, more than "
            f"ResourceLimits.source_bytes={store.limits.source_bytes}",
            remediation=Remediation(
                "The bundle exceeds the source byte budget.",
                configuration_keys=("source_bytes",),
            ),
        )
    _load_codec()
    limits = store.limits

    with TemporaryDirectory(prefix="pyxsd-bundle-import-") as stage_dir:
        stage = Path(stage_dir)
        staged: dict[str, Path] = {}
        digests: dict[str, str] = {}
        sizes: dict[str, int] = {}
        seen: list[str] = []
        seen_set: set[str] = set()
        expected: list[str] = []
        expected_set: set[str] = set()
        records_by_id: dict[str, ResourceRecord] = {}
        index: BundleIndex | None = None
        index_raw = b""
        member_count = 0
        try:
            with path.open("rb") as raw:
                reader = _decompress_reader(raw, max_expanded=limits.total_bytes)
                try:
                    with tarfile.open(fileobj=reader, mode="r|") as tar:
                        for member in tar:
                            member_count += 1
                            if member_count > limits.max_entries:
                                raise BundleError(
                                    f"bundle has more than {limits.max_entries} members "
                                    "(ResourceLimits.max_entries)"
                                )
                            name = member.name
                            if name in seen_set:
                                raise BundleError(f"bundle repeats member {name!r}")
                            if not member.isfile():
                                raise BundleError(f"bundle member {name!r} is not a regular file")
                            if index is None:
                                if name != "bundle.json":
                                    raise BundleError(
                                        f"first bundle member must be bundle.json, got {name!r}"
                                    )
                                index_raw = _read_member_bytes(
                                    cast(IO[bytes], tar.extractfile(member)),
                                    limits.member_bytes,
                                    name,
                                )
                                index, records_by_id, expected = _parse_index(index_raw, catalog)
                                _check_lock(index, lock)
                                expected_set = set(expected)
                            else:
                                if name not in expected_set:
                                    raise BundleError(
                                        f"bundle member {name!r} is not declared by bundle.json"
                                    )
                                destination = stage / f"stage-{len(seen)}"
                                digest, size = _stage_member(
                                    tar, member, destination, limits.member_bytes
                                )
                                staged[name] = destination
                                digests[name] = digest
                                sizes[name] = size
                            seen.append(name)
                            seen_set.add(name)
                finally:
                    reader.close()
        except BundleError:
            raise
        except Exception as exc:
            raise BundleError(f"could not read bundle {path}: {exc}") from exc

        if index is None:
            raise BundleError("bundle is empty; first member must be bundle.json")
        if seen != expected:
            raise BundleError(f"bundle members {seen} do not match the declared order {expected}")
        for item in index.resources:
            if digests[item.member] != item.digest or sizes[item.member] != item.size:
                raise BundleError(
                    f"bundle object {item.member} for resource {item.resource_id} "
                    "does not match its index digest and size"
                )
        try:
            notice = staged["NOTICE"].read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BundleError("bundle NOTICE is not valid UTF-8") from exc
        expected_notice = _notice_text(
            formula=index.formula,
            namespace=index.namespace,
            manifest_revision=index.manifest_revision,
            release=index.release,
            records=index.records,
            resources=index.resources,
        )
        if notice != expected_notice:
            raise BundleError("bundle NOTICE does not match the bundle index")

        imported: list[str] = []
        existing: list[str] = []
        for item in index.resources:
            record = records_by_id[item.resource_id]
            already = store.contains(record)
            try:
                if record.url is None:
                    # Package-backed content is verified against the pinned
                    # record but never published: it already ships with the
                    # catalog package the import runs against.
                    store.read_local(
                        record,
                        provenance=record.provenance,
                        content=staged[item.member].read_bytes(),
                    )
                else:
                    store.put(
                        record,
                        ResourceData(record.url, staged[item.member].read_bytes()),
                        provenance=record.provenance,
                    )
            except Exception as exc:
                done = len(imported) + len(existing)
                raise BundleError(
                    f"import of {path} published {done} resource(s) before failing on "
                    f"{item.resource_id}: {exc}; already published objects remain "
                    "and retry is safe"
                ) from exc
            (existing if already or record.url is None else imported).append(item.resource_id)
        return BundleReport(
            formula=index.formula,
            records=index.records,
            resources=tuple(item.resource_id for item in index.resources),
            imported=tuple(imported),
            existing=tuple(existing),
            index_digest=sha256(index_raw).hexdigest(),
            notice=notice,
        )


# ---------------------------------------------------------------------------
# installing a release bundle


def _origin_key(url: str) -> tuple[str, str, int] | None:
    """Return the scheme, host, and effective port of one URL, if it has them."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.hostname is None:
        return None
    scheme = parts.scheme.lower()
    effective = port
    if effective is None:
        if scheme == "https":
            effective = 443
        elif scheme == "http":
            effective = 80
        else:
            return None
    return (scheme, parts.hostname.lower(), effective)


def install_bundle(
    formula: ResolvedFormula,
    *,
    catalog: Catalog,
    store: VerifiedResourceStore,
    policy: CatalogResourcePolicy,
) -> BundleReport:
    """Download one formula's exact release asset and import it as a bundle.

    The asset is selected by the installed catalog's release index: one
    exact tag and one pinned asset per formula, never a floating ``latest``
    reference. The download goes through *policy*, which must permit
    network access; the returned bytes are accepted only when their size
    and SHA-256 match the pinned asset and their final URL stays on the
    release origin. Verified bytes are then staged and imported through
    :func:`import_bundle`, the only cache-writing step. No installer,
    provider, converter, or shell command is ever invoked.

    :raises TypeError: An argument has an unsupported type.
    :raises BundleError: The formula has no release index or asset, the
        policy does not permit network access, the download redirects
        cross-origin, or the asset size or digest mismatches.
    """
    from pyxsd.catalog.release import load_release_index, release_url

    if not isinstance(formula, ResolvedFormula):
        raise TypeError("formula must be a ResolvedFormula")
    if type(store) is not VerifiedResourceStore:
        raise TypeError("store must be a VerifiedResourceStore")
    if not isinstance(catalog, Catalog):
        raise TypeError("catalog must be a Catalog")
    if not isinstance(policy, CatalogResourcePolicy):
        raise TypeError("policy must be a CatalogResourcePolicy")
    formula_id = str(formula.formula.id)
    index = load_release_index(formula.formula)
    if index is None:
        raise BundleError(
            f"formula {formula_id} has no release index to install from; "
            "install its content with: pyxsd catalog import <bundle.tar.zst>"
            " or pyxsd catalog fetch <resource-id>"
        )
    asset = index.assets.get(formula_id)
    if asset is None:
        raise BundleError(f"release {index.tag!r} has no asset for formula {formula_id}")
    url = release_url(index, formula.formula.id)
    if policy.fetch_mode is not FetchMode.ON_DEMAND:
        raise BundleError("catalog install requires --allow-network to download a release bundle")
    try:
        data = policy.read(url, base=None, purpose="collection")
    except ResourceUnavailable as exc:
        raise BundleError(
            "catalog install requires --allow-network to download a release bundle"
        ) from exc
    origin_key = _origin_key(index.origin)
    if _origin_key(data.source_id) != origin_key:
        raise BundleError(
            f"release download for {formula_id} redirected cross-origin from"
            f" {index.origin!r} to {data.source_id!r}; refusing its bytes"
        )
    if len(data.content) != asset.size:
        raise BundleError(
            f"release asset {asset.name} for {formula_id} is {len(data.content)} bytes,"
            f" expected {asset.size} from the release index"
        )
    digest = sha256(data.content).hexdigest()
    if digest != asset.sha256:
        raise BundleError(
            f"release asset {asset.name} for {formula_id} has SHA-256 {digest},"
            f" expected {asset.sha256} from the release index"
        )
    with TemporaryDirectory(prefix="pyxsd-bundle-install-") as stage_dir:
        staged = Path(stage_dir) / asset.name
        staged.write_bytes(data.content)
        return import_bundle(staged, catalog=catalog, store=store)
