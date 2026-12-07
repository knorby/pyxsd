"""XDM snapshots and provenance for document processing."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "DocumentProvenance",
    "FormatRef",
    "Occurrence",
    "OccurrenceSet",
    "PipelineDocument",
    "PipelineResource",
    "ResourceBag",
    "ResourceBagLimits",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "SectionProvenance",
    "SourceRef",
    "ValidatedXdmView",
    "Validity",
]

if TYPE_CHECKING:
    from pyxsd.pipeline.documents import (
        Occurrence,
        OccurrenceSet,
        PipelineDocument,
        ValidatedXdmView,
    )
    from pyxsd.pipeline.errors import ResourceFormatError, ResourceLimitError, ResourceUriError
    from pyxsd.pipeline.resources import PipelineResource, ResourceBag, ResourceBagLimits
    from pyxsd.pipeline.values import (
        DocumentProvenance,
        FormatRef,
        SectionProvenance,
        SourceRef,
        Validity,
    )


def __getattr__(name: str) -> Any:
    if name in ("DocumentProvenance", "FormatRef", "SectionProvenance", "SourceRef", "Validity"):
        from pyxsd.pipeline import values

        return getattr(values, name)
    if name in ("Occurrence", "OccurrenceSet", "PipelineDocument", "ValidatedXdmView"):
        from pyxsd.pipeline import documents

        return getattr(documents, name)
    if name in ("ResourceFormatError", "ResourceLimitError", "ResourceUriError"):
        from pyxsd.pipeline import errors

        return getattr(errors, name)
    if name in ("PipelineResource", "ResourceBag", "ResourceBagLimits"):
        from pyxsd.pipeline import resources

        return getattr(resources, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
