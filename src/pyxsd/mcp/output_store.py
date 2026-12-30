"""Immutable local outputs indexed by a small SQLite metadata table."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import time
from builtins import list as list_type
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar, cast

import anyio

from pydantic import JsonValue

from .config import Limits
from .contracts import ArtifactRef
from .errors import ToolError
from .storage import Storage

T = TypeVar("T")

_SCHEMA = """
CREATE TABLE artifacts (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    digest TEXT NOT NULL,
    created REAL NOT NULL,
    kind TEXT NOT NULL,
    metadata TEXT NOT NULL
);
"""

_COLUMNS = ("id", "path", "media_type", "size", "digest", "created", "kind", "metadata")
_ID = re.compile(r"^[0-9a-f]{32}$")
_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_MEDIA = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")
_KIND = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_ATTEMPTS = 4


@dataclass(frozen=True)
class OutputRef:
    id: str
    path: Path
    media_type: str
    size: int
    digest: str
    created_at: float
    kind: str


class OutputStore:
    """Own output files and their restart-readable metadata; never input history."""

    def __init__(self, storage: Storage, limits: Limits) -> None:
        self.storage, self.limits = storage, limits
        self._lock = anyio.Lock()
        self._closed = False

    def _initialize(self, connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            connection.execute(_SCHEMA)
            connection.execute("PRAGMA user_version = 1")
        rows = connection.execute("PRAGMA table_info(artifacts)").fetchall()
        if tuple(row["name"] for row in rows) != _COLUMNS:
            raise ToolError("state_version", "Output index schema is unavailable")

    def _run(
        self, operation: Callable[[sqlite3.Connection], T], *, create: bool = False
    ) -> T | None:
        def initialized(connection: sqlite3.Connection) -> T:
            self._initialize(connection)
            return operation(connection)

        return self.storage._run(initialized, create=create)

    def _ensure_open(self) -> None:
        if self._closed:
            raise ToolError("state_closed", "Output store is closed")

    @staticmethod
    def _arguments(
        name: str,
        media_type: str,
        kind: str,
        metadata: dict[str, JsonValue] | None,
        limit: int | None,
    ) -> bytes:
        if (
            _NAME.fullmatch(name) is None
            or _MEDIA.fullmatch(media_type) is None
            or _KIND.fullmatch(kind) is None
            or (metadata is not None and not isinstance(metadata, dict))
        ):
            raise ToolError("invalid_argument", "Invalid output metadata")
        try:
            encoded = json.dumps(
                {} if metadata is None else metadata,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ToolError("invalid_argument", "Output metadata is not JSON") from exc
        if limit is not None and len(encoded) > limit:
            raise ToolError("metadata_limit", "Output metadata exceeds its byte limit")
        return encoded

    def _allocate(self) -> tuple[str, Path]:
        for _ in range(_ATTEMPTS):
            identifier = secrets.token_hex(16)
            path = self.storage.artifacts / identifier
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                continue
            return identifier, path
        raise ToolError("allocation_conflict", "Output identifier is unavailable", retryable=True)

    async def put_bytes(
        self,
        content: bytes,
        *,
        name: str,
        media_type: str,
        kind: str,
        metadata: dict[str, JsonValue] | None = None,
        limit: int | None = None,
    ) -> OutputRef:
        encoded = self._arguments(name, media_type, kind, metadata, self.limits.result_bytes)
        if not isinstance(content, bytes):
            raise ToolError("invalid_argument", "Output content must be bytes")
        maximum = self.limits.output_bytes if limit is None else limit
        # Native result bytes use output_bytes; derived sidecars can pass a
        # separate response-sized bound without weakening that native cap.
        if maximum is not None and len(content) > maximum:
            raise ToolError("quota_exceeded", "Output byte limit exceeded")
        async with self._lock:
            self._ensure_open()
            return await anyio.to_thread.run_sync(
                self._put_sync, content, name, media_type, kind, encoded.decode("ascii")
            )

    def _put_sync(
        self,
        content: bytes,
        name: str,
        media_type: str,
        kind: str,
        metadata: str,
    ) -> OutputRef:
        self._run(lambda db: True, create=True)
        try:
            identifier, directory = self._allocate()
        except OSError as exc:
            raise ToolError("state_io", "Unable to allocate local output") from exc
        final = directory / name
        stage = directory / (name + ".tmp")
        try:
            with stage.open("xb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            stage.rename(final)
            created = time.time()
            digest = hashlib.sha256(content).hexdigest()
            relative = str(final.relative_to(self.storage.format_root))
            self._run(
                lambda connection: connection.execute(
                    "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?)",
                    (
                        identifier,
                        relative,
                        media_type,
                        len(content),
                        digest,
                        created,
                        kind,
                        metadata,
                    ),
                ).close()
            )
        except BaseException as exc:
            shutil.rmtree(directory, ignore_errors=True)
            if isinstance(exc, OSError):
                raise ToolError("state_io", "Unable to retain local output") from exc
            raise
        return OutputRef(
            id=identifier,
            path=final,
            media_type=media_type,
            size=len(content),
            digest=digest,
            created_at=created,
            kind=kind,
        )

    def _row(self, connection: sqlite3.Connection, artifact_id: str) -> sqlite3.Row:
        row = None
        if _ID.fullmatch(artifact_id) is not None:
            row = connection.execute(
                "SELECT * FROM artifacts WHERE id=?", (artifact_id,)
            ).fetchone()
        if row is None:
            raise ToolError("not_found", "Artifact not found")
        return cast(sqlite3.Row, row)

    def _path(self, row: sqlite3.Row) -> Path:
        path = self.storage.format_root / row["path"]
        try:
            path.relative_to(self.storage.artifacts)
        except ValueError as exc:
            raise ToolError("artifact_changed", "Artifact path is outside the store") from exc
        return path

    def _ref(self, row: sqlite3.Row) -> OutputRef:
        return OutputRef(
            id=row["id"],
            path=self._path(row),
            media_type=row["media_type"],
            size=row["size"],
            digest=row["digest"],
            created_at=row["created"],
            kind=row["kind"],
        )

    def _open_verified_source(
        self, connection: sqlite3.Connection, artifact_id: str
    ) -> tuple[sqlite3.Row, int]:
        row = self._row(connection, artifact_id)
        path = self._path(row)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError as exc:
            raise ToolError("artifact_missing", "Artifact file is missing") from exc
        except OSError as exc:
            raise ToolError("artifact_changed", "Artifact cannot be read safely") from exc
        return row, descriptor

    def _verified(
        self, row: sqlite3.Row, descriptor: int, *, offset: int, length: int | None
    ) -> bytes:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ToolError("artifact_changed", "Artifact is not a regular file")
        end = None if length is None else offset + length
        digest, size = hashlib.sha256(), 0
        selected = bytearray()
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            while True:
                chunk = file.read(1 << 20)
                if not chunk:
                    break
                start = size
                size += len(chunk)
                digest.update(chunk)
                if size > offset and (end is None or start < end):
                    selected.extend(
                        chunk[max(0, offset - start) : None if end is None else end - start]
                    )
        if size != row["size"] or digest.hexdigest() != row["digest"]:
            raise ToolError("artifact_changed", "Artifact bytes no longer match the index")
        return bytes(selected)

    async def get(self, artifact_id: str) -> OutputRef:
        async with self._lock:
            self._ensure_open()
            return await anyio.to_thread.run_sync(self._get_sync, artifact_id)

    def _get_sync(self, artifact_id: str) -> OutputRef:
        ref, _ = self._read_with_ref_sync(artifact_id, 0, 0)
        return ref

    async def read_with_ref(
        self, artifact_id: str, *, offset: int, length: int | None
    ) -> tuple[OutputRef, bytes]:
        """Return metadata and a range after one integrity scan under one lock."""
        if length is None:
            length = self.limits.artifact_read_bytes
        if (
            type(offset) is not int
            or offset < 0
            or (length is not None and (type(length) is not int or length <= 0))
        ):
            raise ToolError("invalid_argument", "Invalid artifact range")
        async with self._lock:
            self._ensure_open()
            return await anyio.to_thread.run_sync(
                self._read_with_ref_sync, artifact_id, offset, length
            )

    def _read_with_ref_sync(
        self, artifact_id: str, offset: int, length: int | None
    ) -> tuple[OutputRef, bytes]:
        opened: list_type[tuple[sqlite3.Row, int]] = []

        def acquire(db: sqlite3.Connection) -> bool:
            opened.append(self._open_verified_source(db, artifact_id))
            return True

        try:
            if self._run(acquire) is None:
                raise ToolError("not_found", "Artifact not found")
            row, descriptor = opened[0]
            content = self._verified(row, descriptor, offset=offset, length=length)
            return self._ref(row), content
        finally:
            if opened:
                os.close(opened[0][1])

    async def put_json(
        self,
        value: object,
        *,
        name: str,
        kind: str,
        metadata: dict[str, JsonValue] | None = None,
    ) -> OutputRef:
        """Store one JSON-compatible value as a canonical ``application/json`` artifact.

        :raises ToolError: If *value* is not JSON encodable with finite numbers
            or fails the ordinary output name/kind/byte budgets.
        """
        try:
            content = json.dumps(
                value, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ToolError("invalid_argument", "Output value is not JSON") from exc
        return await self.put_bytes(
            content,
            name=name,
            media_type="application/json",
            kind=kind,
            metadata=metadata,
        )

    async def read_ref(self, ref: ArtifactRef, *, chunk_bytes: int | None = None) -> bytes:
        """Read a full referenced artifact and verify its declared size and digest.

        Reads in bounded ``result_bytes`` (or *chunk_bytes*) ranges so large
        retained reports never require a single oversized IPC read. Stored
        metadata (size and digest) is verified with ``get`` before any read —
        including zero-byte references — so forged or stale references raise
        ``not_found`` instead of returning unverified bytes.
        """
        if not isinstance(ref, ArtifactRef):
            raise ToolError("invalid_argument", "Invalid artifact reference")
        budget = self.limits.result_bytes if chunk_bytes is None else chunk_bytes
        if budget is not None and budget <= 0:
            raise ToolError("invalid_argument", "Artifact read chunk must be positive")
        stored = await self.get(ref.id)
        if stored.size != ref.size or stored.digest != ref.digest:
            raise ToolError("not_found", "Artifact reference does not match retained content")
        if ref.size == 0:
            return b""
        if budget is None:
            return await self.read(ref.id, offset=0, length=ref.size)
        chunks = [
            await self.read(ref.id, offset=offset, length=min(budget, ref.size - offset))
            for offset in range(0, ref.size, budget)
        ]
        return b"".join(chunks)

    async def read(self, artifact_id: str, *, offset: int, length: int | None) -> bytes:
        _, content = await self.read_with_ref(artifact_id, offset=offset, length=length)
        return content

    async def list(
        self, *, after: tuple[float, str] | None = None, limit: int | None = None
    ) -> tuple[list_type[OutputRef], tuple[float, str] | None]:
        if limit is None:
            limit = self.limits.page_items
        if limit is not None:
            maximum = self.limits.page_items
            if type(limit) is not int:
                raise ToolError("invalid_argument", "Invalid output page size")
            if limit < 1:
                raise ToolError(
                    "invalid_argument",
                    "Invalid output page size",
                    details={"limit": limit},
                )
            if maximum is not None and limit > maximum:
                raise ToolError(
                    "invalid_argument",
                    f"Invalid output page size; expected an integer from 1 to {maximum}",
                    details={"limit": limit, "maximum": maximum},
                )
        if after is not None and (
            not isinstance(after, tuple)
            or len(after) != 2
            or type(after[0]) not in (int, float)
            or not math.isfinite(after[0])
            or not isinstance(after[1], str)
            or _ID.fullmatch(after[1]) is None
        ):
            raise ToolError("invalid_argument", "Invalid output listing position")
        async with self._lock:
            self._ensure_open()
            return await anyio.to_thread.run_sync(self._list_sync, after, limit)

    def _list_sync(
        self, after: tuple[float, str] | None, limit: int | None
    ) -> tuple[list_type[OutputRef], tuple[float, str] | None]:
        return self._run(lambda db: self._list_rows(db, after, limit)) or ([], None)

    def _list_rows(
        self,
        connection: sqlite3.Connection,
        after: tuple[float, str] | None,
        limit: int | None,
    ) -> tuple[list_type[OutputRef], tuple[float, str] | None]:
        if after is None:
            query = "SELECT * FROM artifacts"
            parameters: tuple[object, ...] = ()
        else:
            query = "SELECT * FROM artifacts WHERE created>? OR (created=? AND id>?)"
            parameters = (after[0], after[0], after[1])
        query += " ORDER BY created,id"
        if limit is None:
            rows = connection.execute(query, parameters).fetchall()
            return [self._ref(row) for row in rows], None
        rows = connection.execute(f"{query} LIMIT ?", (*parameters, limit + 1)).fetchall()
        more = len(rows) > limit
        page = rows[:limit]
        refs = [self._ref(row) for row in page]
        next_after = None if not more else (page[-1]["created"], page[-1]["id"])
        return refs, next_after

    async def delete(self, artifact_id: str) -> None:
        async with self._lock:
            self._ensure_open()
            await anyio.to_thread.run_sync(self._delete_sync, artifact_id)

    def _delete_sync(self, artifact_id: str) -> None:
        if _ID.fullmatch(artifact_id) is None:
            return
        removed = self._run(
            lambda db: db.execute("DELETE FROM artifacts WHERE id=?", (artifact_id,)).rowcount
        )
        if removed:
            shutil.rmtree(self.storage.artifacts / artifact_id, ignore_errors=True)

    def close(self) -> None:
        self._closed = True
