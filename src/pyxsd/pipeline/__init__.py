"""Typed plans, XDM snapshots, and provenance for document processing."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "BindNode",
    "CapabilityFallbackNode",
    "DocumentProvenance",
    "FormatRef",
    "GateNode",
    "GroupMode",
    "GroupNode",
    "ImportNode",
    "Occurrence",
    "OccurrenceSet",
    "PipelineDocument",
    "PipelineResource",
    "PlanBuilder",
    "PlanDefinitionError",
    "ProcessingPlan",
    "ResourceBag",
    "ResourceBagLimits",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "SectionProvenance",
    "SelectNode",
    "SelectionError",
    "SinkNode",
    "SourceRef",
    "TransformNode",
    "ValidateNode",
    "ValidatedXdmView",
    "Validity",
    "XPathSelector",
]

if TYPE_CHECKING:
    from pyxsd.pipeline.documents import (
        Occurrence,
        OccurrenceSet,
        PipelineDocument,
        ValidatedXdmView,
    )
    from pyxsd.pipeline.errors import (
        PlanDefinitionError,
        ResourceFormatError,
        ResourceLimitError,
        ResourceUriError,
        SelectionError,
    )
    from pyxsd.pipeline.plans import (
        BindNode,
        CapabilityFallbackNode,
        GateNode,
        GroupMode,
        GroupNode,
        ImportNode,
        PlanBuilder,
        ProcessingPlan,
        SelectNode,
        SinkNode,
        TransformNode,
        ValidateNode,
    )
    from pyxsd.pipeline.resources import PipelineResource, ResourceBag, ResourceBagLimits
    from pyxsd.pipeline.selectors import XPathSelector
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
    if name in (
        "PlanDefinitionError",
        "ResourceFormatError",
        "ResourceLimitError",
        "ResourceUriError",
        "SelectionError",
    ):
        from pyxsd.pipeline import errors

        return getattr(errors, name)
    if name in ("PipelineResource", "ResourceBag", "ResourceBagLimits"):
        from pyxsd.pipeline import resources

        return getattr(resources, name)
    if name in (
        "BindNode",
        "CapabilityFallbackNode",
        "GateNode",
        "GroupMode",
        "GroupNode",
        "ImportNode",
        "PlanBuilder",
        "ProcessingPlan",
        "SelectNode",
        "SinkNode",
        "TransformNode",
        "ValidateNode",
    ):
        from pyxsd.pipeline import plans

        return getattr(plans, name)
    if name == "XPathSelector":
        from pyxsd.pipeline import selectors

        return selectors.XPathSelector
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
