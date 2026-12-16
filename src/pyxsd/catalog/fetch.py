"""Explicit and on-demand retrieval of verified catalog resources."""

from __future__ import annotations

import time
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass

from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    ResourceUnavailable,
    ResourceVerificationError,
)
from pyxsd.catalog.ids import CatalogId, CatalogRef
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import ResourceRecord, _resource_url
from pyxsd.catalog.resources import ResolvedResource, ResourceOrigin, _package_path
from pyxsd.pipeline.errors import Remediation
from pyxsd.remote import RemoteResourcePolicy, _pivot_error, _SourceBudgetExceeded
from pyxsd.resource_policy import ResourceData, ResourcePolicy, ResourcePolicyError, ResourcePurpose
from pyxsd.resource_refs import classify_resource, resolve_reference

__all__ = ["ResourceFetcher"]

_TIMEOUT = (
    "the retrieval exceeded ResourceLimits.fetch_timeout; raise the limit or check the connection"
)
_SOURCE_BYTES = "the resource exceeds ResourceLimits.source_bytes"


def _remote_policy(policy: ResourcePolicy) -> RemoteResourcePolicy | None:
    if not isinstance(policy, RemoteResourcePolicy):
        return None
    cls = type(policy)
    if (cls.read is RemoteResourcePolicy.read) != (cls.authorize is RemoteResourcePolicy.authorize):
        return None
    return policy


def _resolve_record(
    policy: CatalogResourcePolicy,
    record: ResourceRecord,
    *,
    base: str | None,
    purpose: ResourcePurpose,
    refresh: bool,
    allow_network: bool,
) -> ResolvedResource:
    store = policy.store
    provenance = record.provenance
    remote = _remote_policy(policy.policy)
    url = record.url
    if url is None:
        assert record.path is not None
        if _package_path(record.path, provenance) is not None:
            return store.read_local(record, provenance=provenance)
        if remote is not None and base is not None and classify_resource(base).kind == "remote":
            classified = classify_resource(
                resolve_reference(record.path, base=base, resolve_symlinks=False)
            )
            raise _pivot_error(base, classified.value)
        path = store.local_path(record, provenance=provenance)
        if remote is not None:
            remote.authorize(path, base=base, purpose=purpose)
            return store._file_view(record, path, provenance)
        data = policy.policy.read(path, base=base, purpose=purpose)
        if data.content is None:
            raise TypeError("content must be bytes")
        return store._file_view(record, path, provenance, content=data.content)

    if remote is None:
        raise TypeError(
            "cached remote resources need a policy with authorize(); "
            f"{type(policy.policy).__name__} is not compatible"
        )
    candidate = policy._candidate(url)
    authorizer = remote._chain_authorizer(url, base=base, purpose=purpose)

    def authorize(_record: ResourceRecord, origins: tuple[ResourceOrigin, ...]) -> None:
        authorizer(tuple(origin.chain for origin in origins))

    if not refresh:
        view = store.cached(record, provenance=provenance, authorize=authorize)
        if view is not None:
            return view
    if not allow_network:
        summary = (
            f"the catalog resource {url} is not in the verified cache; "
            "run Catalog.fetch to retrieve it deliberately"
        )
        raise ResourceUnavailable(summary, remediation=Remediation(summary))

    limits = store.limits
    deadline = time.monotonic() + limits.fetch_timeout
    try:
        with remote._retrieval_budget(deadline=deadline, source_bytes=limits.source_bytes):
            final, content, chain = remote._fetch_authorized(
                url,
                base=base,
                purpose=purpose,
                chain=() if candidate is None else (url, candidate),
                authorizer=authorizer,
            )
    except _SourceBudgetExceeded as exc:
        raise ResourceVerificationError(
            _SOURCE_BYTES,
            remediation=Remediation(_SOURCE_BYTES, configuration_keys=("source_bytes",)),
        ) from exc
    except ResourcePolicyError:
        raise
    except Exception as exc:
        if time.monotonic() >= deadline:
            raise ResourceVerificationError(_TIMEOUT, remediation=Remediation(_TIMEOUT)) from exc
        raise
    if time.monotonic() >= deadline:
        raise ResourceVerificationError(_TIMEOUT, remediation=Remediation(_TIMEOUT))
    try:
        _resource_url(final)
    except CatalogDefinitionError as exc:
        raise ResourceVerificationError(f"resource {record.id}: {exc.message}") from exc
    return store.put(
        record,
        ResourceData(final, content),
        provenance=provenance,
        redirect_chain=chain[1:-1],
        refresh=refresh,
        authorize=authorize,
    )


@dataclass(frozen=True, slots=True)
class ResourceFetcher:
    """Explicitly retrieve and verify catalog resources through a resource policy.

    :raises TypeError: The policy is not a :class:`CatalogResourcePolicy`.
    """

    policy: CatalogResourcePolicy

    def __post_init__(self) -> None:
        if not isinstance(self.policy, CatalogResourcePolicy):
            raise TypeError("policy must be a CatalogResourcePolicy")

    def fetch(
        self, refs: Iterable[str | CatalogRef | CatalogId], *, refresh: bool = False
    ) -> tuple[ResolvedResource, ...]:
        """Resolve resources in input order, using the network for misses.

        Set *refresh* to re-fetch previously verified remote resources.
        This operation stops at the first failure and retains earlier writes.

        :raises TypeError: *refs* is not an iterable of references, *refresh*
            is not a bool, or a remote record lacks a compatible policy.
        :raises KeyError: A reference does not exist.
        :raises CatalogIdentityError: A reference is malformed.
        :raises CatalogDefinitionError: A reference is not a resource.
        :raises ResourceVerificationError: Retrieval violates a pin or resource limit.
        """
        if isinstance(refs, (str, bytes)):
            raise TypeError("refs must be an iterable of catalog references")
        if type(refresh) is not bool:
            raise TypeError("refresh must be a bool")
        try:
            iterator = iter(refs)
        except TypeError as exc:
            raise TypeError("refs must be an iterable of catalog references") from exc

        resources = []
        underlying = self.policy.policy
        scope = (
            underlying._standalone_reads()
            if isinstance(underlying, RemoteResourcePolicy)
            else nullcontext()
        )
        with scope:
            for ref in iterator:
                record = self.policy.catalog.resolve(ref)
                if not isinstance(record, ResourceRecord):
                    raise CatalogDefinitionError(
                        f"Catalog.fetch requires a resource record; {record.id} is a {record.id.kind.value}"
                    )
                resources.append(
                    _resolve_record(
                        self.policy,
                        record,
                        base=None,
                        purpose="schema",
                        refresh=refresh,
                        allow_network=True,
                    )
                )
        return tuple(resources)
