"""Filesystem storage for verified catalog resource bytes and origin evidence."""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, fields
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir
from time import monotonic as _monotonic

from pyxsd.catalog.errors import CatalogDefinitionError, ResourceVerificationError
from pyxsd.catalog.records import _ArgumentTypes, _resource_url, _sha256
from pyxsd.catalog.settings import CatalogSettings

__all__ = ["ResourceCache", "ResourceLimits", "resolve_cache_root"]


def resolve_cache_root(
    settings: CatalogSettings | None = None, override: str | None = None
) -> Path:
    """Return the cache root used for verified catalog resources.

    An explicit *override* takes precedence over ``settings.cache_root``; when
    both are unset, the system temporary directory's ``pyxsd-pipeline-cache``
    directory is used. The returned path is absolute and is not created.
    """
    if override:
        root = Path(override)
    elif settings is not None and settings.cache_root is not None:
        root = Path(settings.cache_root)
    else:
        root = Path(gettempdir()) / "pyxsd-pipeline-cache"
    return root.absolute()


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """Bound source and ZIP reads, expansion, materialization, and fetch time.

    Byte and count limits are positive integers. ``expansion_ratio`` is a
    finite number at least one; ``fetch_timeout`` is a positive finite number
    of seconds for retrieval. Both are stored as floats.

    :raises TypeError: A value cannot be represented in native TOML.
    :raises CatalogDefinitionError: A native value violates a limit rule.
    """

    source_bytes: int = 67_108_864
    member_bytes: int = 67_108_864
    max_entries: int = 20_000
    total_bytes: int = 536_870_912
    expansion_ratio: float = 100.0
    max_materialized_files: int = 20_000
    fetch_timeout: float = 60.0

    def __post_init__(self) -> None:
        arguments = [(field.name, getattr(self, field.name)) for field in fields(self)]
        types = _ArgumentTypes()
        for name, value in arguments:
            types.check(name, value, None, (name,))
        for name, value in arguments:
            if name in ("expansion_ratio", "fetch_timeout"):
                object.__setattr__(self, name, _numeric_limit(name, value))
            elif type(value) is not int or value < 1:
                raise CatalogDefinitionError(f"{name} must be a positive integer", path=(name,))


def _numeric_limit(name: str, value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise CatalogDefinitionError(f"{name} must be a number", path=(name,))
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if name == "expansion_ratio":
        valid = number >= 1
        message = "expansion_ratio must be a finite number of at least 1"
    else:
        valid = number > 0
        message = "fetch_timeout must be a positive finite number"
    if not valid or not math.isfinite(number):
        raise CatalogDefinitionError(message, path=(name,))
    return number


_Origin = tuple[tuple[str, ...], str | None]


@dataclass(slots=True)
class _Metadata:
    origins: set[_Origin]
    entries: dict[str, str]

    def _sorted_origins(self) -> list[_Origin]:
        return sorted(self.origins, key=lambda origin: (origin[1] or "", origin[0]))


@dataclass(frozen=True, slots=True, init=False)
class ResourceCache:
    """Create or open a content-addressed cache at the absolute path ``root``.

    A cache can be shared by threads and processes. Use a
    :class:`VerifiedResourceStore` to work with its contents.

    :raises TypeError: ``root`` is not text or a path returning text.
    :raises CatalogDefinitionError: ``root`` is blank.
    :raises OSError: A cache directory could not be created.
    """

    root: Path

    def __init__(self, root: str | os.PathLike[str]) -> None:
        path = os.fspath(root)
        if not isinstance(path, str):
            raise TypeError("cache root must be text or a text path")
        if not path.strip():
            raise CatalogDefinitionError("cache root must be nonblank text", path=("root",))
        absolute = Path(path).absolute()
        for directory in ("objects/sha256", "members", "metadata", "locks"):
            (absolute / directory).mkdir(parents=True, exist_ok=True)
        object.__setattr__(self, "root", absolute)

    def contains(self, digest: str) -> bool:
        """Return whether an object file for ``digest`` is present in the cache.

        Presence alone does not prove the bytes verify or carry usable
        origin evidence; use :class:`VerifiedResourceStore` reads for that.

        :raises CatalogDefinitionError: ``digest`` is not 64 lowercase hex digits.
        """
        _sha256(digest, "digest")
        return self._object_path(digest).is_file()

    def _object_path(self, digest: str) -> Path:
        return self.root / "objects" / "sha256" / digest

    def _member_directory(self, archive_digest: str) -> Path:
        return self.root / "members" / archive_digest

    def _member_path(self, archive_digest: str, member_digest: str) -> Path:
        return self._member_directory(archive_digest) / member_digest

    def _metadata_path(self, digest: str) -> Path:
        return self.root / "metadata" / f"{digest}.json"

    def _read_metadata(self, digest: str) -> _Metadata:
        try:
            raw = json.loads(self._metadata_path(digest).read_text(encoding="utf-8"))
            return _decode_metadata(raw)
        except (OSError, ValueError, RecursionError, CatalogDefinitionError):
            return _Metadata(set(), {})

    @contextmanager
    def _edit_metadata(self, digest: str) -> Iterator[_Metadata]:
        with _metadata_lock(self.root / "locks" / f"{digest}.lock"):
            metadata = self._read_metadata(digest)
            yield metadata
            encoded = {
                "format": 1,
                "origins": [
                    {"chain": chain, "source_id": source_id}
                    for chain, source_id in metadata._sorted_origins()
                ],
                "entries": metadata.entries,
            }
            _publish(
                self._metadata_path(digest), json.dumps(encoded, sort_keys=True).encode("utf-8")
            )


def _decode_metadata(raw: object) -> _Metadata:
    if not isinstance(raw, dict) or type(raw.get("format")) is not int or raw["format"] != 1:
        raise ValueError("invalid cache metadata format")
    origins = raw.get("origins")
    entries = raw.get("entries")
    if not isinstance(origins, list) or not isinstance(entries, dict):
        raise ValueError("invalid cache metadata fields")
    decoded: set[_Origin] = set()
    for origin in origins:
        if not isinstance(origin, dict):
            raise ValueError("invalid cache origin")
        chain = origin.get("chain")
        if (
            not isinstance(chain, list)
            or not chain
            or not all(isinstance(url, str) for url in chain)
        ):
            raise ValueError("invalid cache origin chain")
        source_id = origin.get("source_id", "")
        if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
            raise ValueError("invalid cache origin source_id")
        decoded.add((tuple(_resource_url(url) for url in chain), source_id))
    for digest in entries.values():
        if not isinstance(digest, str):
            raise ValueError("invalid cached member digest")
        _sha256(digest, "cached member digest")
    return _Metadata(decoded, entries)


@contextmanager
def _metadata_lock(path: Path) -> Iterator[None]:
    wait = 5.0
    deadline = _monotonic() + wait
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            with suppress(FileNotFoundError):
                if time.time() - path.stat().st_mtime > 60.0:
                    path.unlink()
                    continue
            remaining = deadline - _monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"could not acquire cache lock {path} within {wait} seconds"
                ) from None
            time.sleep(min(0.01, remaining))
        else:
            break
    try:
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _publish(destination: Path, content: bytes, expected: str | None = None) -> None:
    """Publish complete bytes from a same-directory, independently verified file."""
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None:
            actual = _file_digest(temporary)
            if actual != expected:
                raise ResourceVerificationError(
                    f"staged cache file for {destination} has SHA-256 {actual}, expected {expected}"
                )
        os.replace(temporary, destination)
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise

    with suppress(OSError):
        fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
