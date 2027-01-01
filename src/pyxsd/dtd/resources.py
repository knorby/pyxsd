"""Resolve DTD identifiers separately from resource read authority."""

from __future__ import annotations

import os
from hashlib import sha256
from pathlib import Path
from typing import IO, Literal, Protocol

from ..locations import IssueLocation
from ..resource_policy import (
    MEMORY_SOURCE,
    ResourceData,
    ResourcePolicy,
    ResourcePurpose,
    read_resource,
)
from ..resource_refs import classify_resource, require_local_reference, resolve_reference
from .errors import DTDIncompleteError
from .limits import _Budget
from .model import DTDDependency, DTDReference

DTDInput = str | os.PathLike[str] | IO[str] | IO[bytes]


class DTDResolver(Protocol):
    """A system/public identifier mapping, such as an OASIS XML Catalog."""

    def resolve_system(self, system: str, *, public_id: str | None = None) -> str | None: ...

    def resolve_public(self, public_id: str) -> str | None: ...


def canonical_uri(source_id: str) -> str:
    """Return a resource identity without opening the resource."""
    if classify_resource(source_id).kind == "local":
        return Path(os.path.abspath(source_id)).as_uri()
    return source_id


class _DTDResources:
    def __init__(
        self, policy: ResourcePolicy | None, resolver: DTDResolver | None, budget: _Budget
    ) -> None:
        self.policy = policy
        self.resolver = resolver
        self.budget = budget
        self.dependencies: list[DTDDependency] = []

    def mapping(self, public_id: str | None, system_id: str | None, base: str) -> str | None:
        if self.resolver is None:
            return None
        if system_id is not None:
            absolute = resolve_reference(system_id, base=base, resolve_symlinks=False)
            return self.resolver.resolve_system(canonical_uri(absolute), public_id=public_id)
        if public_id is not None:
            return self.resolver.resolve_public(public_id)
        return None

    def read(self, source: DTDInput, reference: DTDReference) -> ResourceData:
        purpose: Literal["instance", "schema"] = (
            "instance" if reference.role == "general" else "schema"
        )
        base = reference.base_uri
        try:
            if self.policy is not None and isinstance(source, (str, os.PathLike)):
                data = read_resource(source, self.policy, purpose=purpose, base=base)
                self.budget.consume("max_expanded_bytes", len(data.content))
            else:
                data = self._read_local(source, base, purpose)
        except OSError as exc:
            raise DTDIncompleteError(
                f"Could not read DTD resource {reference.system_id or source!s}: {exc}",
                code="dtd-resource-unavailable",
                location=reference.location,
            ) from exc
        self.dependencies.append(
            DTDDependency(
                reference,
                canonical_uri(data.source_id),
                data.source_id,
                purpose,
                sha256(data.content).hexdigest(),
            )
        )
        return data

    def read_general(
        self, system_id: str, public_id: str | None, base: str, location: IssueLocation
    ) -> ResourceData:
        """Read a parsed general entity only under explicit instance authority."""
        if self.policy is None:
            raise DTDIncompleteError(
                "External parsed general entities require an explicit resource policy",
                code="dtd-general-entity-policy-required",
                location=location,
            )
        reference = DTDReference("general", system_id, public_id, base, location)
        target = self.mapping(public_id, system_id, base) or system_id
        return self.read(target, reference)

    def _read_local(
        self, source: DTDInput, base: str | None, purpose: ResourcePurpose
    ) -> ResourceData:
        if isinstance(source, (str, os.PathLike)):
            target = require_local_reference(
                resolve_reference(source, base=base),
                purpose=purpose,
            )
            with Path(target).open("rb") as stream:
                return ResourceData(target, self._read_stream(stream))
        name = getattr(source, "name", None)
        identity = (
            resolve_reference(name, base=base)
            if isinstance(name, str) and name != MEMORY_SOURCE
            else (base or MEMORY_SOURCE)
        )
        return ResourceData(identity, self._read_stream(source))

    def _read_stream(self, stream: IO[str] | IO[bytes]) -> bytes:
        chunks: list[bytes] = []
        while chunk := stream.read(64 * 1024):
            content = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
            self.budget.consume("max_expanded_bytes", len(content))
            chunks.append(content)
        return b"".join(chunks)
