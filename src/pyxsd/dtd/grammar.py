"""Assess declaration validity independently of instance parsing."""

from __future__ import annotations

from collections.abc import Iterable

from ..validation import ValidationReport
from ..xsd_data_types import NMTOKEN, Name
from .automata import ContentAutomaton, _AmbiguousContent
from .limits import _Budget
from .model import (
    AttributeDeclaration,
    DeclarationSet,
    DTDDeclaration,
    DTDDependency,
    ElementDeclaration,
    NotationDeclaration,
)


def validate_declarations(
    events: Iterable[DTDDeclaration],
    *,
    report: ValidationReport,
    budget: _Budget,
    automata: dict[str, ContentAutomaton] | None = None,
    dependencies: tuple[DTDDependency, ...] = (),
) -> DeclarationSet:
    """Record grammar findings and preserve the first-effective declarations."""
    declarations = DeclarationSet(tuple(events), dependencies)
    elements: set[str] = set()
    notations: set[str] = set()
    for event in declarations.events:
        budget.consume("max_validation_steps")
        if isinstance(event, ElementDeclaration):
            if event.name in elements:
                _finding(report, event, "dtd-duplicate-element", "Duplicate element declaration")
            elements.add(event.name)
        elif isinstance(event, NotationDeclaration):
            if event.name in notations:
                _finding(report, event, "dtd-duplicate-notation", "Duplicate notation declaration")
            notations.add(event.name)

    _check_attributes(declarations, report, budget)
    declared_names = frozenset(declarations.elements)
    for element in declarations.elements.values():
        try:
            machine = ContentAutomaton.compile(element.content, declared_names, budget=budget)
        except _AmbiguousContent as exc:
            _finding(report, element, "dtd-nondeterministic-content", str(exc))
        else:
            if automata is not None:
                automata[element.name] = machine
    return declarations


def _check_attributes(
    declarations: DeclarationSet, report: ValidationReport, budget: _Budget
) -> None:
    id_elements: set[str] = set()
    notation_elements: set[str] = set()
    for attribute in declarations.attributes.values():
        budget.consume("max_validation_steps", 1 + len(attribute.values))
        if attribute.type == "ID":
            if attribute.element in id_elements:
                _finding(
                    report, attribute, "dtd-multiple-id-attributes", "Element has multiple IDs"
                )
            id_elements.add(attribute.element)
            if attribute.default_kind not in ("required", "implied"):
                _finding(report, attribute, "dtd-id-default", "An ID cannot have a default value")
        if attribute.type == "NOTATION":
            if attribute.element in notation_elements:
                _finding(
                    report,
                    attribute,
                    "dtd-multiple-notation-attributes",
                    "Element has multiple NOTATION attributes",
                )
            notation_elements.add(attribute.element)
            element = declarations.elements.get(attribute.element)
            if element is not None and element.content.kind == "empty":
                _finding(
                    report,
                    attribute,
                    "dtd-notation-on-empty",
                    "An EMPTY element cannot declare a NOTATION attribute",
                )
            for name in attribute.values:
                if name not in declarations.notations:
                    _finding(
                        report,
                        attribute,
                        "dtd-undeclared-notation",
                        f"Undeclared notation {name!r}",
                    )
        if len(attribute.values) != len(set(attribute.values)):
            _finding(report, attribute, "dtd-duplicate-token", "Repeated attribute value token")
        if attribute.default is not None and not _valid_attribute_value(
            attribute, attribute.default
        ):
            _finding(report, attribute, "dtd-attribute-default", "Default is not an allowed value")
    for entity in declarations.entities.values():
        budget.consume("max_validation_steps")
        if entity.notation is not None and entity.notation not in declarations.notations:
            _finding(
                report,
                entity,
                "dtd-undeclared-notation",
                f"Undeclared notation {entity.notation!r}",
            )


def _valid_attribute_value(declaration: AttributeDeclaration, value: str) -> bool:
    kind = declaration.type
    if kind == "CDATA":
        return True
    if kind in {"ENUMERATION", "NOTATION"}:
        return value in declaration.values
    if kind in {"ID", "IDREF", "ENTITY"}:
        return Name._pattern.fullmatch(value) is not None
    if kind in {"IDREFS", "ENTITIES"}:
        return all(Name._pattern.fullmatch(token) for token in value.split(" "))
    if kind == "NMTOKEN":
        return NMTOKEN._pattern.fullmatch(value) is not None
    return all(NMTOKEN._pattern.fullmatch(token) for token in value.split(" "))


def _finding(report: ValidationReport, event: DTDDeclaration, code: str, message: str) -> None:
    report.add_error(
        f"{message}: {event.name!r}", code=code, phase="schema", location=event.source.location
    )
