"""Coordinate document validation, binding, transformation, and explicit output."""

from typing import TYPE_CHECKING, Any

__all__ = [
    "ActionAdapterRegistry",
    "ActionResult",
    "ActionStatus",
    "AdapterContext",
    "AdapterExecutionError",
    "AdapterInput",
    "AssociationPlanCompiler",
    "BinaryFileSink",
    "BindNode",
    "BindingAdapter",
    "BindingView",
    "CallableTransform",
    "CapabilityFallbackNode",
    "CapabilityUnavailable",
    "Destination",
    "DestinationError",
    "DetectionEvidence",
    "DocumentProvenance",
    "ExecutableProviderAdapter",
    "FallbackAttempt",
    "FileDestination",
    "FormatCandidate",
    "FormatInspection",
    "FormatRef",
    "FormatRegistry",
    "FormatSelection",
    "GateNode",
    "GroupMode",
    "GroupNode",
    "ImportAdapter",
    "ImportNode",
    "ImportOutcome",
    "ImportedOccurrence",
    "Inspection",
    "JsonSchemaValidator",
    "JsonTextImporter",
    "Occurrence",
    "OccurrenceSet",
    "OutputArtifact",
    "Pipeline",
    "PipelineDocument",
    "PipelineExecutionError",
    "PipelineResource",
    "PipelineResult",
    "PlanBuilder",
    "PlanDefinitionError",
    "PolicyResourceFetcher",
    "ProcessingPlan",
    "ProfileCompiler",
    "RelaxNgBinding",
    "RelaxNgValidator",
    "Remediation",
    "ResourceBag",
    "ResourceBagLimits",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "RouteCandidate",
    "RoutePlanner",
    "RoutePlanningError",
    "RoutePreferences",
    "RouteSet",
    "RouteStep",
    "RunProvenance",
    "SchematronValidator",
    "SectionProvenance",
    "SelectNode",
    "SelectionError",
    "SinkAdapter",
    "SinkNode",
    "SinkReceipt",
    "SourceRef",
    "TransformAdapter",
    "TransformInput",
    "TransformNode",
    "ValidateNode",
    "ValidatedXdmView",
    "ValidationIssue",
    "ValidationLocation",
    "ValidationOutcome",
    "ValidationReport",
    "ValidatorAdapter",
    "Validity",
    "WeasyPrintProvider",
    "WeasyPrintTransform",
    "XPathSelector",
    "XmlFileSink",
    "XsdBinding",
    "XsdValidator",
    "XsltProvider",
]

if TYPE_CHECKING:
    from pyxsd.pipeline.actions import (
        ActionAdapterRegistry,
        AssociationPlanCompiler,
        ProfileCompiler,
    )
    from pyxsd.pipeline.adapters import (
        AdapterContext,
        AdapterInput,
        BindingAdapter,
        BindingView,
        CallableTransform,
        ImportAdapter,
        ImportedOccurrence,
        ImportOutcome,
        SinkAdapter,
        TransformAdapter,
        TransformInput,
        ValidationIssue,
        ValidationLocation,
        ValidationOutcome,
        ValidationReport,
        ValidatorAdapter,
    )
    from pyxsd.pipeline.documents import (
        Occurrence,
        OccurrenceSet,
        PipelineDocument,
        ValidatedXdmView,
    )
    from pyxsd.pipeline.errors import (
        AdapterExecutionError,
        CapabilityUnavailable,
        DestinationError,
        PipelineExecutionError,
        PlanDefinitionError,
        Remediation,
        ResourceFormatError,
        ResourceLimitError,
        ResourceUriError,
        SelectionError,
    )
    from pyxsd.pipeline.facade import Pipeline
    from pyxsd.pipeline.formats import (
        DetectionEvidence,
        FormatCandidate,
        FormatInspection,
        FormatRegistry,
        FormatSelection,
        Inspection,
    )
    from pyxsd.pipeline.native import (
        JsonSchemaValidator,
        JsonTextImporter,
        RelaxNgBinding,
        RelaxNgValidator,
        SchematronValidator,
        XsdBinding,
        XsdValidator,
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
    from pyxsd.pipeline.providers import ExecutableProviderAdapter, PolicyResourceFetcher
    from pyxsd.pipeline.resources import PipelineResource, ResourceBag, ResourceBagLimits
    from pyxsd.pipeline.results import (
        ActionResult,
        ActionStatus,
        FallbackAttempt,
        OutputArtifact,
        PipelineResult,
        RunProvenance,
    )
    from pyxsd.pipeline.routes import (
        RouteCandidate,
        RoutePlanner,
        RoutePlanningError,
        RoutePreferences,
        RouteSet,
        RouteStep,
    )
    from pyxsd.pipeline.selectors import XPathSelector
    from pyxsd.pipeline.sinks import (
        BinaryFileSink,
        Destination,
        FileDestination,
        SinkReceipt,
        XmlFileSink,
    )
    from pyxsd.pipeline.values import (
        DocumentProvenance,
        FormatRef,
        SectionProvenance,
        SourceRef,
        Validity,
    )
    from pyxsd.pipeline.weasyprint import WeasyPrintProvider, WeasyPrintTransform
    from pyxsd.pipeline.xslt import XsltProvider


def __getattr__(name: str) -> Any:
    if name in (
        "DetectionEvidence",
        "FormatCandidate",
        "FormatInspection",
        "FormatRegistry",
        "FormatSelection",
        "Inspection",
    ):
        from pyxsd.pipeline import formats

        return getattr(formats, name)
    if name in ("ActionAdapterRegistry", "AssociationPlanCompiler", "ProfileCompiler"):
        from pyxsd.pipeline import actions

        return getattr(actions, name)
    if name in ("ExecutableProviderAdapter", "PolicyResourceFetcher"):
        from pyxsd.pipeline import providers

        return getattr(providers, name)
    if name in (
        "RouteCandidate",
        "RoutePlanner",
        "RoutePlanningError",
        "RoutePreferences",
        "RouteSet",
        "RouteStep",
    ):
        from pyxsd.pipeline import routes

        return getattr(routes, name)
    if name == "XsltProvider":
        from pyxsd.pipeline import xslt

        return xslt.XsltProvider
    if name in ("WeasyPrintProvider", "WeasyPrintTransform"):
        from pyxsd.pipeline import weasyprint

        return getattr(weasyprint, name)
    if name in ("DocumentProvenance", "FormatRef", "SectionProvenance", "SourceRef", "Validity"):
        from pyxsd.pipeline import values

        return getattr(values, name)
    if name in ("Occurrence", "OccurrenceSet", "PipelineDocument", "ValidatedXdmView"):
        from pyxsd.pipeline import documents

        return getattr(documents, name)
    if name in (
        "AdapterExecutionError",
        "CapabilityUnavailable",
        "DestinationError",
        "PipelineExecutionError",
        "PlanDefinitionError",
        "Remediation",
        "ResourceFormatError",
        "ResourceLimitError",
        "ResourceUriError",
        "SelectionError",
    ):
        from pyxsd.pipeline import errors

        return getattr(errors, name)
    if name in (
        "AdapterContext",
        "AdapterInput",
        "BindingAdapter",
        "BindingView",
        "CallableTransform",
        "ImportAdapter",
        "ImportOutcome",
        "ImportedOccurrence",
        "SinkAdapter",
        "TransformAdapter",
        "TransformInput",
        "ValidationIssue",
        "ValidationLocation",
        "ValidationOutcome",
        "ValidationReport",
        "ValidatorAdapter",
    ):
        from pyxsd.pipeline import adapters

        return getattr(adapters, name)
    if name in (
        "JsonSchemaValidator",
        "JsonTextImporter",
        "RelaxNgBinding",
        "RelaxNgValidator",
        "SchematronValidator",
        "XsdBinding",
        "XsdValidator",
    ):
        from pyxsd.pipeline import native

        return getattr(native, name)
    if name in ("PipelineResource", "ResourceBag", "ResourceBagLimits"):
        from pyxsd.pipeline import resources

        return getattr(resources, name)
    if name in (
        "ActionResult",
        "ActionStatus",
        "FallbackAttempt",
        "OutputArtifact",
        "PipelineResult",
        "RunProvenance",
    ):
        from pyxsd.pipeline import results

        return getattr(results, name)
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
    if name in ("BinaryFileSink", "Destination", "FileDestination", "SinkReceipt", "XmlFileSink"):
        from pyxsd.pipeline import sinks

        return getattr(sinks, name)
    if name == "Pipeline":
        from pyxsd.pipeline import facade

        return facade.Pipeline
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
