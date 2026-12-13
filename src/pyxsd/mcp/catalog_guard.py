"""Confinement check for catalogs built from workspace manifests.

Workspace manifests are untrusted captured content. D3 permits an absolute
``ResourceRecord.path`` and resolves it in place, which would let a manifest
name a host file outside the operation capture. Workspace catalogs must
stay relocatable instead: every local resource path has to be relative to
its manifest. Relative paths keep D3's existing manifest-base containment;
absolute record URLs are already HTTPS-only by D3 construction, so no URL
branch belongs here.
"""

from pathlib import Path
from typing import TYPE_CHECKING

from .errors import ToolError

if TYPE_CHECKING:
    from pyxsd.catalog.registry import Catalog

__all__ = ["check_workspace_catalog"]


def check_workspace_catalog(catalog: "Catalog") -> None:
    """Reject absolute local resource paths in a workspace-built catalog.

    :raises ToolError: ``invalid_argument`` naming the first record (in
        catalog order) whose local path is absolute, before any resource
        policy, store, or fetch read can use it.
    """
    from pyxsd.catalog.records import ResourceRecord

    for record in catalog.records.values():
        if (
            isinstance(record, ResourceRecord)
            and record.path is not None
            and Path(record.path).is_absolute()
        ):
            raise ToolError(
                "invalid_argument",
                "workspace catalog resource paths must be relative to the manifest",
                details={"code": "catalog-path-absolute", "record": str(record.id)},
            )
