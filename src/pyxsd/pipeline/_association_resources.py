"""Reauthorize resources against the evidence retained by D5."""

from __future__ import annotations

from contextlib import nullcontext
from hashlib import sha256
from typing import TYPE_CHECKING

from pyxsd.associations.errors import AssociationResolutionError
from pyxsd.associations.model import StylesheetCandidate, XsdAssociation
from pyxsd.associations.resolution import AssociationProvenance, ResolvedAssociations
from pyxsd.catalog.errors import CatalogError, ResourceVerificationError
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import ResourceRecord
from pyxsd.pipeline.errors import Remediation
from pyxsd.resource_policy import ResourcePolicyError, policy_compilation

if TYPE_CHECKING:
    from pyxsd.associations.model import (
        AssociationProgram,
        AssociationValidation,
        StylesheetAssociation,
        XmlModelAssociation,
    )
    from pyxsd.catalog.ids import CatalogId
    from pyxsd.resource_policy import ResourceData, ResourcePolicy


def _url_record(policy: CatalogResourcePolicy, uri: str) -> ResourceRecord | None:
    return min(
        (
            record
            for record in policy.catalog.records.values()
            if isinstance(record, ResourceRecord) and record.url == uri
        ),
        key=lambda record: str(record.id),
        default=None,
    )


def _read_association_resource(
    item: AssociationValidation | StylesheetCandidate,
    policy: ResourcePolicy,
    *,
    base: str | None,
    program: AssociationProgram | None = None,
) -> tuple[ResourceData, CatalogId | None]:
    """Re-read canonical bytes and reject changes to the resolved identity."""
    uri = item.resolved_uri.partition("#")[0]
    evidence = item.provenance
    occurrence: StylesheetAssociation | XmlModelAssociation | XsdAssociation | None = (
        item.association if isinstance(item, StylesheetCandidate) else None
    )

    def error(code: str, detail: str) -> AssociationResolutionError:
        partial = (
            ResolvedAssociations(
                program.report, catalogs=program.catalogs, provenance=program.provenance
            )
            if program is not None
            else None
        )
        return AssociationResolutionError(
            code,
            f"{item.id}: {uri!r} {detail}",
            report=None if partial is None else partial.report,
            partial=partial,
            association=occurrence,
            remediation=Remediation(
                "Restore authorized access to the original resource or compile a new association program.",
            ),
        )

    if evidence is None:
        raise error("resource-changed", "is missing resolution evidence")
    if isinstance(evidence, AssociationProvenance):
        occurrence = next(iter(evidence.occurrences), None)
    expected_record = evidence.record_id
    expected_digest = evidence.content_sha256
    if evidence.final_uri != uri or expected_digest is None:
        raise error("resource-changed", "has inconsistent resolution evidence")
    if isinstance(item, StylesheetCandidate) and item.content_sha256 != expected_digest:
        raise error("resource-changed", "has inconsistent stylesheet digest evidence")

    record = None
    if isinstance(policy, CatalogResourcePolicy):
        if expected_record is not None:
            try:
                candidate = policy.catalog.get(expected_record)
            except (CatalogError, KeyError) as exc:
                raise error(
                    "resource-changed", "no longer identifies the recorded resource"
                ) from exc
            if isinstance(candidate, ResourceRecord):
                record = candidate
        else:
            record = _url_record(policy, uri)
    record_id = None if record is None else record.id
    if (None if record_id is None else str(record_id)) != expected_record:
        raise error("resource-changed", "has a different catalog record")

    if isinstance(occurrence, XsdAssociation) and occurrence.base_uri is not None:
        base = occurrence.base_uri
    # The provider already has a scope covering the principal and its dependencies.
    scope = policy_compilation(policy, root_read=False) if program is not None else nullcontext()
    try:
        with scope:
            # A pin may name the original locator of a redirected resource.
            data = policy.read(
                uri if record_id is None else str(record_id), base=base, purpose="schema-hint"
            )
    except ResourceVerificationError as exc:
        raise error("resource-changed", "failed resource verification") from exc
    except CatalogError as exc:
        raise error("association-resource-unavailable", "could not be read") from exc
    except (ResourcePolicyError, OSError, KeyError, TypeError, ValueError) as exc:
        raise error("association-resource-denied", "could not be authorized or read") from exc
    if data.source_id != uri or sha256(data.content).hexdigest() != expected_digest:
        raise error("resource-changed", "does not match the compiled association")
    return data, record_id
