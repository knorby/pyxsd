"""Confinement check for catalogs built from workspace manifests.

Workspace manifests are untrusted captured content. D3 permits an absolute
``ResourceRecord.path`` and resolves it in place, which would let a manifest
name a host file outside the operation capture. Workspace catalogs must
stay relocatable instead: every local resource path has to be relative to
its manifest. Installed catalog packages are operator-supplied sources, not
workspace files, so their records are exempt from this restriction; their
package-backed manifests already reject absolute resource paths when they are
read. Relative paths keep D3's existing manifest-base containment; absolute
record URLs are already HTTPS-only by D3 construction, so no URL branch
belongs here.
"""

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from .errors import ToolError

if TYPE_CHECKING:
    from pyxsd.catalog.registry import Catalog

__all__ = ["check_workspace_catalog", "is_installed_provider_record"]


def is_installed_provider_record(record: object) -> bool:
    """Return whether *record* is a provider from a trusted installed catalog.

    Only package-backed installed catalog manifests establish the provenance
    identity ``installed:<distribution>:<entry_point>:<manifest_id>``.
    Workspace manifest records and records without that evidence are not
    trusted operator grants.
    """
    from pyxsd.catalog.records import ProviderRecord

    if not isinstance(record, ProviderRecord):
        return False
    provenance = record.provenance
    if (
        provenance is None
        or provenance.package is None
        or provenance.distribution is None
        or provenance.entry_point is None
        or provenance.manifest_path is None
    ):
        return False
    return provenance.source_id == (
        f"installed:{provenance.distribution}:{provenance.entry_point}:{provenance.manifest_id}"
    )


def check_workspace_catalog(catalog: "Catalog", workspace_sources: Iterable[str]) -> None:
    """Reject absolute local resource paths from workspace manifests.

    ``workspace_sources`` holds the manifest source IDs supplied by the
    operation capture. Records from installed catalog packages keep their
    package-backed paths and are not treated as workspace files.

    :raises ToolError: ``invalid_argument`` naming the first workspace record
        (in catalog order) whose local path is absolute, before any resource
        policy, store, or fetch read can use it.
    """
    from pyxsd.catalog.records import ResourceRecord

    workspace = frozenset(workspace_sources)
    for record in catalog.records.values():
        if (
            isinstance(record, ResourceRecord)
            and record.path is not None
            and Path(record.path).is_absolute()
            and getattr(record.provenance, "source_id", None) in workspace
        ):
            raise ToolError(
                "invalid_argument",
                "workspace catalog resource paths must be relative to the manifest",
                details={"code": "catalog-path-absolute", "record": str(record.id)},
            )
