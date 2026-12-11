"""Read-only discovery of prolog associations and OASIS catalog hints.

Discovery examines known association processing instructions
(``oasis-xml-catalog``, ``xml-model``, and ``xml-stylesheet``) without
resolving, fetching, compiling, or executing anything.  XDM document
children before the document element are the prolog; a bounded lexical
scan of the original source bytes (see
:mod:`pyxsd.associations._prolog`) supplies document-level
processing-instruction spans and the document type declaration boundary
that ordering rules need.  Known association instructions nested inside
the document element or after it are reported as ignored issues, never
as associations; unknown targets are not associations at all.

OASIS catalog ordering follows the XML Catalogs specification: an
``oasis-xml-catalog`` processing instruction must carry a nonempty
``catalog`` pseudo-attribute, and it must appear after the XML
declaration, before the document type declaration, and before any
URI-bearing association processing instruction.  A late catalog
instruction is omitted from the report's catalogs with an
``association-catalog-order`` issue.  Documents without lexical source
(synthetic XDM) cannot prove doctype placement, so their catalogs stay
visible with ``ordering_valid=False`` and an
``association-provenance-required`` issue, and must never be loaded.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import cast

from pyxsd.associations._prolog import (
    PiByteSpan,
    PrologFacts,
    byte_span_to_text_span,
    scan_prolog,
)
from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import (
    AssociationIssue,
    AssociationLimits,
    AssociationReport,
    CatalogAssociation,
    PseudoAttributeSet,
)
from pyxsd.associations.pseudo import PseudoAttributeError, parse_pseudo_attributes
from pyxsd.locations import IssueLocation
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode

__all__ = ["discover"]

_CATALOG_TARGET = "oasis-xml-catalog"
_URI_BEARING_TARGETS = frozenset({"xml-model", "xml-stylesheet"})
_KNOWN_TARGETS = _URI_BEARING_TARGETS | {_CATALOG_TARGET}


def discover(
    document: PipelineDocument | XdmNode,
    *,
    group: str | None = None,
    limits: AssociationLimits | None = None,
    source: str | None = None,
) -> AssociationReport:
    """Discover one document's prolog associations without side effects.

    *document* may be a :class:`~pyxsd.pipeline.PipelineDocument` holding
    exactly one XDM document or node, a direct
    :class:`~pyxsd.xdm.nodes.XdmDocument`, or any
    :class:`~pyxsd.xdm.nodes.XdmNode` in the document.  *group* is
    carried onto the report for the caller's selection bookkeeping;
    group filtering of ``xml-model`` associations is a later compilation
    concern.  *limits* defaults to :class:`AssociationLimits`;
    exceeding ``max_candidate_pis``, ``max_associations``, or
    ``max_document_catalogs`` raises
    :class:`~pyxsd.associations.errors.AssociationLimitError`.

    The report's ``source`` is the explicit *source* when given, else
    the pipeline provenance source identity for a
    :class:`~pyxsd.pipeline.PipelineDocument`, else the XDM document's
    source name.  Issues are reported in examination order: prolog
    catalog findings in document order, then out-of-prolog findings in
    document order.  Each finding carries the processing instruction's
    ``target`` and candidate ``ordinal`` and a bounded excerpt;
    document-level findings also carry the exact lexical location.
    Malformed catalog pseudo-attributes become
    ``association-pseudo-attributes-invalid`` issues rather than
    raising; pseudo-attribute budget exhaustion still raises
    ``AssociationLimitError``.  Nothing is resolved, fetched, compiled,
    or executed.
    """
    xdm_document = _resolve_document(document)
    if source is not None:
        report_source = source
    elif isinstance(document, PipelineDocument):
        report_source = document.provenance.source.source_id
    else:
        report_source = xdm_document.source_name
    effective_limits = AssociationLimits() if limits is None else limits
    content = xdm_document.source_index.content
    facts = scan_prolog(content)
    associations: list[CatalogAssociation] = []
    issues: list[AssociationIssue] = []

    candidates = 0

    def take_candidate(target: str) -> int:
        nonlocal candidates
        ordinal = candidates
        candidates += 1
        if candidates > effective_limits.max_candidate_pis:
            raise AssociationLimitError(
                "max_candidate_pis",
                effective_limits.max_candidate_pis,
                candidates,
                target,
                ordinal,
            )
        return ordinal

    def location_for(record: PiByteSpan | None) -> IssueLocation | None:
        if record is None:
            return None
        return IssueLocation(
            xdm_document.source_name,
            (),
            span=byte_span_to_text_span(content, record),
        )

    def accept_catalog(
        node: XdmNode,
        record: PiByteSpan | None,
        attributes: PseudoAttributeSet,
        ordinal: int,
        *,
        ordering_valid: bool,
    ) -> None:
        observed = len(associations) + 1
        if observed > effective_limits.max_associations:
            raise AssociationLimitError(
                "max_associations",
                effective_limits.max_associations,
                observed,
                _CATALOG_TARGET,
                ordinal,
            )
        if observed > effective_limits.max_document_catalogs:
            raise AssociationLimitError(
                "max_document_catalogs",
                effective_limits.max_document_catalogs,
                observed,
                _CATALOG_TARGET,
                ordinal,
            )
        associations.append(
            CatalogAssociation(
                catalog=attributes.by_name["catalog"].value,
                ordinal=ordinal,
                ordering_valid=ordering_valid,
                base_uri=node.base_uri,
                pseudo_attributes=attributes,
                content=node.string_value,
                source_location=location_for(record),
            )
        )

    def is_late(record: PiByteSpan, uri_boundary: int | None) -> bool:
        if facts.doctype_end is not None and record.start >= facts.doctype_end:
            return True
        return uri_boundary is not None and record.start > uri_boundary

    prolog_pis: list[XdmNode] = []
    for child in xdm_document.children:
        if child.kind is NodeKind.ELEMENT:
            break
        if child.kind is NodeKind.PROCESSING_INSTRUCTION:
            prolog_pis.append(child)
    document_pis = [
        child for child in xdm_document.children if child.kind is NodeKind.PROCESSING_INSTRUCTION
    ]
    records_by_node = _aligned_records(facts, document_pis)
    uri_boundary: int | None = None
    for node in prolog_pis:
        target = cast(str, node.target)
        if target not in _KNOWN_TARGETS:
            continue
        ordinal = take_candidate(target)
        record = records_by_node.get(id(node))
        if target != _CATALOG_TARGET:
            if record is not None and uri_boundary is None:
                uri_boundary = record.start
            continue
        try:
            attributes = parse_pseudo_attributes(
                node.string_value,
                target=_CATALOG_TARGET,
                ordinal=ordinal,
                limits=effective_limits,
            )
        except PseudoAttributeError as error:
            issues.append(
                AssociationIssue(
                    error.code,
                    error.message,
                    target=_CATALOG_TARGET,
                    ordinal=ordinal,
                    location=location_for(record),
                    excerpt=_excerpt(_CATALOG_TARGET, node.string_value),
                )
            )
            continue
        catalog_attribute = attributes.by_name.get("catalog")
        if catalog_attribute is None or catalog_attribute.value == "":
            issues.append(
                AssociationIssue(
                    "association-catalog-required",
                    "oasis-xml-catalog requires a nonempty catalog pseudo-attribute",
                    target=_CATALOG_TARGET,
                    ordinal=ordinal,
                    location=location_for(record),
                    excerpt=_excerpt(_CATALOG_TARGET, node.string_value),
                )
            )
            continue
        if record is None:
            accept_catalog(node, None, attributes, ordinal, ordering_valid=False)
            issues.append(
                AssociationIssue(
                    "association-provenance-required",
                    "oasis-xml-catalog ordering cannot be proven without lexical "
                    "source; the catalog is reported but must not be loaded",
                    target=_CATALOG_TARGET,
                    ordinal=ordinal,
                    excerpt=_excerpt(_CATALOG_TARGET, node.string_value),
                )
            )
        elif is_late(record, uri_boundary):
            issues.append(
                AssociationIssue(
                    "association-catalog-order",
                    "oasis-xml-catalog processing instruction occurs after the "
                    "document type declaration or a URI-bearing association "
                    "processing instruction",
                    target=_CATALOG_TARGET,
                    ordinal=ordinal,
                    location=location_for(record),
                    excerpt=_excerpt(_CATALOG_TARGET, node.string_value),
                    severity="ignored",
                )
            )
        else:
            accept_catalog(node, record, attributes, ordinal, ordering_valid=True)

    prolog_ids = {id(node) for node in prolog_pis}
    for node in _walk(xdm_document):
        if node.kind is not NodeKind.PROCESSING_INSTRUCTION or id(node) in prolog_ids:
            continue
        target = cast(str, node.target)
        if target not in _KNOWN_TARGETS:
            continue
        ordinal = take_candidate(target)
        issues.append(
            AssociationIssue(
                "association-out-of-prolog",
                "association processing instruction occurs outside the prolog",
                target=target,
                ordinal=ordinal,
                location=location_for(records_by_node.get(id(node))),
                excerpt=_excerpt(target, node.string_value),
                severity="ignored",
            )
        )

    return AssociationReport(
        source=report_source,
        group=group,
        associations=tuple(associations),
        issues=tuple(issues),
    )


def _excerpt(target: str, content: str) -> str:
    """Return the authored processing-instruction text, bounded to 128 chars."""
    text = f"<?{target} {content}?>" if content else f"<?{target}?>"
    return text[:128]


def _resolve_document(document: PipelineDocument | XdmNode) -> XdmDocument:
    if isinstance(document, PipelineDocument):
        tree = document.tree
        return tree if isinstance(tree, XdmDocument) else tree.document
    if isinstance(document, XdmNode):
        return document.document
    raise TypeError("document must be a PipelineDocument, XdmDocument, or XdmNode")


def _aligned_records(facts: PrologFacts, document_pis: list[XdmNode]) -> dict[int, PiByteSpan]:
    """Map each document-child PI node to its lexical record, or ``{}``.

    Alignment is positional over the XDM document-child processing
    instructions and the scanner's document-level records: both derive
    from the same bytes, so targets and contents must match exactly.
    Any mismatch (including no lexical source) yields no records, and
    catalog ordering fails closed.
    """
    if not facts.has_lexical_source or len(facts.pis) != len(document_pis):
        return {}
    if any(
        record.target != node.target or record.content != node.string_value
        for record, node in zip(facts.pis, document_pis, strict=True)
    ):
        return {}
    return {id(node): record for record, node in zip(facts.pis, document_pis, strict=True)}


def _walk(document: XdmDocument) -> Iterator[XdmNode]:
    """Yield every child node in document order."""
    stack = list(reversed(document.children))
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))
