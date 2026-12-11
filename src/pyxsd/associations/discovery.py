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

Prolog ``xml-model`` instructions with a nonempty ``href`` become typed
:class:`~pyxsd.associations.model.XmlModelAssociation` values in
original prolog order, interleaved with catalogs in
``AssociationReport.associations``.  Missing or empty ``href`` and
malformed pseudo-attributes become issues instead.  Each accepted
``xml-model`` association records its group selection for the
requested group in the report's decisions.

Prolog ``xml-stylesheet`` instructions follow the same pattern and
become ``StylesheetAssociation`` values interleaved in the same prolog
order; unknown pseudo-attributes and invalid ``alternate``/``title``
combinations become issues instead of executable associations.

After the prolog associations, XSD instance hints are read from the
original root element's ``xsi:schemaLocation`` and
``xsi:noNamespaceSchemaLocation`` attributes and appended in
attribute-pair order as ``XsdAssociation`` values.  Malformed hints
become issues; the XDM tree is never edited.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import cast

from pyxsd.associations._prolog import (
    PiByteSpan,
    PrologFacts,
    _TextSpanLocator,
    scan_prolog,
)
from pyxsd.associations.errors import AssociationLimitError
from pyxsd.associations.model import (
    AssociationIssue,
    AssociationLimits,
    AssociationReport,
    CatalogAssociation,
    GroupDecision,
    PseudoAttributeSet,
    StylesheetAssociation,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.associations.pseudo import PseudoAttributeError, parse_pseudo_attributes
from pyxsd.associations.stylesheet import (
    parse_stylesheet_association,
    validate_stylesheet_attributes,
)
from pyxsd.associations.xml_model import decide_xml_model_group, parse_xml_model_association
from pyxsd.associations.xsd import extract_xsd_associations
from pyxsd.locations import IssueLocation
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode

__all__ = ["discover"]

_CATALOG_TARGET = "oasis-xml-catalog"
_XML_MODEL_TARGET = "xml-model"
_STYLESHEET_TARGET = "xml-stylesheet"
_URI_BEARING_TARGETS = frozenset({_XML_MODEL_TARGET, _STYLESHEET_TARGET})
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
    :class:`~pyxsd.xdm.nodes.XdmNode` in the document.  *group* selects
    ``xml-model`` associations: ``None`` (or an empty string) selects
    only missing/empty-group associations, while an explicit nonempty
    group selects only exact matches and never implicitly includes
    ungrouped associations.  Every accepted ``xml-model`` association
    carries its selection outcome and a matching
    :class:`~pyxsd.associations.model.GroupDecision` appears in the
    report.  *limits* defaults to :class:`AssociationLimits`;
    exceeding ``max_candidate_pis``, ``max_associations``, or
    ``max_document_catalogs`` raises
    :class:`~pyxsd.associations.errors.AssociationLimitError`.

    The report's ``source`` is the explicit *source* when given, else
    the pipeline provenance source identity for a
    :class:`~pyxsd.pipeline.PipelineDocument`, else the XDM document's
    source name.  Issues are reported in examination order: prolog
    findings in document order, then XSD instance-hint findings from the
    root element, then out-of-prolog findings in document order.
    Processing-instruction findings carry the instruction's ``target``
    and candidate ``ordinal`` and a bounded excerpt; document-level
    findings also carry the exact lexical location.  Malformed catalog,
    ``xml-model``, and ``xml-stylesheet`` pseudo-attributes become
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
    associations: list[
        CatalogAssociation | XmlModelAssociation | StylesheetAssociation | XsdAssociation
    ] = []
    decisions: list[GroupDecision] = []
    issues: list[AssociationIssue] = []

    candidates = 0
    catalog_count = 0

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

    locator: _TextSpanLocator | None = None

    def location_for(record: PiByteSpan | None) -> IssueLocation | None:
        nonlocal locator
        if record is None:
            return None
        if locator is None:
            locator = _TextSpanLocator(content)
        return IssueLocation(
            xdm_document.source_name,
            (),
            span=locator.text_span(record),
        )

    def check_association_limit(target: str, ordinal: int) -> None:
        observed = len(associations) + 1
        if observed > effective_limits.max_associations:
            raise AssociationLimitError(
                "max_associations",
                effective_limits.max_associations,
                observed,
                target,
                ordinal,
            )

    def accept_catalog(
        node: XdmNode,
        record: PiByteSpan | None,
        attributes: PseudoAttributeSet,
        ordinal: int,
        *,
        ordering_valid: bool,
    ) -> None:
        nonlocal catalog_count
        check_association_limit(_CATALOG_TARGET, ordinal)
        catalog_observed = catalog_count + 1
        if catalog_observed > effective_limits.max_document_catalogs:
            raise AssociationLimitError(
                "max_document_catalogs",
                effective_limits.max_document_catalogs,
                catalog_observed,
                _CATALOG_TARGET,
                ordinal,
            )
        catalog_count += 1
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

    def accept_xml_model(
        node: XdmNode,
        record: PiByteSpan | None,
        attributes: PseudoAttributeSet,
        ordinal: int,
    ) -> None:
        check_association_limit(_XML_MODEL_TARGET, ordinal)
        group_attribute = attributes.by_name.get("group")
        decision = decide_xml_model_group(
            ordinal,
            group_attribute.value if group_attribute is not None else None,
            group,
        )
        decisions.append(decision)
        associations.append(
            parse_xml_model_association(
                attributes,
                ordinal=ordinal,
                content=node.string_value,
                source_location=location_for(record),
                selected=decision.selected,
            )
        )

    def accept_stylesheet(
        node: XdmNode,
        record: PiByteSpan | None,
        attributes: PseudoAttributeSet,
        ordinal: int,
    ) -> None:
        check_association_limit(_STYLESHEET_TARGET, ordinal)
        associations.append(
            parse_stylesheet_association(
                attributes,
                ordinal=ordinal,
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
            if target == _XML_MODEL_TARGET:
                try:
                    attributes = parse_pseudo_attributes(
                        node.string_value,
                        target=_XML_MODEL_TARGET,
                        ordinal=ordinal,
                        limits=effective_limits,
                    )
                except PseudoAttributeError as error:
                    issues.append(
                        AssociationIssue(
                            error.code,
                            error.message,
                            target=_XML_MODEL_TARGET,
                            ordinal=ordinal,
                            location=location_for(record),
                            excerpt=_excerpt(_XML_MODEL_TARGET, node.string_value),
                        )
                    )
                    continue
                href_attribute = attributes.by_name.get("href")
                if href_attribute is None or href_attribute.value == "":
                    issues.append(
                        AssociationIssue(
                            "association-href-required",
                            "xml-model requires a nonempty href pseudo-attribute",
                            target=_XML_MODEL_TARGET,
                            ordinal=ordinal,
                            location=location_for(record),
                            excerpt=_excerpt(_XML_MODEL_TARGET, node.string_value),
                        )
                    )
                    continue
                accept_xml_model(node, record, attributes, ordinal)
            else:
                try:
                    attributes = parse_pseudo_attributes(
                        node.string_value,
                        target=_STYLESHEET_TARGET,
                        ordinal=ordinal,
                        limits=effective_limits,
                    )
                except PseudoAttributeError as error:
                    issues.append(
                        AssociationIssue(
                            error.code,
                            error.message,
                            target=_STYLESHEET_TARGET,
                            ordinal=ordinal,
                            location=location_for(record),
                            excerpt=_excerpt(_STYLESHEET_TARGET, node.string_value),
                        )
                    )
                    continue
                validation = validate_stylesheet_attributes(attributes)
                if validation is not None:
                    code, message = validation
                    issues.append(
                        AssociationIssue(
                            code,
                            message,
                            target=_STYLESHEET_TARGET,
                            ordinal=ordinal,
                            location=location_for(record),
                            excerpt=_excerpt(_STYLESHEET_TARGET, node.string_value),
                        )
                    )
                    continue
                accept_stylesheet(node, record, attributes, ordinal)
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

    root_element: XdmNode | None = None
    for child in xdm_document.children:
        if child.kind is NodeKind.ELEMENT:
            root_element = child
            break
    xsd_associations, xsd_issues = extract_xsd_associations(root_element)
    issues.extend(xsd_issues)
    for association in xsd_associations:
        check_association_limit(association.source, association.ordinal)
        associations.append(association)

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
        decisions=tuple(decisions),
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
