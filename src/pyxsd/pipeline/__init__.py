"""XDM snapshots and provenance for document processing."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "DocumentProvenance",
    "FormatRef",
    "Occurrence",
    "OccurrenceSet",
    "PipelineDocument",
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
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
