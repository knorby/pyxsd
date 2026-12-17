"""Policy-authorized resolution and exact deduplication of associations.

:class:`AssociationResolver` is the explicit enabled-resolution operation
for a discovery report.  It never runs implicitly: callers invoke
:meth:`AssociationResolver.resolve_enabled` for an enabled compilation, or
:meth:`AssociationResolver.resolve_unresolved` for the zero-I/O inspection
path used by ``OFF``/``INSPECT`` modes.  Resolution fetches schema and
stylesheet bytes through the effective resource policy, confirms each
schema language from explicit evidence plus actual media/root evidence,
and deduplicates only exact resolved action identities.  It does not
execute stylesheets, compile schemas, or compose hint modes; that is the
association compiler's job.

The constructor mirrors the NVDL schema loader: a D3 catalog or verified
store requires an explicit underlying resource policy, a pre-composed
:class:`~pyxsd.catalog.CatalogResourcePolicy` for the same catalog and
store is reused rather than wrapped twice, and every catalog or store
misconfiguration raises before any read.  Enabled resolution runs inside
``policy_compilation(effective, root_read=False)`` so a document-authored
hint can never become an application-selected root or reset closure
budgets, and every read uses ``purpose="schema-hint"`` with the caller's
remote-hint allowance preserved unchanged.

URI resolution order is caller/user OASIS catalogs first, then valid
document catalogs in processing-instruction order (only when the caller
separately enables them), then canonical base-URI resolution and policy
authorization.  Reading through a composed catalog policy verifies a
matching manifest resource (including cached bytes, which reauthorize
through the underlying policy before any byte is returned).  Every
occurrence of a resource is re-read through the effective policy within
one call (there is no resolver-level byte cache), so a policy revoked
mid-call re-denies later occurrences; the composed catalog policy's own
verified-byte caching keeps that cheap.  Document catalogs affect only
association resolution here, never authoritative profile resources.

The document base for relative hrefs comes from the caller's explicit
``base_uri`` when supplied.  :attr:`AssociationReport.source` is a
document identity (a source name or provenance id), not a URI, so it is
used as a base only as a fallback when no ``base_uri`` is given, and the
baseless placeholders (``""``, ``"<memory>"``, ``"memory"``) never serve
as a base.  Callers that know the document's real base — Task 6's
compiler must pass the document's XDM ``base_uri``/``document_uri`` —
should always supply it explicitly.

Deduplication uses the full resolved action identity ``(language,
resolved canonical resource identity, namespace, phase, canonical
options)``.  Identical associations discovered through different syntaxes
collapse into one validation retaining every source occurrence; different
namespaces, phases, languages, or engine options stay distinct even when
the underlying bytes are identical.

Root-evidence boundary: when the schema language is already explicit
(``schematypens``, or an XSD ``xsi:`` hint), a failure to parse the
fetched bytes for root evidence (for example a DOCTYPE the strict
parser refuses) degrades to "no root evidence" and never fails the
association.  When the language is undetermined and root evidence is
required, the same parse failure raises
``association-root-evidence-unavailable`` instead of guessing.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from pyxsd.associations.errors import AssociationResolutionError
from pyxsd.associations.model import (
    AssociationReport,
    CatalogAssociation,
    SchemaLanguage,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.associations.xml_model import (
    SCHEMA_LANGUAGE_NAMESPACES,
    MediaLanguageEvidence,
    media_language_evidence,
)
from pyxsd.catalog.errors import CatalogDefinitionError, CatalogError, ResourceUnavailable
from pyxsd.catalog.oasis import XmlCatalog, XmlCatalogResolver
from pyxsd.media_types import XML_MEDIA_TYPES, normalize_media_type
from pyxsd.namespaces import NamespaceContext, namespace_of, parse_with_namespaces
from pyxsd.pipeline.errors import Remediation
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    ResourcePolicyError,
    policy_compilation,
)
from pyxsd.resource_refs import require_local_reference, resolve_reference
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

if TYPE_CHECKING:
    from pyxsd.catalog import Catalog, VerifiedResourceStore

__all__ = [
    "AssociationProvenance",
    "AssociationResolutionProvenance",
    "AssociationResolver",
    "ResolvedAssociations",
    "ResolvedCatalogAssociation",
    "ResolvedStylesheetAssociation",
    "ResolvedValidation",
    "StylesheetProvenance",
]

#: Resource errors that enabled resolution turns into an operational
#: :class:`AssociationResolutionError` naming the failing association.
#: ``CatalogError`` covers the whole catalog plane (unfetched or
#: unverified manifest resources, unavailable offline resources, and catalog
#: definition or resolution errors such as unavailable or malformed catalog documents).
_READ_FAILURES = (
    ResourcePolicyError,
    CatalogError,
    OSError,
    KeyError,
    TypeError,
    ValueError,
)


def _failure_code(exc: BaseException) -> str:
    """Map a contained read/catalog failure to its operational code.

    Catalog-plane unavailability (an unfetched manifest record, a
    non-manifest remote resource under an offline policy, an
    unsupported catalog entry) is ``association-resource-unavailable``;
    policy denials and other read refusals stay
    ``association-resource-denied``.
    """
    if isinstance(exc, ResourceUnavailable):
        return "association-resource-unavailable"
    if isinstance(exc, CatalogError):
        return "association-resource-unavailable"
    return "association-resource-denied"


#: XML root namespaces that confirm a schema language from actual
#: content: the shared namespace table from ``xml_model`` (kept free of
#: engine-package imports; see :data:`~pyxsd.associations.xml_model.SCHEMA_LANGUAGE_NAMESPACES`).
_ROOT_LANGUAGES: Mapping[str, SchemaLanguage] = SCHEMA_LANGUAGE_NAMESPACES

#: The XSLT namespace whose ``stylesheet``/``transform`` roots confirm a
#: stylesheet candidate from actual content.
_XSLT_NAMESPACE = "http://www.w3.org/1999/XSL/Transform"
_XSLT_ROOTS = frozenset({"stylesheet", "transform"})

#: Advisory stylesheet media types that declare XSLT directly.
_XSLT_MEDIA_TYPES = frozenset({"text/xsl", "application/xslt+xml"})

#: The no-policy strict budget, matching the NVDL loader's local path.
_LOCAL_XML_LIMITS = XmlLimits(max_bytes=16 * 1024 * 1024, max_depth=256)

#: Report source names that carry no usable document base URI.
_BASELESS_SOURCES = frozenset({"", "<memory>", "memory"})

#: ``schematypens`` values identifying an XML schema language are exactly
#: the root-namespace table above.
_SCHEMATYPENS_LANGUAGES = _ROOT_LANGUAGES


@dataclass(frozen=True, slots=True)
class AssociationProvenance:
    """Resolution evidence retained for one resolved validation.

    ``occurrences`` holds every discovered association that collapsed into
    this validation, in report order.  ``final_uri`` is the canonical
    source identity returned by the policy (after any redirect),
    ``content_sha256`` digests the verified bytes, ``media_type`` is the
    actual catalog-record media type when one matched (else ``None``),
    ``root_element`` is the Clark name of the parsed XML root when the
    content parsed as XML, ``catalogs`` names the OASIS catalog documents
    that produced the mapping, and ``record_id`` identifies a matching
    manifest resource record.  When occurrences collapse, ``catalogs``
    is the union of every occurrence's mapping evidence in first-use
    order, while ``record_id``, ``media_type``, and ``root_element``
    are the first occurrence's evidence (later occurrences of the same
    resolved identity read the same canonical resource).
    """

    occurrences: tuple[XmlModelAssociation | XsdAssociation, ...] = ()
    final_uri: str | None = None
    content_sha256: str | None = None
    media_type: str | None = None
    root_element: str | None = None
    catalogs: tuple[str, ...] = ()
    record_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "occurrences", tuple(self.occurrences))
        object.__setattr__(self, "catalogs", tuple(self.catalogs))


@dataclass(frozen=True, slots=True)
class ResolvedValidation:
    """One deduplicated enabled validation request.

    ``id`` is the stable ``association-NNNN`` identity assigned in
    selected association order.  ``language`` is the confirmed schema
    language (enabled resolution always confirms one; the unresolved
    inspection path returns no validations).  ``href`` is the first
    occurrence's authored href and ``resolved_uri`` the canonical
    resolved URI (final policy identity with any fragment restored).
    ``namespace`` is the XSD target namespace for ``xml-model``
    occurrences, the pair namespace for ``schemaLocation`` hints and
    ``None`` for ``noNamespaceSchemaLocation`` hints (whose schema
    target namespace is evidence only), and ``None`` for other
    languages.  ``options`` are the canonical engine options
    (``xml-model`` extensions for PI occurrences).
    """

    id: str
    language: SchemaLanguage
    href: str
    resolved_uri: str
    namespace: str | None
    phase: str | None
    options: Mapping[str, str]
    provenance: AssociationProvenance

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", MappingProxyType(dict(self.options)))


@dataclass(frozen=True, slots=True)
class StylesheetProvenance:
    """Resolution evidence retained for one stylesheet candidate.

    ``occurrence`` is the discovered stylesheet association.  The
    remaining fields mirror :class:`AssociationProvenance` for the
    fetched bytes; they are all ``None``/empty when the candidate was
    never fetched (unsupported, fragment-only, or unresolved).
    """

    occurrence: StylesheetAssociation
    final_uri: str | None = None
    content_sha256: str | None = None
    media_type: str | None = None
    root_element: str | None = None
    catalogs: tuple[str, ...] = ()
    record_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "catalogs", tuple(self.catalogs))


@dataclass(frozen=True, slots=True)
class ResolvedStylesheetAssociation:
    """One resolved (or unresolved) stylesheet candidate.

    ``enabled`` is true only when the candidate was fetched and its
    actual root evidence confirmed XSLT.  ``supported`` follows the
    advisory-then-actual evidence outcome; unsupported and
    fragment-only candidates stay visible but disabled with an
    ``unsupported_reason``.  Unsupported candidates are never fetched;
    their ``resolved_uri`` is resolved lexically against the document
    base without retrieval, matching the inspection path.
    Resolution never executes the stylesheet.
    """

    id: str
    association: StylesheetAssociation
    resolved_uri: str
    enabled: bool
    supported: bool
    content_sha256: str | None
    unsupported_reason: str | None
    provenance: StylesheetProvenance


@dataclass(frozen=True, slots=True)
class ResolvedCatalogAssociation:
    """One loaded document catalog.

    ``resolved_uri`` is the catalog URI resolved against the containing
    document base (catalog PIs are not themselves catalog-resolved);
    ``final_uri`` is the policy's returned source identity and
    ``content_sha256`` digests the fetched catalog bytes.
    """

    association: CatalogAssociation
    resolved_uri: str
    final_uri: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class AssociationResolutionProvenance:
    """Resolution-wide evidence for one :class:`ResolvedAssociations`.

    ``enabled`` distinguishes enabled resolution from the zero-I/O
    unresolved path.  ``document_catalogs`` lists the document catalog
    URIs actually loaded, in PI order.  ``mapped_catalogs`` lists the
    OASIS catalog documents identified by locate provenance that
    contributed a mapping, in first-use order; a resolver exposing only
    ``resolve_uri``/``resolve_system`` contributes no document names.
    """

    enabled: bool = False
    document_catalogs: tuple[str, ...] = ()
    mapped_catalogs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "document_catalogs", tuple(self.document_catalogs))
        object.__setattr__(self, "mapped_catalogs", tuple(self.mapped_catalogs))


@dataclass(frozen=True, slots=True)
class ResolvedAssociations:
    """The result of resolving one discovery report.

    ``report`` is the original discovery report.  ``validations`` are the
    deduplicated validation requests in first-occurrence order,
    ``stylesheets`` the stylesheet candidates in report order, and
    ``catalogs`` the loaded document catalogs in PI order.  Sequences
    supplied for the collections are copied into tuples.
    """

    report: AssociationReport
    validations: tuple[ResolvedValidation, ...] = ()
    stylesheets: tuple[ResolvedStylesheetAssociation, ...] = ()
    catalogs: tuple[ResolvedCatalogAssociation, ...] = ()
    provenance: AssociationResolutionProvenance = field(
        default_factory=AssociationResolutionProvenance
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "validations", tuple(self.validations))
        object.__setattr__(self, "stylesheets", tuple(self.stylesheets))
        object.__setattr__(self, "catalogs", tuple(self.catalogs))

    @property
    def enabled(self) -> bool:
        """Whether this result came from enabled resolution."""
        return self.provenance.enabled


@dataclass(frozen=True, slots=True)
class _ReadEvidence:
    """Bytes-level evidence for one canonical resource read.

    ``parse_failed`` records that root-evidence parsing was attempted
    and failed (malformed XML or a parser-policy refusal); callers
    decide by language explicitness whether that degrades to no
    evidence or fails (see the module root-evidence boundary).
    """

    final_uri: str
    content_sha256: str
    record_id: str | None
    record_media: str | None
    catalogs: tuple[str, ...]
    root_element: str | None
    root_language: SchemaLanguage | None
    target_namespace: str | None
    parsed_ok: bool
    parse_failed: bool
    parse_error: BaseException | None


def _split_fragment(href: str) -> tuple[str, str]:
    """Split *href* into its URI portion and fragment (including ``#``)."""
    uri, separator, fragment = href.partition("#")
    return uri, separator + fragment


def _document_base(report: AssociationReport, base_uri: str | None = None) -> str | None:
    """The base URI for relative association hrefs.

    An explicit *base_uri* wins: it is baseless exactly when it is one of
    the baseless placeholders.  Only when *base_uri* is absent does the
    report's source identity serve as a fallback base (with the same
    baseless placeholders yielding ``None``); ``report.source`` is a
    document identity, not a URI, so callers that know the document's
    XDM base should pass it explicitly.

    :raises TypeError: *base_uri* is neither a string nor ``None``.
    """
    if base_uri is not None:
        if not isinstance(base_uri, str):
            raise TypeError("base_uri must be a string or None")
        if base_uri in _BASELESS_SOURCES:
            return None
        return base_uri
    source = report.source
    if source is None or source in _BASELESS_SOURCES:
        return None
    return source


def _unresolved_uri(href: str, base: str | None) -> str:
    """Resolve *href* against *base* lexically, for the zero-I/O path.

    Only the URI portion is resolved; any fragment is restored.  With no
    base the authored href is retained exactly.
    """
    if base is None:
        return href
    uri_part, fragment = _split_fragment(href)
    if uri_part == "":
        return base + fragment
    return resolve_reference(uri_part, base=base, resolve_symlinks=False) + fragment


def _stylesheet_declared(media: str | None) -> tuple[str, bool]:
    """Classify advisory stylesheet evidence as xslt, undetermined, or unsupported."""
    if media is None:
        return "undetermined", True
    normalized = normalize_media_type(media)
    if normalized in XML_MEDIA_TYPES:
        return "undetermined", True
    if normalized in _XSLT_MEDIA_TYPES:
        return "xslt", True
    return "unsupported", False


def _is_absolute_uri(value: str) -> bool:
    return bool(urlsplit(value).scheme)


def _bridge_file_uri(value: str) -> str:
    """Convert a ``file:`` URI to a local path for policy reads.

    OASIS catalogs parsed against a ``file:`` base produce ``file:``
    targets; the resource policies that serve local documents expect
    local paths, and a ``file:`` source would be classified remote and
    denied.  Non-``file:`` values pass through unchanged.
    """
    parts = urlsplit(value)
    if parts.scheme.lower() != "file":
        return value
    return unquote(parts.path)


def _file_uri_form(value: str) -> str:
    """Return the ``file:`` URI form of an absolute local path, else *value*.

    Catalog entries parsed against a ``file:`` base match by URI, while
    a local document base yields plain paths as lookup candidates.
    """
    if _is_absolute_uri(value):
        return value
    path = Path(value)
    if path.is_absolute():
        return path.as_uri()
    return value


def _catalog_parse_uri(resolved: str, final_uri: str) -> str:
    """URI naming a document catalog for ``XmlCatalog.parse``.

    The resolved catalog URI when it is absolute, else the policy's
    final identity, bridged from a local path to its ``file:`` URI form
    because the catalog parser requires a scheme.
    """
    value = resolved if _is_absolute_uri(resolved) else final_uri
    if _is_absolute_uri(value):
        return value
    path = Path(value)
    return path.as_uri() if path.is_absolute() else value


def _is_catalog_scheme_href(uri_part: str) -> bool:
    """Whether an href's URI portion uses the document-undefined ``catalog:`` scheme."""
    return urlsplit(uri_part).scheme.lower() == "catalog"


class AssociationResolver:
    """Resolve enabled associations through policy, or report them unresolved.

    The constructor accepts the D3/D2 inputs exactly like the NVDL schema
    loader: an optional underlying :class:`ResourcePolicy`, an optional
    D3 :class:`~pyxsd.catalog.Catalog` with a
    :class:`~pyxsd.catalog.VerifiedResourceStore`, and an optional caller
    OASIS :class:`~pyxsd.catalog.XmlCatalogResolver`.  Configuring a
    catalog or a store requires a non-``None`` underlying policy; the
    composed :class:`~pyxsd.catalog.CatalogResourcePolicy` is built from
    it and never replaced with a permissive default.  A pre-composed
    catalog policy for the same catalog and store is reused, unless it
    carries a location resolver: that combination is rejected, because
    association resolution applies the caller OASIS resolver itself,
    exactly once and before document catalogs, while a policy-carried
    resolver would also (or instead) map inside policy reads.

    With no policy at all, enabled resolution reads only local files
    (remote references are denied) and parses XML with the strict local
    profile, mirroring the NVDL loader's no-policy path.

    One resolver is sequential, like the underlying catalog and schema
    contracts: concurrent work uses separate resolver objects.

    :raises TypeError: An argument has the wrong type, or the OASIS
        resolver lacks callable ``resolve_uri``/``resolve_system``.
    :raises CatalogDefinitionError: A catalog or store is supplied
        without the explicit underlying policy, store, or catalog
        needed to compose the effective policy, or a pre-composed
        catalog policy carries a location resolver.
    """

    def __init__(
        self,
        *,
        resource_policy: ResourcePolicy | None = None,
        catalog: Catalog | None = None,
        resource_store: VerifiedResourceStore | None = None,
        uri_resolver: XmlCatalogResolver | None = None,
    ) -> None:
        from pyxsd.catalog.policy import CatalogResourcePolicy
        from pyxsd.catalog.registry import Catalog as _Catalog

        if uri_resolver is not None and (
            not callable(getattr(uri_resolver, "resolve_uri", None))
            or not callable(getattr(uri_resolver, "resolve_system", None))
        ):
            raise TypeError("uri_resolver must provide callable resolve_uri() and resolve_system()")
        effective = resource_policy
        if catalog is not None:
            if type(catalog) is not _Catalog:
                raise TypeError("catalog must be a Catalog")
            if resource_policy is None:
                raise CatalogDefinitionError(
                    "catalog compilation requires an explicit resource_policy",
                    path=("resource_policy",),
                )
            if resource_store is None:
                raise CatalogDefinitionError(
                    "catalog compilation requires a VerifiedResourceStore",
                    path=("resource_store",),
                )
            if isinstance(resource_policy, CatalogResourcePolicy):
                if resource_policy.catalog is not catalog or (
                    resource_policy.store is not resource_store
                ):
                    raise CatalogDefinitionError(
                        "resource_policy belongs to another catalog or store"
                    )
                effective = resource_policy
            else:
                # The caller OASIS resolver is deliberately not delegated
                # as the composed policy's location resolver: this
                # resolver applies it exactly once, before document
                # catalogs, so caller-first ordering holds by
                # construction on every read path.
                effective = CatalogResourcePolicy(
                    catalog,
                    resource_policy,
                    store=resource_store,
                )
        elif resource_store is not None:
            if resource_policy is None:
                raise CatalogDefinitionError(
                    "store compilation requires an explicit resource_policy",
                    path=("resource_policy",),
                )
            if isinstance(resource_policy, CatalogResourcePolicy) and (
                resource_policy.store is resource_store
            ):
                effective = resource_policy
                catalog = resource_policy.catalog
            else:
                raise CatalogDefinitionError(
                    "a VerifiedResourceStore requires a Catalog to compose a policy",
                    path=("resource_store",),
                )
        if isinstance(effective, CatalogResourcePolicy) and (
            effective.location_resolver is not None
        ):
            raise CatalogDefinitionError(
                "resource_policy carries a location_resolver, which would apply "
                "the caller OASIS resolver inside policy reads in addition to "
                "association resolution; pass the underlying policy and "
                "uri_resolver separately instead",
                path=("resource_policy",),
            )
        if isinstance(effective, CatalogResourcePolicy):
            catalog = effective.catalog
        self._effective_policy = effective
        self._catalog = catalog
        self._resource_store = resource_store
        self._uri_resolver = uri_resolver

    @property
    def resource_policy(self) -> ResourcePolicy | None:
        """The effective policy serving every read of this resolver."""
        return self._effective_policy

    @property
    def catalog(self) -> Catalog | None:
        """The configured catalog, adopted from a composed policy if given."""
        return self._catalog

    @property
    def resource_store(self) -> VerifiedResourceStore | None:
        """The configured verified resource store, if any."""
        return self._resource_store

    @property
    def uri_resolver(self) -> XmlCatalogResolver | None:
        """The configured caller OASIS resolver, if any."""
        return self._uri_resolver

    # -- unresolved (OFF / INSPECT) path -------------------------------------------------

    def resolve_unresolved(
        self, report: AssociationReport, *, base_uri: str | None = None
    ) -> ResolvedAssociations:
        """Return unresolved metadata for *report* with zero I/O.

        This is the ``OFF``/``INSPECT`` path: no catalog, resolver,
        policy, transport, or content read happens, and
        ``validations`` is always empty — schema associations are
        reported only (they remain in ``report.associations``).
        Stylesheet associations become disabled candidates whose
        ``resolved_uri`` values are resolved lexically against the
        document base (explicit *base_uri* when given, else the
        report-source fallback) without any retrieval; with no base
        they retain the authored href.  Document catalogs are reported
        only (never loaded).

        :param base_uri: The document's XDM ``base_uri``/``document_uri``
            when known; Task 6's compiler must pass it.  ``report.source``
            is only a fallback identity, never treated as a URI when an
            explicit base is available.
        :raises TypeError: *report* is not an :class:`AssociationReport`
            or *base_uri* is neither a string nor ``None``.
        """
        if not isinstance(report, AssociationReport):
            raise TypeError("report must be an AssociationReport")
        base = _document_base(report, base_uri)
        stylesheets: list[ResolvedStylesheetAssociation] = []
        counter = 0

        def next_id() -> str:
            nonlocal counter
            counter += 1
            return f"association-{counter:04d}"

        for association in report.associations:
            if isinstance(association, StylesheetAssociation):
                _, supported = _stylesheet_declared(association.type)
                reason = (
                    "unresolved: inspection performs no resource resolution"
                    if supported
                    else f"unsupported stylesheet media type: {association.type!r}"
                )
                stylesheets.append(
                    ResolvedStylesheetAssociation(
                        id=next_id(),
                        association=association,
                        resolved_uri=_unresolved_uri(association.href, base),
                        enabled=False,
                        supported=supported,
                        content_sha256=None,
                        unsupported_reason=reason,
                        provenance=StylesheetProvenance(occurrence=association),
                    )
                )
        return ResolvedAssociations(
            report=report,
            validations=(),
            stylesheets=tuple(stylesheets),
            catalogs=(),
            provenance=AssociationResolutionProvenance(enabled=False),
        )

    # -- enabled resolution ---------------------------------------------------------------

    def resolve_enabled(
        self,
        report: AssociationReport,
        *,
        allow_document_catalogs: bool,
        base_uri: str | None = None,
    ) -> ResolvedAssociations:
        """Resolve the enabled associations of *report* through policy.

        Selected ``xml-model`` associations and XSD hints are fetched
        with ``purpose="schema-hint"`` inside a non-root compilation
        scope; their languages are confirmed from explicit evidence plus
        actual media/root evidence, and exact resolved identities are
        deduplicated.  Supported stylesheet candidates are fetched and
        confirmed; unsupported ones remain disabled candidates.
        Document catalogs are loaded (in PI order, after caller
        catalogs) only when *allow_document_catalogs* is true, and only
        catalogs whose ordering was proven during discovery.  Root
        document catalogs are read once per call; ``nextCatalog``
        documents are re-read through the policy on every locate; and
        every association resource occurrence is re-read through the
        effective policy, so a policy revoked mid-call re-denies later
        occurrences of the same resource.

        :param base_uri: The document's XDM ``base_uri``/``document_uri``
            when known; Task 6's compiler must pass it.  Relative hrefs
            resolve against it.  ``report.source`` is a document
            identity, not a URI, and serves as the base only as a
            fallback when *base_uri* is absent (baseless placeholders
            never serve as a base).
        :raises TypeError: *report* is not an :class:`AssociationReport`,
            *allow_document_catalogs* is not a bool, or *base_uri* is
            neither a string nor ``None``.
        :raises AssociationResolutionError: A selected resource is
            denied, missing, unsupported, or ambiguous.  The error
            carries the original report, the partially resolved result,
            the failing association and its location, and remediation.
        """
        if not isinstance(report, AssociationReport):
            raise TypeError("report must be an AssociationReport")
        if type(allow_document_catalogs) is not bool:
            raise TypeError("allow_document_catalogs must be a bool")

        base = _document_base(report, base_uri)
        counter = 0
        groups: list[dict[str, Any]] = []
        groups_by_key: dict[tuple[object, ...], dict[str, Any]] = {}
        stylesheets: list[ResolvedStylesheetAssociation] = []
        loaded_catalogs: list[ResolvedCatalogAssociation] = []
        mapped_catalogs: list[str] = []

        def next_id() -> str:
            nonlocal counter
            counter += 1
            return f"association-{counter:04d}"

        def snapshot() -> ResolvedAssociations:
            return ResolvedAssociations(
                report=report,
                validations=tuple(
                    ResolvedValidation(
                        id=group["id"],
                        language=group["language"],
                        href=group["href"],
                        resolved_uri=group["resolved_uri"],
                        namespace=group["namespace"],
                        phase=group["phase"],
                        options=dict(group["options"]),
                        provenance=group["provenance"],
                    )
                    for group in groups
                ),
                stylesheets=tuple(stylesheets),
                catalogs=tuple(loaded_catalogs),
                provenance=AssociationResolutionProvenance(
                    enabled=True,
                    document_catalogs=tuple(c.resolved_uri for c in loaded_catalogs),
                    mapped_catalogs=tuple(mapped_catalogs),
                ),
            )

        def fail(
            code: str,
            message: str,
            association: Any,
            remediation_summary: str,
            cause: BaseException | None = None,
        ) -> NoReturn:
            error = AssociationResolutionError(
                code,
                message,
                report=report,
                partial=snapshot(),
                association=association,
                remediation=Remediation(remediation_summary),
            )
            if cause is not None:
                raise error from cause
            raise error

        def read_bytes(source: str, read_base: str | None) -> tuple[str, bytes]:
            """Read *source* through the effective policy (or the local path)."""
            if self._effective_policy is not None:
                data = self._effective_policy.read(source, base=read_base, purpose="schema-hint")
                return data.source_id, data.content
            identifier = resolve_reference(source, base=None, resolve_symlinks=False)
            local = require_local_reference(identifier, purpose="schema-hint")
            return identifier, Path(local).read_bytes()

        def locate(resolver: Any, uri: str) -> tuple[str | None, tuple[str, ...]]:
            """Apply one OASIS resolver, preferring locate provenance when offered."""
            locate_uri = getattr(resolver, "locate_uri", None)
            if callable(locate_uri):
                resolution = locate_uri(uri)
                if resolution is None:
                    locate_system = getattr(resolver, "locate_system", None)
                    if callable(locate_system):
                        resolution = locate_system(uri)
                if resolution is None:
                    return None, ()
                return resolution.location, tuple(resolution.catalogs)
            mapped = resolver.resolve_uri(uri)
            if mapped is None:
                mapped = resolver.resolve_system(uri)
            return mapped, ()

        def map_uri(
            uri_part: str,
            association: Any,
            document_resolvers: list[Any],
            effective_base: str | None,
        ) -> tuple[str, tuple[str, ...]]:
            """Resolve *uri_part* through caller, then document, OASIS catalogs."""
            candidate = (
                resolve_reference(uri_part, base=effective_base, resolve_symlinks=False)
                if effective_base is not None
                else uri_part
            )
            # Lookup forms bridge local paths and file: URIs: catalogs
            # parsed against a file: base match by URI, while a local
            # document base yields plain paths.  Mapped file: URIs are
            # converted back to local paths before any policy read.
            lookup_values = [candidate]
            bridged_candidate = _bridge_file_uri(candidate)
            if bridged_candidate != candidate:
                lookup_values.append(bridged_candidate)
            file_form = _file_uri_form(candidate)
            if file_form != candidate:
                lookup_values.append(file_form)
            if uri_part not in lookup_values:
                # Entries authored with a relative name match only the
                # href as written; try it last, after canonical forms.
                lookup_values.append(uri_part)
            # The effective catalog policy carries no location resolver
            # (rejected at construction when pre-composed with one), so
            # this is the only application of the caller resolver, and
            # it runs before every document catalog on every path.
            try:
                ordered_resolvers: list[Any] = []
                if self._uri_resolver is not None:
                    ordered_resolvers.append(self._uri_resolver)
                ordered_resolvers.extend(document_resolvers)
                for resolver in ordered_resolvers:
                    for lookup in lookup_values:
                        mapped, catalogs = locate(resolver, lookup)
                        if mapped is not None:
                            return _bridge_file_uri(mapped), catalogs
            except (*_READ_FAILURES, ET.ParseError) as exc:
                fail(
                    _failure_code(exc),
                    f"catalog resolution failed for {candidate!r}: {exc}",
                    association,
                    f"fix the catalog consulted for {candidate!r} or remove the broken mapping",
                    cause=exc,
                )
            return _bridge_file_uri(candidate), ()

        def read_evidence(
            source: str,
            association: Any,
            catalogs: tuple[str, ...],
            effective_base: str | None,
        ) -> _ReadEvidence:
            """Read and characterize one canonical resource through policy.

            Deliberately uncached: every occurrence re-reads through the
            effective policy, so a mid-call revocation re-denies later
            occurrences of the same resource.  The composed catalog
            policy reauthorizes its own verified cached bytes on each
            such read, keeping the re-read cheap.  Root-evidence parse
            failures (malformed XML, parser-policy refusals such as a
            DOCTYPE the strict parser rejects) are recorded as evidence,
            not raised: whether one degrades or fails depends on
            language explicitness (see the module boundary).
            """
            try:
                final_uri, content = read_bytes(source, effective_base)
            except _READ_FAILURES as exc:
                fail(
                    _failure_code(exc),
                    f"resource {source!r} could not be authorized or read: {exc}",
                    association,
                    f"grant the resource policy access to {source!r} or supply a catalog mapping for it",
                    cause=exc,
                )
            record_id: str | None = None
            record_media: str | None = None
            if self._catalog is not None:
                from pyxsd.catalog.records import ResourceRecord

                record = min(
                    (
                        candidate_record
                        for candidate_record in self._catalog.records.values()
                        if isinstance(candidate_record, ResourceRecord)
                        and candidate_record.url == source
                    ),
                    key=lambda candidate_record: str(candidate_record.id),
                    default=None,
                )
                if record is not None:
                    record_id = str(record.id)
                    record_media = record.media_type
            root_element: str | None = None
            root_language: SchemaLanguage | None = None
            target_namespace: str | None = None
            parsed_ok = False
            parse_failed = False
            parse_error: BaseException | None = None
            try:
                if self._effective_policy is not None:
                    root = self._effective_policy.parse(
                        ResourceData(final_uri, content), NamespaceContext()
                    )
                else:
                    root = parse_with_namespaces(
                        io.BytesIO(content),
                        NamespaceContext(),
                        policy=XmlParserPolicy.strict(),
                        limits=_LOCAL_XML_LIMITS,
                    )
            except (ResourcePolicyError, ET.ParseError, LookupError, ValueError) as exc:
                root = None
                parse_failed = True
                parse_error = exc
            if root is not None:
                parsed_ok = True
                root_element = root.tag
                root_namespace = namespace_of(root.tag)
                root_language = (
                    _ROOT_LANGUAGES.get(root_namespace) if root_namespace is not None else None
                )
                if root_language == "xsd":
                    target_namespace = root.get("targetNamespace")
            return _ReadEvidence(
                final_uri=final_uri,
                content_sha256=hashlib.sha256(content).hexdigest(),
                record_id=record_id,
                record_media=record_media,
                catalogs=catalogs,
                root_element=root_element,
                root_language=root_language,
                target_namespace=target_namespace,
                parsed_ok=parsed_ok,
                parse_failed=parse_failed,
                parse_error=parse_error,
            )

        def note_mapped(catalogs: tuple[str, ...]) -> None:
            for catalog_uri in catalogs:
                if catalog_uri not in mapped_catalogs:
                    mapped_catalogs.append(catalog_uri)

        def confirm_validation(
            association: XmlModelAssociation | XsdAssociation,
            evidence: _ReadEvidence,
        ) -> tuple[SchemaLanguage, str | None, str | None, dict[str, str]]:
            """Confirm language/namespace/phase/options for one occurrence."""
            if isinstance(association, XsdAssociation):
                explicit: SchemaLanguage | None = "xsd"
                phase: str | None = None
                options: dict[str, str] = {}
                advisory = MediaLanguageEvidence(None, True, None)
            else:
                phase = association.phase
                options = dict(association.extensions)
                advisory = media_language_evidence(association.type)
                explicit = None
                if association.schematypens is not None:
                    explicit = _SCHEMATYPENS_LANGUAGES.get(association.schematypens)
            record_evidence = (
                media_language_evidence(evidence.record_media)
                if evidence.record_media is not None
                else None
            )
            href = association.href
            if (
                explicit is not None
                and evidence.root_language is not None
                and evidence.root_language != explicit
            ):
                fail(
                    "association-language-ambiguous",
                    f"association {href!r} declares language {explicit!r} but its root "
                    f"element {evidence.root_element!r} declares {evidence.root_language!r}",
                    association,
                    f"correct the association for {href!r} so its declared language matches its content",
                )
            if explicit is not None:
                language = explicit
            elif record_evidence is not None and not record_evidence.supported:
                fail(
                    "association-language-unsupported",
                    f"catalog record media type {evidence.record_media!r} for {href!r} "
                    "does not declare a supported schema language",
                    association,
                    f"declare {href!r} with a supported schema media type in the catalog",
                )
            elif evidence.root_language is not None:
                language = evidence.root_language
            elif evidence.parsed_ok:
                fail(
                    "association-language-ambiguous",
                    f"root element {evidence.root_element!r} of {href!r} does not "
                    "identify a supported schema language",
                    association,
                    f"identify the schema language of {href!r} with schematypens or a supported media type",
                )
            elif record_evidence is not None and record_evidence.language is not None:
                language = record_evidence.language
            elif advisory.language is not None:
                language = advisory.language
            elif evidence.parse_failed:
                # Undetermined language and the bytes could not even be
                # parsed for root evidence (malformed XML or a refused
                # DOCTYPE): the boundary case that must not degrade.
                fail(
                    "association-root-evidence-unavailable",
                    f"the content of {href!r} could not be parsed for root "
                    "evidence and its language is not otherwise determined",
                    association,
                    f"supply well-formed XML for {href!r} or identify its schema "
                    "language with schematypens or a supported media type",
                    cause=evidence.parse_error,
                )
            else:
                fail(
                    "association-language-ambiguous",
                    f"the language of {href!r} cannot be determined from its declared "
                    "evidence or its content",
                    association,
                    f"identify the schema language of {href!r} with schematypens or a supported media type",
                )
            if isinstance(association, XsdAssociation):
                # A no-namespace hint keeps namespace=None; the schema's
                # targetNamespace is evidence/provenance only.
                namespace: str | None = association.namespace
            elif language == "xsd":
                namespace = evidence.target_namespace
            else:
                namespace = None
            return language, namespace, phase, options

        def process_validation(
            association: XmlModelAssociation | XsdAssociation,
            document_resolvers: list[Any],
        ) -> None:
            uri_part, fragment = _split_fragment(association.href)
            if _is_catalog_scheme_href(uri_part):
                fail(
                    "association-href-unsupported-scheme",
                    f"association href {association.href!r} uses the catalog: scheme, "
                    "which is not a document href",
                    association,
                    "use a URI or local path for the association href; "
                    "catalog IDs are not document hrefs",
                )
            # Explicitly unsupported declarations never enter validation,
            # and are rejected before any read is spent on them.
            if isinstance(association, XmlModelAssociation):
                if association.schematypens is not None:
                    if association.schematypens not in _SCHEMATYPENS_LANGUAGES:
                        fail(
                            "association-language-unsupported",
                            f"schematypens {association.schematypens!r} does not identify "
                            "a supported schema language",
                            association,
                            "use a supported schematypens namespace for the schema language",
                        )
                elif not media_language_evidence(association.type).supported:
                    fail(
                        "association-language-unsupported",
                        f"media type {association.type!r} does not declare a supported "
                        "schema language",
                        association,
                        "declare the association with schematypens or a supported media type",
                    )
            if uri_part == "":
                fail(
                    "association-resource-unavailable",
                    f"fragment-only schema association {association.href!r} names no "
                    "fetchable resource",
                    association,
                    "reference the schema by a URI whose content can be resolved",
                )
            # An XSD hint's own root xml:base wins over the document base.
            effective_base = base
            if isinstance(association, XsdAssociation) and association.base_uri is not None:
                effective_base = association.base_uri
            source, catalogs = map_uri(uri_part, association, document_resolvers, effective_base)
            evidence = read_evidence(source, association, catalogs, effective_base)
            note_mapped(evidence.catalogs)
            language, namespace, phase, options = confirm_validation(association, evidence)
            resolved_uri = evidence.final_uri + fragment
            key = (
                language,
                resolved_uri,
                namespace,
                phase,
                tuple(sorted(options.items())),
            )
            existing = groups_by_key.get(key)
            if existing is not None:
                existing["occurrences"] = (*existing["occurrences"], association)
                first_evidence: AssociationProvenance = existing["provenance"]
                existing["provenance"] = AssociationProvenance(
                    occurrences=existing["occurrences"],
                    final_uri=first_evidence.final_uri,
                    content_sha256=first_evidence.content_sha256,
                    media_type=first_evidence.media_type,
                    root_element=first_evidence.root_element,
                    catalogs=tuple(dict.fromkeys((*first_evidence.catalogs, *evidence.catalogs))),
                    record_id=first_evidence.record_id,
                )
                return
            provenance = AssociationProvenance(
                occurrences=(association,),
                final_uri=evidence.final_uri,
                content_sha256=evidence.content_sha256,
                media_type=evidence.record_media,
                root_element=evidence.root_element,
                catalogs=evidence.catalogs,
                record_id=evidence.record_id,
            )
            group: dict[str, Any] = {
                "id": next_id(),
                "language": language,
                "href": association.href,
                "resolved_uri": resolved_uri,
                "namespace": namespace,
                "phase": phase,
                "options": dict(options),
                "occurrences": (association,),
                "provenance": provenance,
            }
            groups.append(group)
            groups_by_key[key] = group

        def process_stylesheet(
            association: StylesheetAssociation,
            document_resolvers: list[Any],
        ) -> None:
            candidate_id = next_id()
            _, declared_supported = _stylesheet_declared(association.type)
            uri_part, fragment = _split_fragment(association.href)
            if uri_part == "":
                resolved_uri = (base or "") + fragment
                reason: str | None = (
                    "fragment-only stylesheet is embedded in the document and is not "
                    "fetched during association resolution"
                    if declared_supported
                    else f"unsupported stylesheet media type: {association.type!r}"
                )
                stylesheets.append(
                    ResolvedStylesheetAssociation(
                        id=candidate_id,
                        association=association,
                        resolved_uri=resolved_uri,
                        enabled=False,
                        supported=declared_supported,
                        content_sha256=None,
                        unsupported_reason=reason,
                        provenance=StylesheetProvenance(occurrence=association),
                    )
                )
                return
            if not declared_supported:
                stylesheets.append(
                    ResolvedStylesheetAssociation(
                        id=candidate_id,
                        association=association,
                        resolved_uri=_unresolved_uri(association.href, base),
                        enabled=False,
                        supported=False,
                        content_sha256=None,
                        unsupported_reason=(
                            f"unsupported stylesheet media type: {association.type!r}"
                        ),
                        provenance=StylesheetProvenance(occurrence=association),
                    )
                )
                return
            # Only supported candidates reach the scheme check: an
            # unsupported stylesheet stays a disabled candidate even
            # when its href uses the catalog: scheme.
            if _is_catalog_scheme_href(uri_part):
                fail(
                    "association-href-unsupported-scheme",
                    f"association href {association.href!r} uses the catalog: scheme, "
                    "which is not a document href",
                    association,
                    "use a URI or local path for the association href; "
                    "catalog IDs are not document hrefs",
                )
            source, catalogs = map_uri(uri_part, association, document_resolvers, base)
            evidence = read_evidence(source, association, catalogs, base)
            note_mapped(evidence.catalogs)
            media_type = evidence.record_media or normalize_media_type(association.type)
            if evidence.root_element is not None and _is_xslt_root(evidence.root_element):
                enabled = True
                supported = True
                reason = None
            elif evidence.parsed_ok:
                enabled = False
                supported = False
                reason = f"actual root element {evidence.root_element!r} is not an XSLT stylesheet"
            else:
                enabled = False
                supported = False
                reason = "stylesheet content is not well-formed XML with an XSLT root element"
            stylesheets.append(
                ResolvedStylesheetAssociation(
                    id=candidate_id,
                    association=association,
                    resolved_uri=evidence.final_uri + fragment,
                    enabled=enabled,
                    supported=supported,
                    content_sha256=evidence.content_sha256,
                    unsupported_reason=reason,
                    provenance=StylesheetProvenance(
                        occurrence=association,
                        final_uri=evidence.final_uri,
                        content_sha256=evidence.content_sha256,
                        media_type=media_type,
                        root_element=evidence.root_element,
                        catalogs=evidence.catalogs,
                        record_id=evidence.record_id,
                    ),
                )
            )

        def load_document_catalogs() -> list[Any]:
            """Load valid document catalogs in PI order; skip unproven ones."""
            resolvers: list[Any] = []
            for association in report.catalogs:
                if not association.ordering_valid:
                    continue
                catalog_base = association.base_uri or base
                try:
                    resolved_value = (
                        resolve_reference(
                            association.catalog, base=catalog_base, resolve_symlinks=False
                        )
                        if catalog_base is not None
                        else association.catalog
                    )
                    resolved = _bridge_file_uri(resolved_value)
                    final_uri, content = read_bytes(resolved, catalog_base)
                    catalog_uri = _catalog_parse_uri(resolved_value, final_uri)
                    root_catalog = XmlCatalog.parse(content, uri=catalog_uri)
                except (*_READ_FAILURES, ET.ParseError) as exc:
                    fail(
                        _failure_code(exc),
                        f"document catalog {association.catalog!r} could not be loaded: {exc}",
                        association,
                        f"grant the resource policy access to catalog {association.catalog!r} "
                        "or disable document catalogs",
                        cause=exc,
                    )

                def loader(uri: str, _base: str | None = catalog_base) -> bytes:
                    _, loaded = read_bytes(_bridge_file_uri(uri), _base)
                    return loaded

                resolvers.append(XmlCatalogResolver(root_catalog, loader=loader))
                loaded_catalogs.append(
                    ResolvedCatalogAssociation(
                        association=association,
                        resolved_uri=resolved,
                        final_uri=final_uri,
                        content_sha256=hashlib.sha256(content).hexdigest(),
                    )
                )
            return resolvers

        with policy_compilation(self._effective_policy, root_read=False):
            document_resolvers = load_document_catalogs() if allow_document_catalogs else []
            for association in report.associations:
                if isinstance(association, CatalogAssociation):
                    continue
                if isinstance(association, XmlModelAssociation):
                    if association.selected:
                        process_validation(association, document_resolvers)
                elif isinstance(association, XsdAssociation):
                    process_validation(association, document_resolvers)
                else:
                    process_stylesheet(association, document_resolvers)
        return snapshot()


def _is_xslt_root(root_element: str) -> bool:
    """Whether a Clark root name is an XSLT ``stylesheet``/``transform`` element."""
    if not root_element.startswith("{"):
        return False
    namespace, _, local = root_element[1:].partition("}")
    return namespace == _XSLT_NAMESPACE and local in _XSLT_ROOTS
