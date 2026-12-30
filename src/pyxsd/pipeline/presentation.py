"""Bounded, JSON-safe projections of pipeline values and failures.

Every public pipeline value is converted field-by-field into an explicit
frozen DTO. Native binding values, native reports, validated views, XDM
items, adapters, and selectors never enter a DTO: they are represented by
counts, presence flags, and caller-supplied addressable handles instead.
Oversized native reports stay outside inline DTOs for the same reason.

``SurfaceLimits`` bounds inline string bytes and inline list lengths while
preserving exact totals. A truncated inline list reports its full source
total and a truncation flag, so a bounded reply never reads as a complete
one. Required structured identity (identifiers, codes, digests, URIs),
remediation fields, and association evidence strings are preserved
verbatim; only descriptive messages, reasons, and diagnostics are bounded
by UTF-8 bytes, and that truncation is always flagged on the DTO. String
bounding never splits a Unicode code point. Set-derived collections (for
example probe capabilities) are emitted in sorted order so conversion is
deterministic; every other collection preserves its source order.

Error mapping preserves stable codes without flattening remediation:
``capability-unavailable``, ``route-blocked``, ``plan-invalid``,
``resource-changed``, ``resource-denied``, ``lock-stale``,
``output-limit``, ``invalid`` (exit 1), the ambiguous-selection codes
(exit 2), and ``operational-error`` (exit 3) are the shared surface codes,
while specific source codes travel in ``detail_code``. Association
resolution and limit failures keep their specific association code and
evidence and remain operational (exit 3); they never collapse into a
generic association code.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from math import isfinite
from typing import ClassVar, Never, TypeVar, cast

from pyxsd.associations.errors import AssociationLimitError, AssociationResolutionError
from pyxsd.associations.model import (
    AssociationIssue,
    AssociationReport,
    CatalogAssociation,
    GroupDecision,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.associations.resolution import (
    AssociationProvenance,
    ResolvedAssociations,
    ResolvedCatalogAssociation,
    ResolvedStylesheetAssociation,
    ResolvedValidation,
    StylesheetProvenance,
)
from pyxsd.catalog.errors import (
    CatalogError,
    CatalogLockError,
    ResourceUnavailable,
    ResourceVerificationError,
)
from pyxsd.exceptions import ValidationError
from pyxsd.extension_views import NativeLocation
from pyxsd.locations import ConstraintInfo, DataLocation, IssueLocation, SourceTextSpan
from pyxsd.pipeline.adapters import ValidationIssue, ValidationLocation, ValidationReport
from pyxsd.pipeline.errors import (
    AdapterExecutionError,
    CapabilityUnavailable,
    DestinationError,
    PipelineExecutionError,
    PlanDefinitionError,
    Remediation,
    ResourceLimitError,
    SelectionError,
)
from pyxsd.pipeline.formats import DetectionEvidence, FormatCandidate, FormatSelection, Inspection
from pyxsd.pipeline.plans import (
    BindNode,
    CapabilityFallbackNode,
    GateNode,
    GroupNode,
    ImportNode,
    ProcessingPlan,
    SelectNode,
    SinkNode,
    TransformNode,
    ValidateNode,
)
from pyxsd.pipeline.results import ActionResult, OutputArtifact, PipelineResult, RunProvenance
from pyxsd.pipeline.routes import RouteCandidate, RoutePlanningError, RouteSet, RouteStep
from pyxsd.pipeline.values import FormatRef, SourceRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.validation import ValidationIssue as NativeValidationIssue

__all__ = [
    "ActionDTO",
    "AssociationDTO",
    "AssociationIssueDTO",
    "AssociationProvenanceDTO",
    "AssociationReportDTO",
    "BindingDTO",
    "DetectionEvidenceDTO",
    "ErrorDTO",
    "FallbackAttemptDTO",
    "FormatCandidateDTO",
    "FormatDTO",
    "FormatSelectionDTO",
    "GroupDecisionDTO",
    "InspectionDTO",
    "IssueLocationDTO",
    "OutputArtifactDTO",
    "PartialAssociationsDTO",
    "PathStepDTO",
    "PlanDTO",
    "PlanNodeDTO",
    "ProviderProbeDTO",
    "PseudoAttributeDTO",
    "RemediationDTO",
    "ResolvedCatalogDTO",
    "ResolvedStylesheetDTO",
    "ResolvedValidationDTO",
    "ResultDTO",
    "RouteDTO",
    "RouteStepDTO",
    "RoutesDTO",
    "RuleDiagnosticDTO",
    "RuleLocationDTO",
    "RunProvenanceDTO",
    "SinkReceiptDTO",
    "SourceDTO",
    "SourceSpanDTO",
    "StylesheetProvenanceDTO",
    "SurfaceLimits",
    "ValidationIssueDTO",
    "ValidationLocationDTO",
    "ValidationReportDTO",
    "present_error",
    "present_inspection",
    "present_plan",
    "present_result",
    "present_routes",
    "present_validation_report",
]

_MAX_CAUSE_DEPTH = 4
_EXIT_BY_CODE = {"invalid": 1, "ambiguous-format": 2, "ambiguous-route": 2}
_T = TypeVar("_T")


def _require_int(value: object, field_name: str) -> int:
    if type(value) is bool:
        raise TypeError(f"{field_name} must be an integer")
    if type(value) is float:
        if not isfinite(value):
            raise ValueError(f"{field_name} must be finite")
        raise TypeError(f"{field_name} must be an integer")
    if type(value) is int:
        return value
    if isinstance(value, int):
        return int.__int__(value)
    raise TypeError(f"{field_name} must be an integer")


def _optional_int(value: object, field_name: str) -> int | None:
    return None if value is None else _require_int(value, field_name)


def _require_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{field_name} must be a bool")
    return value


def _optional_bool(value: object, field_name: str) -> bool | None:
    return None if value is None else _require_bool(value, field_name)


def _identity_text(
    value: object, field_name: str, *, allow_none: bool = False, allow_empty: bool = False
) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise TypeError(f"{field_name} must be a non-empty string")
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a non-empty string")
    text = str.__str__(value)
    if not allow_empty and not text:
        raise ValueError(f"{field_name} must not be empty")
    return text


def _str_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise TypeError(f"{field_name} must be an iterable of non-empty strings")
    entries: list[str] = []
    for entry in value:
        entries.append(str(_identity_text(entry, field_name)))
    return tuple(entries)


def _text_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise TypeError(f"{field_name} must be an iterable of strings")
    entries: list[str] = []
    for entry in value:
        entries.append(str(_identity_text(entry, field_name, allow_empty=True)))
    return tuple(entries)


def _pairs_tuple(value: object, field_name: str) -> tuple[tuple[str, str], ...]:
    if isinstance(value, Mapping):
        entries: Iterable[object] = tuple(value.items())
    elif isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Iterable):
        raise TypeError(f"{field_name} must be string pairs")
    else:
        entries = value
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        if isinstance(entry, (str, bytes, bytearray, Mapping)) or not isinstance(entry, Iterable):
            raise TypeError(f"{field_name} must be string pairs")
        pair = tuple(entry)
        if len(pair) != 2:
            raise ValueError(f"{field_name} must contain string pairs")
        pairs.append(
            (
                str(_identity_text(pair[0], field_name, allow_empty=True)),
                str(_identity_text(pair[1], field_name, allow_empty=True)),
            )
        )
    return tuple(pairs)


def _nested_tuple(
    value: object, field_name: str, expected: type[_T], *, alternative: type[_T] | None = None
) -> tuple[_T, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise TypeError(f"{field_name} must be a tuple of {expected.__name__} values")
    entries = tuple(value)
    for entry in entries:
        if type(entry) is not expected and type(entry) is not alternative:
            raise TypeError(f"{field_name} must be a tuple of {expected.__name__} values")
    return cast("tuple[_T, ...]", entries)


def _nested(value: object, field_name: str, expected: type[_T]) -> _T:
    if type(value) is not expected:
        raise TypeError(f"{field_name} must be a {expected.__name__}")
    return value


def _optional_nested(value: object, field_name: str, expected: type[_T]) -> _T | None:
    return None if value is None else _nested(value, field_name, expected)


def _bounded_text(
    value: object, limits: SurfaceLimits, field_name: str, *, allow_none: bool = False
) -> tuple[str | None, bool]:
    """Bound descriptive text by UTF-8 bytes without splitting a code point."""
    text = _identity_text(value, field_name, allow_none=allow_none, allow_empty=True)
    if text is None:
        return None, False
    total = 0
    kept: list[str] = []
    for character in text:
        size = len(character.encode("utf-8", errors="surrogatepass"))
        if total + size > limits.max_string_bytes:
            return "".join(kept), True
        total += size
        kept.append(character)
    return text, False


def _truncate(values: tuple[_T, ...], limit: int) -> tuple[tuple[_T, ...], int, bool]:
    return values[:limit], len(values), len(values) > limit


def _bounded_dtos(
    values: tuple[_T, ...], limit: int, convert: object
) -> tuple[tuple[object, ...], int, bool]:
    inline, total, truncated = _truncate(values, limit)
    return tuple(convert(item) for item in inline), total, truncated  # type: ignore[operator]


def _handle_map(value: object, field_name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be a mapping of handles")
    handles: dict[str, str] = {}
    for key, handle in value.items():
        handles[str(_identity_text(key, field_name))] = str(_identity_text(handle, field_name))
    return handles


def _limits(value: SurfaceLimits | None) -> SurfaceLimits:
    if value is None:
        return SurfaceLimits()
    if type(value) is not SurfaceLimits:
        raise TypeError("limits must be a SurfaceLimits or None")
    return value


@dataclass(frozen=True, slots=True)
class SurfaceLimits:
    """Inline bounds for a presentation reply.

    Each list bound limits inline records for its category while the DTO
    preserves the exact source total. ``max_string_bytes`` bounds
    descriptive text by UTF-8 bytes; structured identity, codes,
    remediation fields, and association evidence are preserved verbatim
    and never bounded by it. Bounds must be non-negative integers;
    nonfinite values raise :exc:`ValueError` and other invalid types raise
    :exc:`TypeError`.
    """

    max_candidates: int = 16
    max_routes: int = 32
    max_plan_nodes: int = 128
    max_actions: int = 128
    max_issues: int = 64
    max_associations: int = 64
    max_diagnostics: int = 64
    max_list_items: int = 64
    max_string_bytes: int = 1024

    def __post_init__(self) -> None:
        for limit_field in fields(self):
            value = _require_int(getattr(self, limit_field.name), limit_field.name)
            if value < 0:
                raise ValueError(f"{limit_field.name} must be non-negative")
            object.__setattr__(self, limit_field.name, value)


@dataclass(frozen=True, slots=True)
class FormatDTO:
    """Runtime format identity fields, preserved verbatim."""

    media_type: str
    profile: str | None = None
    version: str | None = None
    packaging: str | None = None
    catalog_id: str | None = None
    representation: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "media_type", _identity_text(self.media_type, "media_type"))
        for name in ("profile", "version", "packaging", "catalog_id", "representation"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )


@dataclass(frozen=True, slots=True)
class SourceDTO:
    """Source identity, base URI, and digest fields."""

    source_id: str
    base_uri: str | None = None
    sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_id", _identity_text(self.source_id, "source_id"))
        object.__setattr__(
            self,
            "base_uri",
            _identity_text(self.base_uri, "base_uri", allow_none=True, allow_empty=True),
        )
        object.__setattr__(
            self, "sha256", _identity_text(self.sha256, "sha256", allow_none=True, allow_empty=True)
        )


@dataclass(frozen=True, slots=True)
class RemediationDTO:
    """Display-only remediation guidance, preserved field-by-field.

    ``alternatives`` names separately selectable provider or capability
    alternatives in source order. A remediation never installs or
    configures anything when converted.
    """

    summary: str
    adapter_id: str | None = None
    capabilities: tuple[str, ...] = ()
    configuration_keys: tuple[str, ...] = ()
    documentation_links: tuple[str, ...] = ()
    alternatives: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", _identity_text(self.summary, "summary"))
        object.__setattr__(
            self,
            "adapter_id",
            _identity_text(self.adapter_id, "adapter_id", allow_none=True, allow_empty=True),
        )
        for name in ("capabilities", "configuration_keys", "documentation_links", "alternatives"):
            object.__setattr__(self, name, _str_tuple(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class PathStepDTO:
    """One structured path step: expanded name and same-name sibling index."""

    name: str
    index: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _identity_text(self.name, "name", allow_empty=True))
        object.__setattr__(self, "index", _require_int(self.index, "index"))


@dataclass(frozen=True, slots=True)
class SourceSpanDTO:
    """A half-open character span in original source text."""

    start: int
    end: int
    line: int
    column: int
    end_line: int
    end_column: int

    def __post_init__(self) -> None:
        for name in ("start", "end", "line", "column", "end_line", "end_column"):
            object.__setattr__(self, name, _require_int(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class IssueLocationDTO:
    """A source occurrence projected field-by-field.

    ``pointer`` and ``schema_pointer`` are populated only for JSON data
    locations; they remain ``None`` for XML locations.
    """

    source: str | None = None
    path: tuple[PathStepDTO, ...] = ()
    attribute: str | None = None
    span: SourceSpanDTO | None = None
    pointer: str | None = None
    schema_pointer: str | None = None

    def __post_init__(self) -> None:
        for name in ("source", "attribute", "pointer", "schema_pointer"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "path", _nested_tuple(self.path, "path", PathStepDTO))
        object.__setattr__(self, "span", _optional_nested(self.span, "span", SourceSpanDTO))


@dataclass(frozen=True, slots=True)
class PseudoAttributeDTO:
    """One decoded pseudo-attribute with its exact source offsets."""

    name: str
    value: str
    name_offset: int
    value_offset: int
    end_offset: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _identity_text(self.name, "name", allow_empty=True))
        object.__setattr__(self, "value", _identity_text(self.value, "value", allow_empty=True))
        for name in ("name_offset", "value_offset", "end_offset"):
            object.__setattr__(self, name, _require_int(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class ProviderProbeDTO:
    """One provider probe outcome. Capabilities are emitted sorted."""

    provider_id: str
    available: bool
    capabilities: tuple[str, ...] = ()
    observed_name: str | None = None
    observed_version: str | None = None
    details: tuple[tuple[str, str], ...] = ()
    remediation: RemediationDTO | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider_id", _identity_text(self.provider_id, "provider_id"))
        object.__setattr__(self, "available", _require_bool(self.available, "available"))
        object.__setattr__(self, "capabilities", _str_tuple(self.capabilities, "capabilities"))
        for name in ("observed_name", "observed_version"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "details", _pairs_tuple(self.details, "details"))
        object.__setattr__(
            self, "remediation", _optional_nested(self.remediation, "remediation", RemediationDTO)
        )


@dataclass(frozen=True, slots=True)
class DetectionEvidenceDTO:
    """One format-detection observation with its ranking weight."""

    code: str
    value: str
    weight: int
    origin: str

    def __post_init__(self) -> None:
        for name in ("code", "value", "origin"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_empty=True)
            )
        object.__setattr__(self, "weight", _require_int(self.weight, "weight"))


@dataclass(frozen=True, slots=True)
class FormatCandidateDTO:
    """One ranked format candidate. ``evidence`` is bounded inline."""

    candidate_id: str
    format: FormatDTO
    record_id: str | None = None
    score: int = 0
    evidence: tuple[DetectionEvidenceDTO, ...] = ()
    total_evidence: int = 0
    evidence_truncated: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidate_id", _identity_text(self.candidate_id, "candidate_id"))
        object.__setattr__(self, "format", _nested(self.format, "format", FormatDTO))
        object.__setattr__(
            self,
            "record_id",
            _identity_text(self.record_id, "record_id", allow_none=True, allow_empty=True),
        )
        object.__setattr__(self, "score", _require_int(self.score, "score"))
        object.__setattr__(
            self, "evidence", _nested_tuple(self.evidence, "evidence", DetectionEvidenceDTO)
        )
        object.__setattr__(
            self, "total_evidence", _require_int(self.total_evidence, "total_evidence")
        )
        object.__setattr__(
            self, "evidence_truncated", _require_bool(self.evidence_truncated, "evidence_truncated")
        )


@dataclass(frozen=True, slots=True)
class FormatSelectionDTO:
    """An explicit caller selection of one format candidate."""

    candidate: FormatCandidateDTO
    explicit: bool

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "candidate", _nested(self.candidate, "candidate", FormatCandidateDTO)
        )
        object.__setattr__(self, "explicit", _require_bool(self.explicit, "explicit"))


@dataclass(frozen=True, slots=True)
class AssociationDTO:
    """One discovered association projected field-by-field.

    ``kind`` is ``catalog``, ``xml-model``, ``xml-stylesheet``, or ``xsd``.
    Fields that do not apply to a kind remain ``None`` or empty. ``source``
    is the XSD hint attribute name for ``xsd`` associations.
    """

    kind: str
    ordinal: int = 0
    href: str | None = None
    catalog: str | None = None
    namespace: str | None = None
    source: str | None = None
    type: str | None = None
    schematypens: str | None = None
    charset: str | None = None
    title: str | None = None
    media: str | None = None
    group: str | None = None
    phase: str | None = None
    extensions: tuple[tuple[str, str], ...] = ()
    alternate: bool | None = None
    ordering_valid: bool | None = None
    selected: bool | None = None
    supported: bool | None = None
    base_uri: str | None = None
    content: str = ""
    pseudo_attributes: tuple[PseudoAttributeDTO, ...] = ()
    source_location: IssueLocationDTO | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _identity_text(self.kind, "kind"))
        object.__setattr__(self, "ordinal", _require_int(self.ordinal, "ordinal"))
        for name in (
            "href",
            "catalog",
            "namespace",
            "source",
            "type",
            "schematypens",
            "charset",
            "title",
            "media",
            "group",
            "phase",
            "base_uri",
        ):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "extensions", _pairs_tuple(self.extensions, "extensions"))
        for name in ("alternate", "ordering_valid", "selected", "supported"):
            object.__setattr__(self, name, _optional_bool(getattr(self, name), name))
        object.__setattr__(
            self, "content", _identity_text(self.content, "content", allow_empty=True)
        )
        object.__setattr__(
            self,
            "pseudo_attributes",
            _nested_tuple(self.pseudo_attributes, "pseudo_attributes", PseudoAttributeDTO),
        )
        object.__setattr__(
            self,
            "source_location",
            _optional_nested(self.source_location, "source_location", IssueLocationDTO),
        )


@dataclass(frozen=True, slots=True)
class AssociationIssueDTO:
    """One ignored, invalid, or unsupported association finding."""

    code: str
    message: str
    target: str | None = None
    ordinal: int | None = None
    location: IssueLocationDTO | None = None
    excerpt: str | None = None
    severity: str = "error"

    def __post_init__(self) -> None:
        for name in ("code", "message", "severity"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_empty=True)
            )
        for name in ("target", "excerpt"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "ordinal", _optional_int(self.ordinal, "ordinal"))
        object.__setattr__(
            self, "location", _optional_nested(self.location, "location", IssueLocationDTO)
        )


@dataclass(frozen=True, slots=True)
class GroupDecisionDTO:
    """The group-selection outcome for one association."""

    ordinal: int
    selected: bool
    reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "ordinal", _require_int(self.ordinal, "ordinal"))
        object.__setattr__(self, "selected", _require_bool(self.selected, "selected"))
        object.__setattr__(self, "reason", _identity_text(self.reason, "reason", allow_empty=True))


@dataclass(frozen=True, slots=True)
class AssociationReportDTO:
    """Association evidence with exact totals for every bounded list."""

    source: str | None = None
    group: str | None = None
    associations: tuple[AssociationDTO, ...] = ()
    total_associations: int = 0
    associations_truncated: bool = False
    issues: tuple[AssociationIssueDTO, ...] = ()
    total_issues: int = 0
    issues_truncated: bool = False
    decisions: tuple[GroupDecisionDTO, ...] = ()
    total_decisions: int = 0
    decisions_truncated: bool = False

    def __post_init__(self) -> None:
        for name in ("source", "group"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(
            self, "associations", _nested_tuple(self.associations, "associations", AssociationDTO)
        )
        object.__setattr__(
            self,
            "total_associations",
            _require_int(self.total_associations, "total_associations"),
        )
        object.__setattr__(
            self,
            "associations_truncated",
            _require_bool(self.associations_truncated, "associations_truncated"),
        )
        object.__setattr__(
            self, "issues", _nested_tuple(self.issues, "issues", AssociationIssueDTO)
        )
        object.__setattr__(self, "total_issues", _require_int(self.total_issues, "total_issues"))
        object.__setattr__(
            self, "issues_truncated", _require_bool(self.issues_truncated, "issues_truncated")
        )
        object.__setattr__(
            self, "decisions", _nested_tuple(self.decisions, "decisions", GroupDecisionDTO)
        )
        object.__setattr__(
            self, "total_decisions", _require_int(self.total_decisions, "total_decisions")
        )
        object.__setattr__(
            self,
            "decisions_truncated",
            _require_bool(self.decisions_truncated, "decisions_truncated"),
        )


@dataclass(frozen=True, slots=True)
class InspectionDTO:
    """Format candidates, selection state, and association evidence."""

    source: SourceDTO
    candidates: tuple[FormatCandidateDTO, ...] = ()
    total_candidates: int = 0
    candidates_truncated: bool = False
    ambiguous: bool = False
    selected: FormatSelectionDTO | None = None
    associations: AssociationReportDTO | None = None
    association_pis: tuple[tuple[str, str], ...] = ()
    total_association_pis: int = 0
    association_pis_truncated: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", _nested(self.source, "source", SourceDTO))
        object.__setattr__(
            self, "candidates", _nested_tuple(self.candidates, "candidates", FormatCandidateDTO)
        )
        object.__setattr__(
            self, "total_candidates", _require_int(self.total_candidates, "total_candidates")
        )
        object.__setattr__(
            self,
            "candidates_truncated",
            _require_bool(self.candidates_truncated, "candidates_truncated"),
        )
        object.__setattr__(self, "ambiguous", _require_bool(self.ambiguous, "ambiguous"))
        object.__setattr__(
            self, "selected", _optional_nested(self.selected, "selected", FormatSelectionDTO)
        )
        object.__setattr__(
            self,
            "associations",
            _optional_nested(self.associations, "associations", AssociationReportDTO),
        )
        object.__setattr__(
            self, "association_pis", _pairs_tuple(self.association_pis, "association_pis")
        )
        object.__setattr__(
            self,
            "total_association_pis",
            _require_int(self.total_association_pis, "total_association_pis"),
        )
        object.__setattr__(
            self,
            "association_pis_truncated",
            _require_bool(self.association_pis_truncated, "association_pis_truncated"),
        )


@dataclass(frozen=True, slots=True)
class RouteStepDTO:
    """One typed transform edge in a route, in source order."""

    transform_id: str
    provider_id: str
    input_format: FormatDTO
    output_format: FormatDTO
    capability: str
    fidelity: str
    loss: tuple[str, ...] = ()
    cost: int = 1
    required_bindings: tuple[str, ...] = ()
    required_views: tuple[str, ...] = ()
    requirement_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("transform_id", "provider_id", "capability", "fidelity"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        object.__setattr__(
            self, "input_format", _nested(self.input_format, "input_format", FormatDTO)
        )
        object.__setattr__(
            self, "output_format", _nested(self.output_format, "output_format", FormatDTO)
        )
        object.__setattr__(self, "loss", _str_tuple(self.loss, "loss"))
        object.__setattr__(self, "cost", _require_int(self.cost, "cost"))
        for name in ("required_bindings", "required_views", "requirement_ids"):
            object.__setattr__(self, name, _str_tuple(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class RouteDTO:
    """One route candidate. Its executable plan stays outside the DTO;
    ``plan_identity`` and ``plan_terminal`` address it by identity.
    ``eligibility`` is ``ineligible`` when the route's declared structure
    cannot satisfy its formula or preferences; ``structural_remediation``
    then names those reasons and is empty for an ``eligible`` route.

    :raises TypeError: ``steps``, ``probes``, ``remediation``, or
        ``structural_remediation`` holds a value of the wrong type.
    :raises ValueError: ``eligibility`` is not ``eligible`` or ``ineligible``.
    """

    id: str
    status: str
    plan_identity: str
    plan_terminal: str
    steps: tuple[RouteStepDTO, ...] = ()
    gates: tuple[str, ...] = ()
    probes: tuple[ProviderProbeDTO, ...] = ()
    remediation: tuple[RemediationDTO, ...] = ()
    fidelity_rank: int = 0
    loss: tuple[str, ...] = ()
    total_cost: int = 0
    formula_id: str | None = None
    transport: str | None = None
    step_transports: tuple[str, ...] = ()
    intermediate_formats: tuple[FormatDTO, ...] = ()
    eligibility: str = "eligible"
    structural_remediation: tuple[RemediationDTO, ...] = ()

    def __post_init__(self) -> None:
        for name in ("id", "status", "plan_identity", "plan_terminal"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        for name in ("formula_id", "transport"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_none=True)
            )
        object.__setattr__(self, "steps", _nested_tuple(self.steps, "steps", RouteStepDTO))
        object.__setattr__(
            self, "step_transports", _str_tuple(self.step_transports, "step_transports")
        )
        object.__setattr__(
            self,
            "intermediate_formats",
            _nested_tuple(self.intermediate_formats, "intermediate_formats", FormatDTO),
        )
        object.__setattr__(self, "gates", _str_tuple(self.gates, "gates"))
        object.__setattr__(self, "probes", _nested_tuple(self.probes, "probes", ProviderProbeDTO))
        object.__setattr__(
            self, "remediation", _nested_tuple(self.remediation, "remediation", RemediationDTO)
        )
        object.__setattr__(
            self,
            "structural_remediation",
            _nested_tuple(self.structural_remediation, "structural_remediation", RemediationDTO),
        )
        object.__setattr__(self, "fidelity_rank", _require_int(self.fidelity_rank, "fidelity_rank"))
        object.__setattr__(self, "loss", _str_tuple(self.loss, "loss"))
        object.__setattr__(self, "total_cost", _require_int(self.total_cost, "total_cost"))
        eligibility = _identity_text(self.eligibility, "eligibility")
        if eligibility not in ("eligible", "ineligible"):
            raise ValueError("eligibility must be 'eligible' or 'ineligible'")
        object.__setattr__(self, "eligibility", eligibility)


@dataclass(frozen=True, slots=True)
class RoutesDTO:
    """Ranked available and blocked routes with exact totals.

    Omitted counts include routes excluded by either planning or presentation
    limits. ``truncated`` is true whenever inline routes do not cover the
    exact total.
    """

    available: tuple[RouteDTO, ...] = ()
    total_available: int = 0
    available_truncated: bool = False
    blocked: tuple[RouteDTO, ...] = ()
    total_blocked: int = 0
    blocked_truncated: bool = False
    omitted_available: int = 0
    omitted_blocked: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "available", _nested_tuple(self.available, "available", RouteDTO))
        object.__setattr__(self, "blocked", _nested_tuple(self.blocked, "blocked", RouteDTO))
        for name in (
            "total_available",
            "total_blocked",
            "omitted_available",
            "omitted_blocked",
        ):
            object.__setattr__(self, name, _require_int(getattr(self, name), name))
        for name in ("available_truncated", "blocked_truncated"):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class PlanNodeDTO:
    """One plan node projected field-by-field.

    ``adapter_id`` and ``config_digest`` name the node's adapter or
    selector component; the component object itself never enters the DTO.
    """

    id: str
    kind: str
    source: str | None = None
    adapter_id: str | None = None
    config_digest: str | None = None
    gates: tuple[str, ...] = ()
    bindings: tuple[str, ...] = ()
    views: tuple[str, ...] = ()
    action: str | None = None
    mode: str | None = None
    children: tuple[str, ...] = ()
    alternatives: tuple[str, ...] = ()
    codes: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    destination: str | None = None

    def __post_init__(self) -> None:
        for name in ("id", "kind"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        for name in ("source", "adapter_id", "config_digest", "action", "mode", "destination"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        for name in (
            "gates",
            "bindings",
            "views",
            "children",
            "alternatives",
            "codes",
            "capabilities",
        ):
            object.__setattr__(self, name, _str_tuple(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class PlanDTO:
    """A processing plan graph bounded with its exact node total."""

    identity: str
    terminal: str
    nodes: tuple[PlanNodeDTO, ...] = ()
    total_nodes: int = 0
    truncated: bool = False

    def __post_init__(self) -> None:
        for name in ("identity", "terminal"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        object.__setattr__(self, "nodes", _nested_tuple(self.nodes, "nodes", PlanNodeDTO))
        object.__setattr__(self, "total_nodes", _require_int(self.total_nodes, "total_nodes"))
        object.__setattr__(self, "truncated", _require_bool(self.truncated, "truncated"))


@dataclass(frozen=True, slots=True)
class ValidationLocationDTO:
    """A validation diagnostic address without its native address value."""

    node_id: str | None = None
    path: tuple[PathStepDTO, ...] | None = None
    pointer: str | None = None
    native_present: bool = False

    def __post_init__(self) -> None:
        for name in ("node_id", "pointer"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        if self.path is not None:
            object.__setattr__(self, "path", _nested_tuple(self.path, "path", PathStepDTO))
        object.__setattr__(
            self, "native_present", _require_bool(self.native_present, "native_present")
        )


@dataclass(frozen=True, slots=True)
class RuleLocationDTO(ValidationLocationDTO):
    """Exact source address of a primary or related extension finding."""

    source: str | None = None
    attribute: str | None = None
    span: SourceSpanDTO | None = None
    document_index: int | None = None

    def __post_init__(self) -> None:
        ValidationLocationDTO.__post_init__(self)
        for name in ("source", "attribute"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "span", _optional_nested(self.span, "span", SourceSpanDTO))
        index = _optional_int(self.document_index, "document_index")
        if index is not None and index < 0:
            raise ValueError("document_index must be nonnegative")
        object.__setattr__(self, "document_index", index)


@dataclass(frozen=True, slots=True)
class ValidationIssueDTO:
    """One common diagnostic without the original native issue object.

    Additive findings use :class:`RuleDiagnosticDTO` to carry structured
    evidence in addition to the common fields.
    """

    code: str
    message: str
    message_truncated: bool = False
    location: ValidationLocationDTO | None = None
    native_present: bool = False
    _location_type: ClassVar[type[ValidationLocationDTO]] = ValidationLocationDTO

    def __post_init__(self) -> None:
        for name in ("code", "message"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_empty=True)
            )
        object.__setattr__(
            self, "message_truncated", _require_bool(self.message_truncated, "message_truncated")
        )
        object.__setattr__(
            self, "location", _optional_nested(self.location, "location", self._location_type)
        )
        object.__setattr__(
            self, "native_present", _require_bool(self.native_present, "native_present")
        )


class _FrozenEvidence(dict[str, object]):
    """An immutable JSON object compatible with dataclasses.asdict and JSON encoding."""

    __slots__ = ()

    def _reject_write(self, *args: object, **kwargs: object) -> Never:
        raise TypeError("rule evidence is immutable")

    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = (
        _reject_write
    )

    def __deepcopy__(self, memo: dict[int, object]) -> _FrozenEvidence:
        return self


def _freeze_evidence(value: object) -> object:
    if isinstance(value, Mapping):
        return _FrozenEvidence(
            (str(_identity_text(key, "evidence key", allow_empty=True)), _freeze_evidence(item))
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return tuple(map(_freeze_evidence, value))
    if value is None or type(value) is bool:
        return value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int.__int__(value)
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("rule evidence numbers must be finite")
        return float.__float__(value)
    raise TypeError("rule evidence must contain JSON values")


@dataclass(frozen=True, slots=True)
class RuleDiagnosticDTO(ValidationIssueDTO):
    """An additive diagnostic with an owned, immutable snapshot of JSON evidence."""

    severity: str = field(kw_only=True)
    location_precision: str = "unknown"
    related_locations: tuple[RuleLocationDTO, ...] = ()
    constraint: ConstraintInfo | None = None
    details: Mapping[str, object] | None = None
    location: RuleLocationDTO | None = None
    _location_type: ClassVar[type[RuleLocationDTO]] = RuleLocationDTO

    def __post_init__(self) -> None:
        ValidationIssueDTO.__post_init__(self)
        severity = _identity_text(self.severity, "severity")
        if severity not in ("error", "warning"):
            raise ValueError("severity must be 'error' or 'warning'")
        precision = _identity_text(self.location_precision, "location_precision")
        if precision not in ("exact", "container", "component", "unknown"):
            raise ValueError("location_precision must be exact, container, component, or unknown")
        object.__setattr__(self, "severity", severity)
        object.__setattr__(self, "location_precision", precision)
        object.__setattr__(
            self,
            "related_locations",
            _nested_tuple(self.related_locations, "related_locations", RuleLocationDTO),
        )
        constraint = _optional_nested(self.constraint, "constraint", ConstraintInfo)
        if self.details is not None and not isinstance(self.details, Mapping):
            raise TypeError("details must be a mapping or None")
        try:
            details = _freeze_evidence(self.details)
            if constraint is not None:
                constraint = ConstraintInfo(
                    str(_identity_text(constraint.kind, "constraint kind")),
                    _freeze_evidence(constraint.expected),
                    _freeze_evidence(constraint.actual),
                )
        except RecursionError as exc:
            raise ValueError("rule evidence is cyclic or too deeply nested") from exc
        object.__setattr__(self, "details", details)
        object.__setattr__(self, "constraint", constraint)


@dataclass(frozen=True, slots=True)
class ValidationReportDTO:
    """Projected validation issues with their exact total."""

    issues: tuple[ValidationIssueDTO, ...] = ()
    total_issues: int = 0
    issues_truncated: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "issues",
            _nested_tuple(self.issues, "issues", ValidationIssueDTO, alternative=RuleDiagnosticDTO),
        )
        object.__setattr__(self, "total_issues", _require_int(self.total_issues, "total_issues"))
        object.__setattr__(
            self, "issues_truncated", _require_bool(self.issues_truncated, "issues_truncated")
        )


@dataclass(frozen=True, slots=True)
class FallbackAttemptDTO:
    """One capability-fallback alternative invoked during a run."""

    alternative_id: str
    codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "alternative_id", _identity_text(self.alternative_id, "alternative_id")
        )
        object.__setattr__(self, "codes", _str_tuple(self.codes, "codes"))


@dataclass(frozen=True, slots=True)
class BindingDTO:
    """Binding metadata without the native bound value."""

    name: str
    validity: str
    source_action: str
    native_present: bool = False
    has_view: bool = False

    def __post_init__(self) -> None:
        for name in ("name", "validity", "source_action"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        for name in ("native_present", "has_view"):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class SinkReceiptDTO:
    """Delivery details for one completed sink."""

    sink_id: str
    destination_key: str
    path: str | None = None
    bytes_written: int | None = None
    media_type: str | None = None

    def __post_init__(self) -> None:
        for name in ("sink_id", "destination_key"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        for name in ("path", "media_type"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(
            self, "bytes_written", _optional_int(self.bytes_written, "bytes_written")
        )


@dataclass(frozen=True, slots=True)
class OutputArtifactDTO:
    """One decided sink outcome. ``handle`` is a caller-supplied
    addressable reference for the delivered artifact, keyed by sink ID.
    """

    sink_id: str
    destination_key: str
    status: str
    reason: str | None = None
    reason_truncated: bool = False
    receipt: SinkReceiptDTO | None = None
    handle: str | None = None

    def __post_init__(self) -> None:
        for name in ("sink_id", "destination_key", "status"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        object.__setattr__(
            self,
            "reason",
            _identity_text(self.reason, "reason", allow_none=True, allow_empty=True),
        )
        object.__setattr__(
            self, "reason_truncated", _require_bool(self.reason_truncated, "reason_truncated")
        )
        object.__setattr__(
            self, "receipt", _optional_nested(self.receipt, "receipt", SinkReceiptDTO)
        )
        object.__setattr__(
            self,
            "handle",
            _identity_text(self.handle, "handle", allow_none=True, allow_empty=True),
        )


@dataclass(frozen=True, slots=True)
class ActionDTO:
    """One node's recorded outcome without native payloads.

    Native reports, views, and occurrence items are represented by counts;
    ``native_handle`` is a caller-supplied addressable reference keyed by
    action ID. ``cause_type``, ``cause_code``, and the bounded
    ``cause_message`` describe a failed action's cause.
    """

    node_id: str
    status: str
    validity: str
    reason: str | None = None
    reason_truncated: bool = False
    report: ValidationReportDTO | None = None
    attempts: tuple[FallbackAttemptDTO, ...] = ()
    bindings: tuple[BindingDTO, ...] = ()
    total_bindings: int = 0
    bindings_truncated: bool = False
    native_report_count: int = 0
    view_count: int = 0
    occurrence_count: int = 0
    cause_type: str | None = None
    cause_code: str | None = None
    cause_message: str | None = None
    cause_message_truncated: bool = False
    native_handle: str | None = None

    def __post_init__(self) -> None:
        for name in ("node_id", "status", "validity"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        for name in ("reason", "cause_type", "cause_code", "native_handle"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(
            self,
            "cause_message",
            _identity_text(self.cause_message, "cause_message", allow_none=True, allow_empty=True),
        )
        for name in ("reason_truncated", "bindings_truncated", "cause_message_truncated"):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))
        object.__setattr__(
            self, "report", _optional_nested(self.report, "report", ValidationReportDTO)
        )
        object.__setattr__(
            self, "attempts", _nested_tuple(self.attempts, "attempts", FallbackAttemptDTO)
        )
        object.__setattr__(self, "bindings", _nested_tuple(self.bindings, "bindings", BindingDTO))
        for name in (
            "total_bindings",
            "native_report_count",
            "view_count",
            "occurrence_count",
        ):
            object.__setattr__(self, name, _require_int(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class RunProvenanceDTO:
    """Structural facts observed while running one plan."""

    plan_identity: str
    resource_hashes: tuple[tuple[str, str], ...] = ()
    total_resource_hashes: int = 0
    resource_hashes_truncated: bool = False
    adapter_ids: tuple[str, ...] = ()
    total_adapter_ids: int = 0
    adapter_ids_truncated: bool = False
    diagnostics: tuple[str, ...] = ()
    total_diagnostics: int = 0
    diagnostics_truncated: bool = False
    diagnostic_text_truncated: bool = False
    route_id: str | None = None
    intermediate_formats: tuple[FormatDTO, ...] = ()
    provider_probes: tuple[ProviderProbeDTO, ...] = ()
    formula_id: str | None = None
    transform_ids: tuple[str, ...] = ()
    formula_resources: tuple[tuple[str, str, str], ...] = ()
    total_formula_resources: int = 0
    formula_resources_truncated: bool = False
    transport: str | None = None
    step_transports: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "plan_identity", _identity_text(self.plan_identity, "plan_identity")
        )
        object.__setattr__(
            self, "resource_hashes", _pairs_tuple(self.resource_hashes, "resource_hashes")
        )
        object.__setattr__(self, "adapter_ids", _str_tuple(self.adapter_ids, "adapter_ids"))
        object.__setattr__(self, "diagnostics", _text_tuple(self.diagnostics, "diagnostics"))
        object.__setattr__(
            self,
            "route_id",
            _identity_text(self.route_id, "route_id", allow_none=True, allow_empty=True),
        )
        object.__setattr__(
            self,
            "intermediate_formats",
            _nested_tuple(self.intermediate_formats, "intermediate_formats", FormatDTO),
        )
        object.__setattr__(
            self,
            "provider_probes",
            _nested_tuple(self.provider_probes, "provider_probes", ProviderProbeDTO),
        )
        for name in ("formula_id", "transport"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_none=True)
            )
        object.__setattr__(self, "transform_ids", _str_tuple(self.transform_ids, "transform_ids"))
        object.__setattr__(
            self, "step_transports", _str_tuple(self.step_transports, "step_transports")
        )
        resources = []
        for entry in self.formula_resources:
            parts = _str_tuple(entry, "formula_resources entry")
            if len(parts) != 3:
                raise TypeError(
                    "formula_resources must contain (name, resource ID, digest) entries"
                )
            resources.append(parts)
        object.__setattr__(self, "formula_resources", tuple(resources))
        for name in (
            "total_resource_hashes",
            "total_adapter_ids",
            "total_diagnostics",
            "total_formula_resources",
        ):
            object.__setattr__(self, name, _require_int(getattr(self, name), name))
        for name in (
            "resource_hashes_truncated",
            "adapter_ids_truncated",
            "diagnostics_truncated",
            "diagnostic_text_truncated",
            "formula_resources_truncated",
        ):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class ResultDTO:
    """A complete or partial plan-run outcome without native payloads.

    ``validity`` is the tri-state ``valid``/``invalid``/``not_evaluated``
    spelling and is never coerced to a boolean. ``partial`` marks a result
    retained from an operational failure. ``native_report_total`` and
    ``view_total`` count native payloads excluded from the inline DTO.
    """

    validity: str
    partial: bool = False
    original_format: FormatDTO | None = None
    final_format: FormatDTO | None = None
    original_source: SourceDTO | None = None
    final_source: SourceDTO | None = None
    execution_order: tuple[str, ...] = ()
    total_execution_order: int = 0
    execution_order_truncated: bool = False
    actions: tuple[ActionDTO, ...] = ()
    total_actions: int = 0
    actions_truncated: bool = False
    report: ValidationReportDTO | None = None
    bindings: tuple[BindingDTO, ...] = ()
    total_bindings: int = 0
    bindings_truncated: bool = False
    outputs: tuple[OutputArtifactDTO, ...] = ()
    total_outputs: int = 0
    outputs_truncated: bool = False
    native_report_total: int = 0
    view_total: int = 0
    provenance: RunProvenanceDTO | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "validity", _identity_text(self.validity, "validity"))
        object.__setattr__(self, "partial", _require_bool(self.partial, "partial"))
        object.__setattr__(
            self,
            "original_format",
            _optional_nested(self.original_format, "original_format", FormatDTO),
        )
        object.__setattr__(
            self, "final_format", _optional_nested(self.final_format, "final_format", FormatDTO)
        )
        object.__setattr__(
            self,
            "original_source",
            _optional_nested(self.original_source, "original_source", SourceDTO),
        )
        object.__setattr__(
            self, "final_source", _optional_nested(self.final_source, "final_source", SourceDTO)
        )
        object.__setattr__(
            self, "execution_order", _str_tuple(self.execution_order, "execution_order")
        )
        object.__setattr__(self, "actions", _nested_tuple(self.actions, "actions", ActionDTO))
        object.__setattr__(
            self, "report", _optional_nested(self.report, "report", ValidationReportDTO)
        )
        object.__setattr__(self, "bindings", _nested_tuple(self.bindings, "bindings", BindingDTO))
        object.__setattr__(
            self, "outputs", _nested_tuple(self.outputs, "outputs", OutputArtifactDTO)
        )
        object.__setattr__(
            self, "provenance", _optional_nested(self.provenance, "provenance", RunProvenanceDTO)
        )
        for name in (
            "total_execution_order",
            "total_actions",
            "total_bindings",
            "total_outputs",
            "native_report_total",
            "view_total",
        ):
            object.__setattr__(self, name, _require_int(getattr(self, name), name))
        for name in (
            "execution_order_truncated",
            "actions_truncated",
            "bindings_truncated",
            "outputs_truncated",
        ):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class AssociationProvenanceDTO:
    """Resolution evidence for one resolved validation."""

    occurrences: tuple[AssociationDTO, ...] = ()
    total_occurrences: int = 0
    occurrences_truncated: bool = False
    final_uri: str | None = None
    content_sha256: str | None = None
    media_type: str | None = None
    root_element: str | None = None
    catalogs: tuple[str, ...] = ()
    record_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "occurrences", _nested_tuple(self.occurrences, "occurrences", AssociationDTO)
        )
        object.__setattr__(
            self, "total_occurrences", _require_int(self.total_occurrences, "total_occurrences")
        )
        object.__setattr__(
            self,
            "occurrences_truncated",
            _require_bool(self.occurrences_truncated, "occurrences_truncated"),
        )
        for name in ("final_uri", "content_sha256", "media_type", "root_element", "record_id"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "catalogs", _str_tuple(self.catalogs, "catalogs"))


@dataclass(frozen=True, slots=True)
class StylesheetProvenanceDTO:
    """Resolution evidence for one stylesheet candidate."""

    occurrence: AssociationDTO
    final_uri: str | None = None
    content_sha256: str | None = None
    media_type: str | None = None
    root_element: str | None = None
    catalogs: tuple[str, ...] = ()
    record_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "occurrence", _nested(self.occurrence, "occurrence", AssociationDTO)
        )
        for name in ("final_uri", "content_sha256", "media_type", "root_element", "record_id"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "catalogs", _str_tuple(self.catalogs, "catalogs"))


@dataclass(frozen=True, slots=True)
class ResolvedValidationDTO:
    """One deduplicated resolved validation request."""

    id: str
    language: str
    href: str
    resolved_uri: str
    namespace: str | None = None
    phase: str | None = None
    options: tuple[tuple[str, str], ...] = ()
    provenance: AssociationProvenanceDTO | None = None

    def __post_init__(self) -> None:
        for name in ("id", "language", "href", "resolved_uri"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_empty=True)
            )
        for name in ("namespace", "phase"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(self, "options", _pairs_tuple(self.options, "options"))
        object.__setattr__(
            self,
            "provenance",
            _optional_nested(self.provenance, "provenance", AssociationProvenanceDTO),
        )


@dataclass(frozen=True, slots=True)
class ResolvedStylesheetDTO:
    """One resolved stylesheet candidate with its provenance."""

    id: str
    association: AssociationDTO
    resolved_uri: str
    enabled: bool
    supported: bool
    content_sha256: str | None = None
    unsupported_reason: str | None = None
    provenance: StylesheetProvenanceDTO | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _identity_text(self.id, "id"))
        object.__setattr__(
            self, "association", _nested(self.association, "association", AssociationDTO)
        )
        object.__setattr__(
            self,
            "resolved_uri",
            _identity_text(self.resolved_uri, "resolved_uri", allow_empty=True),
        )
        for name in ("enabled", "supported"):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))
        for name in ("content_sha256", "unsupported_reason"):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        object.__setattr__(
            self,
            "provenance",
            _optional_nested(self.provenance, "provenance", StylesheetProvenanceDTO),
        )


@dataclass(frozen=True, slots=True)
class ResolvedCatalogDTO:
    """One loaded document catalog with its resolution evidence."""

    association: AssociationDTO
    resolved_uri: str
    final_uri: str
    content_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "association", _nested(self.association, "association", AssociationDTO)
        )
        for name in ("resolved_uri", "final_uri", "content_sha256"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_empty=True)
            )


@dataclass(frozen=True, slots=True)
class PartialAssociationsDTO:
    """The partially resolved associations retained by a failure."""

    enabled: bool
    validations: tuple[ResolvedValidationDTO, ...] = ()
    total_validations: int = 0
    validations_truncated: bool = False
    stylesheets: tuple[ResolvedStylesheetDTO, ...] = ()
    total_stylesheets: int = 0
    stylesheets_truncated: bool = False
    catalogs: tuple[ResolvedCatalogDTO, ...] = ()
    total_catalogs: int = 0
    catalogs_truncated: bool = False
    document_catalogs: tuple[str, ...] = ()
    mapped_catalogs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", _require_bool(self.enabled, "enabled"))
        object.__setattr__(
            self,
            "validations",
            _nested_tuple(self.validations, "validations", ResolvedValidationDTO),
        )
        object.__setattr__(
            self,
            "stylesheets",
            _nested_tuple(self.stylesheets, "stylesheets", ResolvedStylesheetDTO),
        )
        object.__setattr__(
            self, "catalogs", _nested_tuple(self.catalogs, "catalogs", ResolvedCatalogDTO)
        )
        for name in ("document_catalogs", "mapped_catalogs"):
            object.__setattr__(self, name, _str_tuple(getattr(self, name), name))
        for name in ("total_validations", "total_stylesheets", "total_catalogs"):
            object.__setattr__(self, name, _require_int(getattr(self, name), name))
        for name in ("validations_truncated", "stylesheets_truncated", "catalogs_truncated"):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))


@dataclass(frozen=True, slots=True)
class ErrorDTO:
    """One failure with a stable code, exit mapping, and evidence.

    ``code`` is the shared surface code (or the specific association code
    for association failures); ``detail_code`` retains the specific source
    code when they differ. ``exit_code`` carries the CLI exit mapping
    (1 invalid, 2 ambiguous selection, 3 operational); ``operational`` is
    true exactly for exit 3. ``partial_result`` retains a partial run
    outcome, and the association fields retain resolution evidence.
    ``expected``/``actual`` retain selection cardinality evidence.
    ``cause`` chains to the underlying failure, bounded in depth.
    """

    code: str
    detail_code: str | None = None
    message: str = ""
    message_truncated: bool = False
    exit_code: int = 3
    operational: bool = True
    error_type: str = ""
    remediation: RemediationDTO | None = None
    adapter_id: str | None = None
    capabilities: tuple[str, ...] = ()
    cause: ErrorDTO | None = None
    action_id: str | None = None
    partial_result: ResultDTO | None = None
    report: AssociationReportDTO | None = None
    partial: PartialAssociationsDTO | None = None
    association: AssociationDTO | None = None
    location: IssueLocationDTO | None = None
    budget: str | None = None
    configured: int | None = None
    observed: int | None = None
    target: str | None = None
    ordinal: int | None = None
    reason: str | None = None
    expression: str | None = None
    expression_truncated: bool = False
    pointer: str | None = None
    path: tuple[str | int, ...] = ()
    native_handle: str | None = None
    expected: str | None = None
    actual: int | None = None

    def __post_init__(self) -> None:
        for name in ("code", "error_type"):
            object.__setattr__(
                self, name, _identity_text(getattr(self, name), name, allow_empty=True)
            )
        for name in (
            "detail_code",
            "adapter_id",
            "action_id",
            "budget",
            "target",
            "reason",
            "pointer",
            "native_handle",
            "expected",
        ):
            object.__setattr__(
                self,
                name,
                _identity_text(getattr(self, name), name, allow_none=True, allow_empty=True),
            )
        for name in ("message", "expression"):
            object.__setattr__(
                self,
                name,
                _identity_text(
                    getattr(self, name), name, allow_none=name == "expression", allow_empty=True
                ),
            )
        object.__setattr__(self, "exit_code", _require_int(self.exit_code, "exit_code"))
        for name in ("configured", "observed", "ordinal", "actual"):
            object.__setattr__(self, name, _optional_int(getattr(self, name), name))
        for name in ("message_truncated", "operational", "expression_truncated"):
            object.__setattr__(self, name, _require_bool(getattr(self, name), name))
        object.__setattr__(self, "capabilities", _str_tuple(self.capabilities, "capabilities"))
        object.__setattr__(
            self, "remediation", _optional_nested(self.remediation, "remediation", RemediationDTO)
        )
        object.__setattr__(self, "cause", _optional_nested(self.cause, "cause", ErrorDTO))
        object.__setattr__(
            self,
            "partial_result",
            _optional_nested(self.partial_result, "partial_result", ResultDTO),
        )
        object.__setattr__(
            self, "report", _optional_nested(self.report, "report", AssociationReportDTO)
        )
        object.__setattr__(
            self, "partial", _optional_nested(self.partial, "partial", PartialAssociationsDTO)
        )
        object.__setattr__(
            self, "association", _optional_nested(self.association, "association", AssociationDTO)
        )
        object.__setattr__(
            self, "location", _optional_nested(self.location, "location", IssueLocationDTO)
        )
        entries: list[str | int] = []
        for entry in self.path:
            if isinstance(entry, str):
                entries.append(str.__str__(entry))
            else:
                entries.append(_require_int(entry, "path"))
        object.__setattr__(self, "path", tuple(entries))


def _format_dto(format_ref: FormatRef) -> FormatDTO:
    return FormatDTO(
        format_ref.media_type,
        profile=format_ref.profile,
        version=format_ref.version,
        packaging=format_ref.packaging,
        catalog_id=format_ref.catalog_id,
        representation=format_ref.representation,
    )


def _source_dto(source: SourceRef) -> SourceDTO:
    return SourceDTO(source.source_id, base_uri=source.base_uri, sha256=source.sha256)


def _remediation_dto(remediation: Remediation | None) -> RemediationDTO | None:
    if remediation is None:
        return None
    return RemediationDTO(
        remediation.summary,
        adapter_id=remediation.adapter_id,
        capabilities=tuple(remediation.capabilities),
        configuration_keys=tuple(remediation.configuration_keys),
        documentation_links=tuple(remediation.documentation_links),
        alternatives=tuple(remediation.alternatives),
    )


def _probe_dto(probe: ProviderProbe) -> ProviderProbeDTO:
    return ProviderProbeDTO(
        str(probe.provider_id),
        available=probe.available,
        capabilities=tuple(sorted(probe.capabilities)),
        observed_name=probe.observed_name,
        observed_version=probe.observed_version,
        details=tuple(probe.details.items()),
        remediation=_remediation_dto(probe.remediation),
    )


def _span_dto(span: SourceTextSpan | None) -> SourceSpanDTO | None:
    if span is None:
        return None
    return SourceSpanDTO(
        span.start, span.end, span.line, span.column, span.end_line, span.end_column
    )


def _location_dto(location: IssueLocation | None) -> IssueLocationDTO | None:
    if location is None:
        return None
    data_location = location if isinstance(location, DataLocation) else None
    return IssueLocationDTO(
        source=location.source,
        path=tuple(PathStepDTO(step.name, step.index) for step in location.path),
        attribute=location.attribute,
        span=_span_dto(location.span),
        pointer=None if data_location is None else data_location.pointer,
        schema_pointer=None if data_location is None else data_location.schema_pointer,
    )


def _pseudo_dto(attribute: object) -> PseudoAttributeDTO:
    return PseudoAttributeDTO(
        attribute.name,  # type: ignore[attr-defined]
        attribute.value,  # type: ignore[attr-defined]
        attribute.name_offset,  # type: ignore[attr-defined]
        attribute.value_offset,  # type: ignore[attr-defined]
        attribute.end_offset,  # type: ignore[attr-defined]
    )


def _association_dto(association: object) -> AssociationDTO:
    if isinstance(association, CatalogAssociation):
        return AssociationDTO(
            "catalog",
            ordinal=association.ordinal,
            catalog=association.catalog,
            ordering_valid=association.ordering_valid,
            base_uri=association.base_uri,
            content=association.content,
            pseudo_attributes=tuple(
                _pseudo_dto(attribute) for attribute in association.pseudo_attributes.values
            ),
            source_location=_location_dto(association.source_location),
        )
    if isinstance(association, XmlModelAssociation):
        return AssociationDTO(
            "xml-model",
            ordinal=association.ordinal,
            href=association.href,
            type=association.type,
            schematypens=association.schematypens,
            charset=association.charset,
            title=association.title,
            group=association.group,
            phase=association.phase,
            extensions=tuple(association.extensions.items()),
            selected=association.selected,
            supported=association.supported,
            content=association.content,
            pseudo_attributes=tuple(
                _pseudo_dto(attribute) for attribute in association.pseudo_attributes.values
            ),
            source_location=_location_dto(association.source_location),
        )
    if isinstance(association, StylesheetAssociation):
        return AssociationDTO(
            "xml-stylesheet",
            ordinal=association.ordinal,
            href=association.href,
            type=association.type,
            title=association.title,
            media=association.media,
            charset=association.charset,
            alternate=association.alternate,
            supported=association.supported,
            content=association.content,
            pseudo_attributes=tuple(
                _pseudo_dto(attribute) for attribute in association.pseudo_attributes.values
            ),
            source_location=_location_dto(association.source_location),
        )
    if isinstance(association, XsdAssociation):
        return AssociationDTO(
            "xsd",
            ordinal=association.ordinal,
            href=association.href,
            namespace=association.namespace,
            source=association.source,
            base_uri=association.base_uri,
            source_location=_location_dto(association.source_location),
        )
    raise TypeError(f"unsupported association type {type(association).__name__}")


def _issue_dto(issue: AssociationIssue) -> AssociationIssueDTO:
    return AssociationIssueDTO(
        issue.code,
        issue.message,
        target=issue.target,
        ordinal=issue.ordinal,
        location=_location_dto(issue.location),
        excerpt=issue.excerpt,
        severity=issue.severity,
    )


def _decision_dto(decision: GroupDecision) -> GroupDecisionDTO:
    return GroupDecisionDTO(decision.ordinal, decision.selected, decision.reason)


def _report_dto(report: AssociationReport, limits: SurfaceLimits) -> AssociationReportDTO:
    associations, total_associations, associations_truncated_flag = _bounded_dtos(
        tuple(report.associations), limits.max_associations, _association_dto
    )
    issues, total_issues_count, issues_truncated_flag = _bounded_dtos(
        tuple(report.issues), limits.max_issues, _issue_dto
    )
    decisions, total_decisions_count, decisions_truncated_flag = _bounded_dtos(
        tuple(report.decisions), limits.max_associations, _decision_dto
    )
    return AssociationReportDTO(
        source=report.source,
        group=report.group,
        associations=associations,  # type: ignore[arg-type]
        total_associations=total_associations,
        associations_truncated=associations_truncated_flag,
        issues=issues,  # type: ignore[arg-type]
        total_issues=total_issues_count,
        issues_truncated=issues_truncated_flag,
        decisions=decisions,  # type: ignore[arg-type]
        total_decisions=total_decisions_count,
        decisions_truncated=decisions_truncated_flag,
    )


def _evidence_dto(evidence: DetectionEvidence) -> DetectionEvidenceDTO:
    return DetectionEvidenceDTO(evidence.code, evidence.value, evidence.weight, evidence.origin)


def _candidate_dto(candidate: FormatCandidate, limits: SurfaceLimits) -> FormatCandidateDTO:
    evidence, total_evidence_count, evidence_truncated_flag = _bounded_dtos(
        tuple(candidate.evidence), limits.max_list_items, _evidence_dto
    )
    return FormatCandidateDTO(
        candidate.candidate_id,
        format=_format_dto(candidate.format),
        record_id=None if candidate.record_id is None else str(candidate.record_id),
        score=candidate.score,
        evidence=evidence,  # type: ignore[arg-type]
        total_evidence=total_evidence_count,
        evidence_truncated=evidence_truncated_flag,
    )


def _selection_dto(selection: FormatSelection, limits: SurfaceLimits) -> FormatSelectionDTO:
    return FormatSelectionDTO(
        _candidate_dto(selection.candidate, limits), explicit=selection.explicit
    )


def present_inspection(
    inspection: Inspection, limits: SurfaceLimits | None = None
) -> InspectionDTO:
    """Project an inspection into bounded format and association DTOs.

    :raises TypeError: ``inspection`` or ``limits`` has the wrong type.
    """
    bounded = _limits(limits)
    if type(inspection) is not Inspection:
        raise TypeError("inspection must be an Inspection")
    candidates, total_candidates_count, candidates_truncated_flag = _bounded_dtos(
        tuple(inspection.formats.candidates),
        bounded.max_candidates,
        lambda candidate: _candidate_dto(candidate, bounded),
    )
    pis, total_pis, pis_truncated_flag = _truncate(
        tuple(inspection.association_pis), bounded.max_associations
    )
    selected = inspection.formats.selected
    return InspectionDTO(
        source=_source_dto(inspection.source),
        candidates=candidates,  # type: ignore[arg-type]
        total_candidates=total_candidates_count,
        candidates_truncated=candidates_truncated_flag,
        ambiguous=inspection.formats.ambiguous,
        selected=None if selected is None else _selection_dto(selected, bounded),
        associations=_report_dto(inspection.associations, bounded),
        association_pis=pis,
        total_association_pis=total_pis,
        association_pis_truncated=pis_truncated_flag,
    )


def _step_dto(step: RouteStep) -> RouteStepDTO:
    return RouteStepDTO(
        str(step.transform_id),
        str(step.provider_id),
        input_format=_format_dto(step.input_format),
        output_format=_format_dto(step.output_format),
        capability=step.capability,
        fidelity=step.fidelity,
        loss=tuple(step.loss),
        cost=step.cost,
        required_bindings=tuple(step.required_bindings),
        required_views=tuple(step.required_views),
        requirement_ids=tuple(step.requirement_ids),
    )


def _route_dto(route: RouteCandidate) -> RouteDTO:
    return RouteDTO(
        route.id,
        status=route.status,
        plan_identity=route.plan.identity,
        plan_terminal=route.plan.terminal,
        steps=tuple(_step_dto(step) for step in route.steps),
        gates=tuple(route.gates),
        probes=tuple(_probe_dto(probe) for probe in route.probes),
        remediation=tuple(
            cast(RemediationDTO, _remediation_dto(item)) for item in route.remediation
        ),
        fidelity_rank=route.fidelity_rank,
        loss=tuple(route.loss),
        total_cost=route.total_cost,
        formula_id=route.formula_id,
        transport=route.transport,
        step_transports=tuple(route.step_transports),
        intermediate_formats=(
            ()
            if not route.steps
            else (
                _format_dto(route.steps[0].input_format),
                *(_format_dto(step.output_format) for step in route.steps),
            )
        ),
        eligibility=route.eligibility,
        structural_remediation=tuple(
            cast(RemediationDTO, _remediation_dto(item)) for item in route.structural_remediation
        ),
    )


def present_routes(routes: RouteSet, limits: SurfaceLimits | None = None) -> RoutesDTO:
    """Project a route set, preserving ranked source order.

    :raises TypeError: ``routes`` or ``limits`` has the wrong type.
    """
    bounded = _limits(limits)
    if type(routes) is not RouteSet:
        raise TypeError("routes must be a RouteSet")
    available_inline, _count, _flag = _bounded_dtos(
        tuple(routes.available), bounded.max_routes, _route_dto
    )
    blocked_inline, _count_blocked, _flag_blocked = _bounded_dtos(
        tuple(routes.blocked), bounded.max_routes, _route_dto
    )
    total_available = len(routes.available) + routes.omitted_available
    total_blocked_count = len(routes.blocked) + routes.omitted_blocked
    return RoutesDTO(
        available=available_inline,  # type: ignore[arg-type]
        total_available=total_available,
        available_truncated=len(available_inline) < total_available,
        blocked=blocked_inline,  # type: ignore[arg-type]
        total_blocked=total_blocked_count,
        blocked_truncated=len(blocked_inline) < total_blocked_count,
        omitted_available=total_available - len(available_inline),
        omitted_blocked=total_blocked_count - len(blocked_inline),
    )


def _component_identity(component: object) -> tuple[object, object]:
    return getattr(component, "adapter_id", None), getattr(component, "config_digest", None)


def _node_dto(node: object) -> PlanNodeDTO:
    if isinstance(node, SelectNode):
        adapter_id, config_digest = _component_identity(node.selector)
        return PlanNodeDTO(
            node.id,
            node.kind,
            source=node.source,
            adapter_id=adapter_id,  # type: ignore[arg-type]
            config_digest=config_digest,  # type: ignore[arg-type]
        )
    if isinstance(node, TransformNode):
        adapter_id, config_digest = _component_identity(node.adapter)
        return PlanNodeDTO(
            node.id,
            node.kind,
            source=node.source,
            adapter_id=adapter_id,  # type: ignore[arg-type]
            config_digest=config_digest,  # type: ignore[arg-type]
            gates=tuple(node.gates),
            bindings=tuple(node.bindings),
            views=tuple(node.views),
        )
    if isinstance(node, SinkNode):
        adapter_id, config_digest = _component_identity(node.adapter)
        return PlanNodeDTO(
            node.id,
            node.kind,
            source=node.source,
            adapter_id=adapter_id,  # type: ignore[arg-type]
            config_digest=config_digest,  # type: ignore[arg-type]
            destination=node.destination,
        )
    if isinstance(node, (ImportNode, ValidateNode, BindNode)):
        adapter_id, config_digest = _component_identity(node.adapter)
        return PlanNodeDTO(
            node.id,
            node.kind,
            source=node.source,
            adapter_id=adapter_id,  # type: ignore[arg-type]
            config_digest=config_digest,  # type: ignore[arg-type]
        )
    if isinstance(node, GateNode):
        return PlanNodeDTO(node.id, node.kind, action=node.action)
    if isinstance(node, GroupNode):
        return PlanNodeDTO(node.id, node.kind, mode=node.mode.value, children=tuple(node.children))
    if isinstance(node, CapabilityFallbackNode):
        return PlanNodeDTO(
            node.id,
            node.kind,
            alternatives=tuple(node.alternatives),
            codes=tuple(node.codes),
            capabilities=tuple(node.capabilities),
        )
    raise TypeError(f"unsupported plan node type {type(node).__name__}")


def present_plan(plan: ProcessingPlan, limits: SurfaceLimits | None = None) -> PlanDTO:
    """Project a processing plan graph without adapter or selector objects.

    :raises TypeError: ``plan`` or ``limits`` has the wrong type.
    """
    bounded = _limits(limits)
    if type(plan) is not ProcessingPlan:
        raise TypeError("plan must be a ProcessingPlan")
    nodes, total_nodes_count, truncated_flag = _bounded_dtos(
        tuple(plan.nodes.values()), bounded.max_plan_nodes, _node_dto
    )
    return PlanDTO(
        plan.identity,
        terminal=plan.terminal,
        nodes=nodes,  # type: ignore[arg-type]
        total_nodes=total_nodes_count,
        truncated=truncated_flag,
    )


def _validation_location_dto(location: ValidationLocation) -> ValidationLocationDTO:
    return ValidationLocationDTO(
        node_id=location.node_id,
        path=(
            None
            if location.path is None
            else tuple(PathStepDTO(step.name, step.index) for step in location.path)
        ),
        pointer=location.pointer,
        native_present=location.native is not None,
    )


def _rule_location_dto(location: IssueLocation) -> RuleLocationDTO:
    data = location if isinstance(location, DataLocation) else None
    return RuleLocationDTO(
        path=tuple(PathStepDTO(step.name, step.index) for step in location.path)
        if data is None
        else None,
        pointer=None if data is None else data.pointer,
        native_present=True,
        source=location.source,
        attribute=location.attribute,
        span=_span_dto(location.span),
        document_index=location.document_index if isinstance(location, NativeLocation) else None,
    )


def _validation_issue_dto(issue: ValidationIssue, limits: SurfaceLimits) -> ValidationIssueDTO:
    message, truncated_flag = _bounded_text(issue.message, limits, "message")
    rule = issue.native
    if isinstance(rule, NativeValidationIssue) and rule.phase == "extension":
        return RuleDiagnosticDTO(
            issue.code,
            str(message),
            message_truncated=truncated_flag,
            location=None if rule.location is None else _rule_location_dto(rule.location),
            native_present=True,
            severity=rule.severity.value,
            location_precision=rule.location_precision,
            related_locations=tuple(map(_rule_location_dto, rule.related_locations)),
            constraint=rule.constraint,
            details=rule.details,
        )
    return ValidationIssueDTO(
        issue.code,
        str(message),
        message_truncated=truncated_flag,
        location=_validation_location_dto(issue.location),
        native_present=issue.native is not None,
    )


def present_validation_report(
    report: ValidationReport, limits: SurfaceLimits = SurfaceLimits()
) -> ValidationReportDTO:
    """Present common diagnostics without retaining native document or report objects."""
    issues, total, truncated_flag = _bounded_dtos(
        tuple(report.issues), limits.max_issues, lambda issue: _validation_issue_dto(issue, limits)
    )
    return ValidationReportDTO(
        issues=issues,  # type: ignore[arg-type]
        total_issues=total,
        issues_truncated=truncated_flag,
    )


def _binding_dto(binding: object) -> BindingDTO:
    return BindingDTO(
        binding.name,  # type: ignore[attr-defined]
        binding.validity.value,  # type: ignore[attr-defined]
        binding.source_action,  # type: ignore[attr-defined]
        native_present=binding.value is not None,  # type: ignore[attr-defined]
        has_view=binding.validated_view is not None,  # type: ignore[attr-defined]
    )


def _safe_message(exc: BaseException) -> str:
    try:
        return str(exc)
    except Exception:
        return type(exc).__name__


def _action_dto(
    action: ActionResult, limits: SurfaceLimits, native_handle: str | None
) -> ActionDTO:
    reason, reason_truncated_flag = _bounded_text(action.reason, limits, "reason", allow_none=True)
    if action.cause is None:
        cause_type = None
        cause_code = None
        cause_message: str | None = None
        cause_truncated_flag = False
    else:
        cause_type = type(action.cause).__name__
        raw_code = getattr(action.cause, "code", None)
        cause_code = str.__str__(raw_code) if isinstance(raw_code, str) else None
        bounded_message, cause_truncated_flag = _bounded_text(
            _safe_message(action.cause), limits, "cause_message"
        )
        cause_message = bounded_message
    bindings_inline, total_bindings_count, bindings_truncated_flag = _bounded_dtos(
        tuple(action.bindings), limits.max_list_items, _binding_dto
    )
    return ActionDTO(
        action.node_id,
        status=str(action.status),
        validity=action.validity.value,
        reason=reason,
        reason_truncated=reason_truncated_flag,
        report=present_validation_report(action.report, limits),
        attempts=tuple(_attempt_dto(attempt) for attempt in action.attempts),
        bindings=bindings_inline,  # type: ignore[arg-type]
        total_bindings=total_bindings_count,
        bindings_truncated=bindings_truncated_flag,
        native_report_count=len(action.native_reports),
        view_count=len(action.views),
        occurrence_count=0 if action.occurrences is None else len(action.occurrences),
        cause_type=cause_type,
        cause_code=cause_code,
        cause_message=cause_message,
        cause_message_truncated=cause_truncated_flag,
        native_handle=native_handle,
    )


def _attempt_dto(attempt: object) -> FallbackAttemptDTO:
    return FallbackAttemptDTO(
        attempt.alternative_id,  # type: ignore[attr-defined]
        codes=tuple(attempt.codes),  # type: ignore[attr-defined]
    )


def _receipt_dto(receipt: object | None) -> SinkReceiptDTO | None:
    if receipt is None:
        return None
    return SinkReceiptDTO(
        receipt.sink_id,  # type: ignore[attr-defined]
        receipt.destination_key,  # type: ignore[attr-defined]
        path=receipt.path,  # type: ignore[attr-defined]
        bytes_written=receipt.bytes_written,  # type: ignore[attr-defined]
        media_type=receipt.media_type,  # type: ignore[attr-defined]
    )


def _output_dto(
    output: OutputArtifact, limits: SurfaceLimits, handle: str | None
) -> OutputArtifactDTO:
    reason, reason_truncated_flag = _bounded_text(output.reason, limits, "reason", allow_none=True)
    return OutputArtifactDTO(
        output.sink_id,
        destination_key=output.destination_key,
        status=str(output.status),
        reason=reason,
        reason_truncated=reason_truncated_flag,
        receipt=_receipt_dto(output.receipt),
        handle=handle,
    )


def _provenance_dto(provenance: RunProvenance, limits: SurfaceLimits) -> RunProvenanceDTO:
    resources, total_resources, resources_truncated = _truncate(
        provenance.formula_resources, limits.max_list_items
    )
    hashes_inline, total_hashes, hashes_truncated_flag = _truncate(
        tuple(provenance.resource_hashes), limits.max_list_items
    )
    adapter_inline, total_adapters, adapters_truncated_flag = _truncate(
        tuple(provenance.adapter_ids), limits.max_list_items
    )
    diagnostics_inline_raw, total_diagnostics_count, diagnostics_truncated_flag = _truncate(
        tuple(provenance.diagnostics), limits.max_diagnostics
    )
    diagnostics: list[str] = []
    diagnostic_text_truncated = False
    for diagnostic in diagnostics_inline_raw:
        text, was_truncated = _bounded_text(diagnostic, limits, "diagnostics")
        if was_truncated:
            diagnostic_text_truncated = True
        diagnostics.append(str(text))
    return RunProvenanceDTO(
        provenance.plan_identity,
        resource_hashes=hashes_inline,
        total_resource_hashes=total_hashes,
        resource_hashes_truncated=hashes_truncated_flag,
        adapter_ids=adapter_inline,
        total_adapter_ids=total_adapters,
        adapter_ids_truncated=adapters_truncated_flag,
        diagnostics=tuple(diagnostics),
        total_diagnostics=total_diagnostics_count,
        diagnostics_truncated=diagnostics_truncated_flag,
        diagnostic_text_truncated=diagnostic_text_truncated,
        route_id=provenance.route_id,
        intermediate_formats=tuple(_format_dto(item) for item in provenance.intermediate_formats),
        provider_probes=tuple(_probe_dto(item) for item in provenance.provider_probes),
        formula_id=provenance.formula_id,
        transform_ids=provenance.transform_ids,
        formula_resources=resources,
        total_formula_resources=total_resources,
        formula_resources_truncated=resources_truncated,
        transport=provenance.transport,
        step_transports=provenance.step_transports,
    )


def _result_dto(
    result: PipelineResult,
    limits: SurfaceLimits,
    *,
    artifact_handles: Mapping[str, str],
    native_handles: Mapping[str, str],
    partial: bool,
) -> ResultDTO:
    inline_actions, total_actions_count, actions_flag = _truncate(
        tuple(result.actions.values()), limits.max_actions
    )
    actions = tuple(
        _action_dto(action, limits, native_handles.get(action.node_id)) for action in inline_actions
    )
    order_inline, total_order, order_truncated_flag = _truncate(
        tuple(result.execution_order), limits.max_actions
    )
    bindings_inline, total_bindings_count, bindings_flag = _bounded_dtos(
        tuple(result.bindings.values()), limits.max_list_items, _binding_dto
    )
    outputs_inline_source, total_outputs_count, outputs_flag = _truncate(
        tuple(result.outputs.values()), limits.max_list_items
    )
    outputs = tuple(
        _output_dto(output, limits, artifact_handles.get(output.sink_id))
        for output in outputs_inline_source
    )
    return ResultDTO(
        validity=result.validity.value,
        partial=partial,
        original_format=_format_dto(result.original_document.format),
        final_format=_format_dto(result.final_document.format),
        original_source=_source_dto(result.original_document.provenance.source),
        final_source=_source_dto(result.final_document.provenance.source),
        execution_order=order_inline,
        total_execution_order=total_order,
        execution_order_truncated=order_truncated_flag,
        actions=actions,
        total_actions=total_actions_count,
        actions_truncated=actions_flag,
        report=present_validation_report(result.report, limits),
        bindings=bindings_inline,  # type: ignore[arg-type]
        total_bindings=total_bindings_count,
        bindings_truncated=bindings_flag,
        outputs=outputs,
        total_outputs=total_outputs_count,
        outputs_truncated=outputs_flag,
        native_report_total=sum(len(item.native_reports) for item in result.actions.values()),
        view_total=sum(len(item.views) for item in result.actions.values()),
        provenance=_provenance_dto(result.provenance, limits),
    )


def present_result(
    result: PipelineResult,
    limits: SurfaceLimits | None = None,
    *,
    artifact_handles: Mapping[str, str] | None = None,
    native_handles: Mapping[str, str] | None = None,
    partial: bool = False,
) -> ResultDTO:
    """Project a run result without native bindings, reports, or views.

    ``artifact_handles`` maps sink IDs to caller-held artifact references;
    ``native_handles`` maps action IDs to caller-held native-payload
    references. Unknown handle keys are ignored.

    :raises TypeError: ``result``, ``limits``, or a handle mapping has the
        wrong type.
    :raises ValueError: A handle key or value is empty.
    """
    bounded = _limits(limits)
    if type(result) is not PipelineResult:
        raise TypeError("result must be a PipelineResult")
    return _result_dto(
        result,
        bounded,
        artifact_handles=_handle_map(artifact_handles, "artifact_handles"),
        native_handles=_handle_map(native_handles, "native_handles"),
        partial=partial,
    )


def _association_provenance_dto(
    provenance: AssociationProvenance, limits: SurfaceLimits
) -> AssociationProvenanceDTO:
    occurrences, total_occurrences_count, occurrences_flag = _bounded_dtos(
        tuple(provenance.occurrences), limits.max_associations, _association_dto
    )
    return AssociationProvenanceDTO(
        occurrences=occurrences,  # type: ignore[arg-type]
        total_occurrences=total_occurrences_count,
        occurrences_truncated=occurrences_flag,
        final_uri=provenance.final_uri,
        content_sha256=provenance.content_sha256,
        media_type=provenance.media_type,
        root_element=provenance.root_element,
        catalogs=tuple(provenance.catalogs),
        record_id=provenance.record_id,
    )


def _resolved_validation_dto(
    validation: ResolvedValidation, limits: SurfaceLimits
) -> ResolvedValidationDTO:
    return ResolvedValidationDTO(
        validation.id,
        language=validation.language,
        href=validation.href,
        resolved_uri=validation.resolved_uri,
        namespace=validation.namespace,
        phase=validation.phase,
        options=tuple(validation.options.items()),
        provenance=_association_provenance_dto(validation.provenance, limits),
    )


def _stylesheet_provenance_dto(provenance: StylesheetProvenance) -> StylesheetProvenanceDTO:
    return StylesheetProvenanceDTO(
        _association_dto(provenance.occurrence),
        final_uri=provenance.final_uri,
        content_sha256=provenance.content_sha256,
        media_type=provenance.media_type,
        root_element=provenance.root_element,
        catalogs=tuple(provenance.catalogs),
        record_id=provenance.record_id,
    )


def _resolved_stylesheet_dto(candidate: ResolvedStylesheetAssociation) -> ResolvedStylesheetDTO:
    return ResolvedStylesheetDTO(
        candidate.id,
        association=_association_dto(candidate.association),
        resolved_uri=candidate.resolved_uri,
        enabled=candidate.enabled,
        supported=candidate.supported,
        content_sha256=candidate.content_sha256,
        unsupported_reason=candidate.unsupported_reason,
        provenance=_stylesheet_provenance_dto(candidate.provenance),
    )


def _resolved_catalog_dto(catalog: ResolvedCatalogAssociation) -> ResolvedCatalogDTO:
    return ResolvedCatalogDTO(
        _association_dto(catalog.association),
        resolved_uri=catalog.resolved_uri,
        final_uri=catalog.final_uri,
        content_sha256=catalog.content_sha256,
    )


def _partial_dto(partial: ResolvedAssociations, limits: SurfaceLimits) -> PartialAssociationsDTO:
    validations, total_validations_count, validations_flag = _bounded_dtos(
        tuple(partial.validations),
        limits.max_associations,
        lambda item: _resolved_validation_dto(item, limits),
    )
    stylesheets, total_stylesheets_count, stylesheets_flag = _bounded_dtos(
        tuple(partial.stylesheets), limits.max_associations, _resolved_stylesheet_dto
    )
    catalogs, total_catalogs_count, catalogs_flag = _bounded_dtos(
        tuple(partial.catalogs), limits.max_list_items, _resolved_catalog_dto
    )
    return PartialAssociationsDTO(
        enabled=partial.provenance.enabled,
        validations=validations,  # type: ignore[arg-type]
        total_validations=total_validations_count,
        validations_truncated=validations_flag,
        stylesheets=stylesheets,  # type: ignore[arg-type]
        total_stylesheets=total_stylesheets_count,
        stylesheets_truncated=stylesheets_flag,
        catalogs=catalogs,  # type: ignore[arg-type]
        total_catalogs=total_catalogs_count,
        catalogs_truncated=catalogs_flag,
        document_catalogs=tuple(partial.provenance.document_catalogs),
        mapped_catalogs=tuple(partial.provenance.mapped_catalogs),
    )


def _remediation_of(exc: BaseException) -> RemediationDTO | None:
    raw = getattr(exc, "remediation", None)
    return _remediation_dto(raw) if type(raw) is Remediation else None


def _pointer_of(exc: BaseException) -> str | None:
    raw = getattr(exc, "pointer", None)
    return str.__str__(raw) if isinstance(raw, str) else None


def _path_of(exc: BaseException) -> tuple[str | int, ...]:
    raw = getattr(exc, "path", ())
    if not isinstance(raw, tuple):
        return ()
    entries: list[str | int] = []
    for entry in raw:
        if isinstance(entry, str):
            entries.append(str.__str__(entry))
        elif type(entry) is int:
            entries.append(entry)
        else:
            return ()
    return tuple(entries)


def _cause_of(exc: BaseException) -> BaseException | None:
    raw = getattr(exc, "cause", None)
    if isinstance(raw, BaseException):
        return raw
    cause = exc.__cause__
    return cause if isinstance(cause, BaseException) else None


def _error_dto(
    exc: BaseException,
    limits: SurfaceLimits,
    *,
    native_handle: str | None,
    depth: int,
) -> ErrorDTO:
    code = "operational-error"
    detail_code: str | None = None
    exit_code = 3
    budget: str | None = None
    configured: int | None = None
    observed: int | None = None
    target: str | None = None
    ordinal: int | None = None
    adapter_id: str | None = None
    capabilities: tuple[str, ...] = ()
    expected_value: str | None = None
    actual_value: int | None = None
    if isinstance(exc, AssociationResolutionError):
        code = exc.code
        detail_code = exc.code
    elif isinstance(exc, AssociationLimitError):
        code = "association-limit"
        budget = exc.budget
        configured = exc.configured
        observed = exc.observed
        target = exc.target
        ordinal = exc.ordinal
    elif isinstance(exc, CapabilityUnavailable):
        code = "capability-unavailable"
        detail_code = exc.code
        adapter_id = exc.adapter_id
        capabilities = tuple(exc.capabilities)
    elif isinstance(exc, RoutePlanningError):
        code = exc.code
        detail_code = exc.code
        exit_code = _EXIT_BY_CODE.get(exc.code, 3)
    elif isinstance(exc, DestinationError):
        detail_code = "destination-error"
    elif isinstance(exc, PipelineExecutionError):
        detail_code = "pipeline-execution-error"
    elif isinstance(exc, PlanDefinitionError):
        code = "plan-invalid"
        detail_code = "plan-definition-error"
    elif isinstance(exc, CatalogLockError):
        code = "lock-stale"
        detail_code = "catalog-lock-error"
    elif isinstance(exc, ResourceVerificationError):
        code = "resource-changed"
        detail_code = "resource-verification-error"
    elif isinstance(exc, ResourceUnavailable):
        code = "resource-denied"
        detail_code = "resource-unavailable"
    elif isinstance(exc, ResourceLimitError):
        code = "output-limit"
        detail_code = "resource-limit"
    elif isinstance(exc, AdapterExecutionError):
        detail_code = exc.reason
        adapter_id = exc.adapter_id
    elif isinstance(exc, SelectionError):
        detail_code = exc.reason
        expected_value = exc.expected
        actual_value = exc.actual
    elif isinstance(exc, ValidationError):
        code = "invalid"
        exit_code = 1
    elif isinstance(exc, CatalogError):
        detail_code = type(exc).__name__
    else:
        raw_code = getattr(exc, "code", None)
        if isinstance(raw_code, str) and raw_code:
            code = str.__str__(raw_code)
            detail_code = code
            exit_code = _EXIT_BY_CODE.get(code, 3)

    report_dto = None
    partial_dto = None
    association_dto = None
    location_dto = None
    if isinstance(exc, AssociationResolutionError):
        report_dto = _report_dto(exc.report, limits) if exc.report is not None else None
        partial_dto = _partial_dto(exc.partial, limits) if exc.partial is not None else None
        association_dto = _association_dto(exc.association) if exc.association is not None else None
        location_dto = _location_dto(exc.location) if exc.location is not None else None

    partial_result_dto = None
    if isinstance(exc, PipelineExecutionError):
        partial_result_dto = _result_dto(
            exc.partial_result,
            limits,
            artifact_handles={},
            native_handles={},
            partial=True,
        )

    cause_dto = None
    if depth < _MAX_CAUSE_DEPTH:
        cause_exc = _cause_of(exc)
        if cause_exc is not None:
            cause_dto = _error_dto(cause_exc, limits, native_handle=None, depth=depth + 1)

    message, message_truncated_flag = _bounded_text(_safe_message(exc), limits, "message")
    raw_reason = getattr(exc, "reason", None)
    reason_value = str.__str__(raw_reason) if isinstance(raw_reason, str) else None
    raw_expression = getattr(exc, "expression", None)
    if isinstance(raw_expression, str):
        expression_value, expression_truncated_flag = _bounded_text(
            raw_expression, limits, "expression"
        )
    else:
        expression_value, expression_truncated_flag = None, False
    raw_action = getattr(exc, "action_id", None)
    action_value = str.__str__(raw_action) if isinstance(raw_action, str) and raw_action else None
    return ErrorDTO(
        code=code,
        detail_code=detail_code,
        message=str(message),
        message_truncated=message_truncated_flag,
        exit_code=exit_code,
        operational=exit_code == 3,
        error_type=type(exc).__name__,
        remediation=_remediation_of(exc),
        adapter_id=adapter_id,
        capabilities=capabilities,
        cause=cause_dto,
        action_id=action_value,
        partial_result=partial_result_dto,
        report=report_dto,
        partial=partial_dto,
        association=association_dto,
        location=location_dto,
        budget=budget,
        configured=configured,
        observed=observed,
        target=target,
        ordinal=ordinal,
        reason=reason_value,
        expression=expression_value,
        expression_truncated=expression_truncated_flag,
        pointer=_pointer_of(exc),
        path=_path_of(exc),
        native_handle=native_handle,
        expected=expected_value,
        actual=actual_value,
    )


def present_error(
    error: BaseException,
    limits: SurfaceLimits | None = None,
    *,
    native_handle: str | None = None,
) -> ErrorDTO:
    """Map an exception to a stable bounded error DTO.

    Association resolution and limit failures keep their specific code,
    cause, locations, partial evidence, and remediation with exit code 3.
    ``native_handle`` is a caller-held addressable reference for native
    payload retained with the failure.

    :raises TypeError: ``error`` is not an exception, ``limits`` has the
        wrong type, or ``native_handle`` is not a string.
    :raises ValueError: ``native_handle`` is empty.
    """
    bounded = _limits(limits)
    if not isinstance(error, BaseException):
        raise TypeError("error must be an exception")
    handle = _identity_text(native_handle, "native_handle", allow_none=True)
    return _error_dto(error, bounded, native_handle=handle, depth=0)
