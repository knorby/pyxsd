"""Assess an XDM candidate without reconstructing its source XML declarations."""

from __future__ import annotations

from collections.abc import Mapping
from xml.etree import ElementTree as ET

from ..locations import ParseProvenance
from ..pipeline.errors import CapabilityUnavailable
from ..xdm.nodes import NodeKind, XdmDocument, XdmNode
from .instance import _apply_attributes, _check_identity, _validate_content
from .limits import DTDLimits, _Budget, _DTDReport, new_dtd_report
from .schema import DTDSchema

__all__ = ["validate_candidate"]


def validate_candidate(
    schema: DTDSchema,
    candidate: XdmDocument | XdmNode,
    *,
    limits: DTDLimits | None = None,
    expected_root: str | None = None,
) -> _DTDReport:
    """Assess a document element or an element candidate against *schema*.

    Names use recorded lexical prefixes. Entity and notation checks use
    only the selected declarations, and IDs are scoped to this candidate.
    Defaults are considered for acceptance without changing the input XDM.

    :raises CapabilityUnavailable: Lexical prefix evidence is missing.
    :raises TypeError: The candidate is neither an XDM document nor an element.
    """
    schema.require_valid()
    root = candidate.root_element if isinstance(candidate, XdmDocument) else candidate
    if not isinstance(root, XdmNode) or root.kind != NodeKind.ELEMENT:
        raise TypeError("DTD assessment requires an XDM document or element")
    effective = schema._reader.limits if limits is None else limits
    budget = _Budget(effective, "candidate")
    report = new_dtd_report(effective)
    report.metadata.update(
        dtd_id_scope="candidate",
        dtd_exclusions=schema.exclusions,
        dtd_external_subset_override=False,
    )
    tree = _lexical_tree(root, schema, budget)
    occurrence = root.source_location()
    provenance = ParseProvenance(tree, occurrence.source if occurrence is not None else None)
    if expected_root is not None and tree.tag != expected_root:
        report.add_error(
            f"Expected root {expected_root!r}, found {tree.tag!r}",
            code="dtd-root-mismatch",
            location=provenance.source_location(tree),
        )
    _validate_content(tree, provenance, schema.declarations, schema._automata, report, budget)
    values = _apply_attributes(tree, provenance, schema.declarations, report, budget)
    _check_identity(values, schema.declarations, report, budget)
    return report


def _lexical_name(node: XdmNode, namespaces: Mapping[str, str]) -> str:
    local = node.local_name
    assert local is not None
    prefix = node.prefix
    uri = node.namespace_uri
    default = namespaces.get("") if node.kind == NodeKind.ELEMENT else None
    evidence = namespaces.get(prefix) if prefix else default
    if (uri or None) != (evidence or None) or (prefix and not uri):
        raise CapabilityUnavailable(
            "dtd-prefix-evidence-required",
            f"DTD assessment requires the recorded lexical spelling of {node.name!r}",
        )
    return f"{prefix}:{local}" if prefix else local


def _lexical_tree(root: XdmNode, schema: DTDSchema, budget: _Budget) -> ET.Element:
    def element(node: XdmNode) -> ET.Element:
        namespaces = node.in_scope_namespaces
        name = _lexical_name(node, namespaces)
        result = ET.Element(name)
        for attribute in node.attributes:
            budget.consume("max_validation_steps")
            value = attribute.string_value
            budget.consume("max_expanded_characters", len(value))
            attr_name = _lexical_name(attribute, namespaces)
            declaration = schema.attributes.get((name, attr_name))
            if declaration is not None and declaration.type != "CDATA":
                value = " ".join(token for token in value.split(" ") if token)
            result.set(attr_name, value)
        for prefix, uri in node.namespace_declarations:
            budget.consume("max_validation_steps")
            declaration_name = f"xmlns:{prefix}" if prefix else "xmlns"
            if (name, declaration_name) in schema.attributes:
                result.set(declaration_name, uri or "")
        return result

    tree = element(root)
    pending = [(root, tree)]
    while pending:
        source, target = pending.pop()
        for child in source.children:
            budget.consume("max_validation_steps")
            kind = child.kind
            if kind == NodeKind.TEXT:
                value = child.string_value
                budget.consume("max_expanded_characters", len(value))
                if len(target):
                    target[-1].tail = (target[-1].tail or "") + value
                else:
                    target.text = (target.text or "") + value
            elif kind == NodeKind.ELEMENT:
                nested = element(child)
                target.append(nested)
                pending.append((child, nested))
            elif kind == NodeKind.COMMENT:
                target.append(ET.Comment(child.string_value))
            else:
                instruction = child.target
                assert kind == NodeKind.PROCESSING_INSTRUCTION and instruction is not None
                target.append(ET.ProcessingInstruction(instruction, child.string_value))
    return tree
