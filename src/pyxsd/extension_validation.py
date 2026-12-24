"""Additive rule declarations and retained, revision-specific validation."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from types import FunctionType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

from pyxsd.exceptions import PyXSDError, ValidationError
from pyxsd.extension_policy import _OFF, ExtensionPolicy, _id_component, _member_identifiers
from pyxsd.locations import ConstraintInfo, DataLocation, IssueLocation, PathStep
from pyxsd.operations import ExtensionInventory, _class_dict, _mro
from pyxsd.validation import (
    IssueSeverity,
    ValidationIssue,
    ValidationReport,
    _diagnostic_value,
)

if TYPE_CHECKING:
    from pyxsd._extension_selection import ExtensionSelector, ExtensionSnapshot

__all__ = [
    "ExtensionRule",
    "ExtensionValidation",
    "ExtensionValidationIncompleteError",
    "validation_rule",
]

_Prerequisite = Literal["typed", "lexical"]
_Function = TypeVar("_Function", bound=Callable[..., object])
_RULE = "__pyxsd_rule__"
_PHASE = "extension"
_MAX_FINDINGS = 100
_MAX_EVIDENCE_BYTES = 4096
_MAX_RELATED = 32


def validation_rule(
    local_id: str, *, requires: _Prerequisite = "typed"
) -> Callable[[_Function], _Function]:
    """Mark a Python function as an independent additive check.

    It receives one bound receiver or, when registered through
    :meth:`~pyxsd.Extensions.for_document`, the document. Return an iterable
    of :class:`~pyxsd.validation.ValidationIssue`; an omitted location
    defaults to the matched occurrence. Use ``requires="lexical"`` to
    accept input without current, valid typed binding evidence.
    """
    _id_component(local_id)
    if requires not in ("typed", "lexical"):
        raise ValueError("validation rule requires must be 'typed' or 'lexical'")

    def decorate(function: _Function) -> _Function:
        if type(function) is not FunctionType or _RULE in vars(function):
            raise TypeError("validation_rule requires an undecorated Python function")
        vars(function)[_RULE] = (local_id, requires)
        return function

    return decorate


def _declaration(function: object) -> tuple[str, _Prerequisite] | None:
    return vars(function).get(_RULE) if type(function) is FunctionType else None


@dataclass(frozen=True, slots=True)
class ExtensionRule:
    """Data-only declaration of a rule, its provenance and prerequisites.

    ``selector`` is ``None`` for a whole-document check. The qualified ID
    combines the collection, revision and local rule ID and identifies the
    logical rule across selectors; a rule applied to several shapes may have
    one entry per distinct selector sharing this qualified ID.
    """

    local_id: str
    collection: str
    revision: str
    requires: _Prerequisite
    selector: ExtensionSelector | None

    @property
    def qualified_id(self) -> str:
        """The revision-qualified ID, suitable for exact policy selections."""
        return f"{self.collection}@{self.revision}#{self.local_id}"


@dataclass(frozen=True, slots=True)
class _Rule:
    spec: ExtensionRule
    function: Callable[[Any], Any]
    registration: int | None


def _make_rule(
    function: Callable[..., object],
    origin: tuple[str, str],
    selector: ExtensionSelector | None,
    registration: int | None,
) -> _Rule:
    declaration = _declaration(function)
    if declaration is None:
        raise TypeError("for_document requires a @validation_rule-decorated function")
    local_id, requires = declaration
    return _Rule(ExtensionRule(local_id, *origin, requires, selector), function, registration)


def _mixin_rules(
    mixin: type, origin: tuple[str, str], selector: ExtensionSelector, index: int
) -> Iterator[_Rule]:
    for owner in _mro(mixin)[:-1]:
        for name, member in _class_dict(owner).items():
            if name != "__pyxsd_validate__" and _declaration(member) is not None:
                yield _make_rule(cast(FunctionType, member), origin, selector, index)


class ExtensionValidationIncompleteError(PyXSDError):
    """A selected required evaluation could not establish an effective verdict.

    The originating ``validation`` and rule-stage ``report`` are retained
    when the document's gate raises the exception.
    """

    def __init__(self, *args: object, validation: ExtensionValidation | None = None) -> None:
        super().__init__(*args)
        self.validation = validation
        self.report = None if validation is None else validation.report


@dataclass(frozen=True, slots=True)
class ExtensionValidation:
    """Base verdict, separate findings, and the selected effective gate.

    ``base_valid`` is ``None`` without a base grammar. ``rules_valid`` is
    ``None`` when disabled, incomplete without a proven violation, or stale.
    ``report`` retains the rule-stage evidence, even if stale; consult
    ``current`` before using it for the current document. Its counts include
    retained and suppressed issues, including operational diagnostics.
    ``required_incomplete`` distinguishes a mandatory evaluation that
    blocks the gate in either reporting mode from an optional check whose
    incomplete result remains visible in ``status``.
    """

    base_valid: bool | None
    base_report: ValidationReport | None
    report: ValidationReport
    policy: ExtensionPolicy
    _status: Literal["disabled", "complete", "incomplete"]
    violation_count: int = 0
    matched_count: int = 0
    evaluated_count: int = 0
    _is_current: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    required_incomplete: bool = False

    @property
    def current(self) -> bool:
        """Whether the result still describes the document revision."""
        return self._is_current is None or self._is_current()

    @property
    def status(self) -> Literal["disabled", "complete", "incomplete", "stale"]:
        """Completion of the additive stage, independently of its verdict."""
        return self._status if self.current else "stale"

    @property
    def complete(self) -> bool:
        """Whether enabled checks completed on the current document."""
        return self.status == "complete"

    @property
    def rules_valid(self) -> bool | None:
        """Whether all completed rules passed; a proven violation is false."""
        status = self.status
        if status == "stale":
            return None
        if self.violation_count:
            return False
        return True if status == "complete" else None

    @property
    def effective_valid(self) -> bool | None:
        """The effective verdict; ``None`` means inapplicable or unestablished."""
        if self.base_valid is False:
            return False
        if not self.current:
            return None
        enforce = self.policy.extension_validation == "enforce"
        if enforce and self.violation_count:
            return False
        if self.required_incomplete:
            return None
        return True if enforce else self.base_valid

    def require_valid(self) -> None:
        """Apply this policy's explicit validation gate.

        :raises ~pyxsd.ValidationError: The base failed, or an enforced
            rule returned a violation.
        :raises ExtensionValidationIncompleteError: Evidence is stale or a
            mandatory evaluation could not complete.
        """
        if self.base_valid is False:
            raise ValidationError(
                "the document did not pass base validation",
                cast(ValidationReport, self.base_report),
            )
        if not self.current:
            raise ExtensionValidationIncompleteError(
                "extension validation is stale; revalidate", validation=self
            )
        if self.policy.extension_validation == "enforce" and self.violation_count:
            raise ValidationError("the document did not pass extension validation", self.report)
        if self.required_incomplete:
            raise ExtensionValidationIncompleteError(
                "extension validation is incomplete", validation=self
            )


class _ValidationOwner:
    """Shared read surface; loaders attach results only after binding."""

    __slots__ = ("_extension_location_token", "_extension_policy", "_extension_result")

    _extension_policy: ExtensionPolicy
    _extension_result: ExtensionValidation
    _extension_location_token: object

    def _location_token(self) -> object:
        token = getattr(self, "_extension_location_token", None)
        if token is None:
            token = self._extension_location_token = object()
        return token

    def _extension_base_report(self) -> ValidationReport | None:
        return None

    def _extension_freshness(self) -> Callable[[], bool]:
        scalar_policy = getattr(self, "_types", None)
        return lambda: getattr(self, "_types", None) is scalar_policy

    def _inherit_stale_validation(self, original: _ValidationOwner) -> None:
        result = getattr(original, "_extension_result", None)
        self._extension_policy = getattr(original, "_extension_policy", _OFF)
        if result is not None:
            self._extension_result = replace(result, _is_current=lambda: False)

    @property
    def validation(self) -> ExtensionValidation:
        """The combined validation result, with a separate additive report."""
        result = getattr(self, "_extension_result", None)
        if result is not None:
            return result
        base = self._extension_base_report()
        return ExtensionValidation(
            None if base is None else not base.has_errors,
            base,
            ValidationReport(),
            getattr(self, "_extension_policy", _OFF),
            "disabled",
        )


def _extension_inventory(
    inventory: ExtensionInventory,
    snapshot: ExtensionSnapshot,
    policy: ExtensionPolicy,
    indices: Iterable[int],
) -> ExtensionInventory:
    matched = set(indices)
    rules = tuple(
        replace(rule.spec, selector=inventory.selectors[rule.registration])
        for rule in snapshot._rules
        if policy.extension_validation != "off"
        and rule.registration is not None
        and rule.registration in matched
        and _selected(rule.spec, policy)
    )
    operations = []
    for operation in inventory.operations:
        collection, revision = snapshot._origins[operation.registration]
        if policy.allows_operation(
            operation.name,
            collection=f"{collection}@{revision}",
            receiver=operation.selector.receiver,
        ):
            operations.append(operation)
    return replace(
        inventory,
        operations=tuple(operations),
        rules=rules,
        prerequisites=tuple(dict.fromkeys(rule.requires for rule in rules)),
    )


def _matches_id(rule: ExtensionRule, ids: tuple[str, ...]) -> bool:
    receiver = "document" if rule.selector is None else rule.selector.receiver
    key = f"{rule.collection}@{rule.revision}"
    return any(value in ids for value in _member_identifiers("rule", rule.local_id, receiver, key))


def _selected(rule: ExtensionRule, policy: ExtensionPolicy) -> bool:
    collection_key = f"{rule.collection}@{rule.revision}"
    return policy._allows_collection(collection_key) and not _matches_id(rule, policy.exclude)


def _required_rules(
    rules: tuple[_Rule, ...], policy: ExtensionPolicy
) -> dict[str, ExtensionRule | None]:
    required: dict[str, ExtensionRule | None] = {}
    for requested in policy.rule_ids:
        matched_specs = [rule.spec for rule in rules if _matches_id(rule.spec, (requested,))]
        keys = {spec.qualified_id for spec in matched_specs}
        if not keys:
            required[requested] = None
            continue
        if len(keys) != 1:
            choices = ", ".join(sorted(keys))
            raise ValueError(
                f"ambiguous required validation rule {requested!r}; use one of {choices}"
            )
        (key,) = keys
        selected_specs = [spec for spec in matched_specs if _selected(spec, policy)]
        if not selected_specs:
            raise ValueError(f"required validation rule {key!r} cannot be excluded")
        required[key] = selected_specs[0]
    return required


def _attach_validation(
    document: _ValidationOwner,
    snapshot: ExtensionSnapshot | None,
    policy: ExtensionPolicy,
    *,
    typed: bool = False,
) -> None:
    document._extension_policy = policy
    if policy.extension_validation == "off":
        return
    base = document._extension_base_report()
    base_valid = None if base is None else not base.has_errors
    declared = () if snapshot is None else snapshot._rules
    required = _required_rules(declared, policy)
    rules = tuple(rule for rule in declared if _selected(rule.spec, policy))
    report = ValidationReport(
        max_issues=_MAX_FINDINGS if base is None or base._max_issues is None else base._max_issues,
        max_message_bytes=_MAX_EVIDENCE_BYTES,
    )
    runner = _RuleRunner(document, policy, report, typed and base_valid is True, required)
    current = None
    if rules or policy.rule_ids:
        current = document._extension_freshness()
        runner.run(rules)
    report._set_diagnostics_complete(report.suppressed_count == 0)
    document._extension_result = ExtensionValidation(
        base_valid,
        base,
        report,
        policy,
        "incomplete" if runner.incomplete else "complete",
        runner.violations,
        runner.matched_count,
        runner.evaluated_count,
        current,
        runner.required_incomplete,
    )


class _RuleRunner:
    def __init__(
        self,
        document: Any,
        policy: ExtensionPolicy,
        report: ValidationReport,
        typed: bool,
        required: dict[str, ExtensionRule | None],
    ) -> None:
        self.document = document
        self.policy = policy
        self.report = report
        self.typed = typed
        self.incomplete = False
        self.required_incomplete = False
        self.required = required
        self.violations = 0
        self.matched_count = 0
        self.evaluated_count = 0

    def run(self, rules: tuple[_Rule, ...]) -> None:
        grouped: dict[int, list[_Rule]] = {}
        for rule in rules:
            if rule.registration is not None:
                grouped.setdefault(rule.registration, []).append(rule)
        matched: set[str] = set()
        root = self._root_location()
        for selections, location in self._occurrences(grouped):
            seen: set[str] = set()
            for rule, receiver in selections:
                identity = rule.spec.qualified_id
                if identity not in seen:
                    self._run_one(rule, receiver, location)
                    seen.add(identity)
            matched.update(seen)
        for rule in rules:
            if rule.registration is None and rule.spec.qualified_id not in matched:
                self._run_one(rule, self.document, root)
                matched.add(rule.spec.qualified_id)
        for required, spec in self.required.items():
            if required in matched:
                continue
            self.incomplete = True
            self.required_incomplete = True
            message = (
                f"Unknown required rule {required!r}"
                if spec is None
                else f"Required rule {required!r} has no proven occurrence"
            )
            details: dict[str, object] = (
                {
                    "rule": required,
                    "policy": self.policy.extension_validation,
                    "status": "unavailable",
                }
                if spec is None
                else self._details(spec, "unavailable")
            )
            self.report._add_issue(
                ValidationIssue(
                    IssueSeverity.WARNING,
                    "extension-rule-unavailable",
                    message,
                    phase=_PHASE,
                    details=details,
                )
            )

    def _root_location(self) -> IssueLocation | None:
        from pyxsd.extension_views import _name, _native_location, _xml_location

        doc = self.document
        if not hasattr(doc, "root"):
            return _native_location(doc, "", document_index=getattr(doc, "index", None))
        if doc.root is None:
            return None
        return _xml_location(doc, doc.root, (PathStep(_name(doc, doc.root), 1),))

    def _occurrences(
        self, grouped: dict[int, list[_Rule]]
    ) -> Iterator[tuple[Iterator[tuple[_Rule, object]], IssueLocation]]:
        if not grouped:
            return
        if hasattr(self.document, "root"):
            yield from self._xml_occurrences(grouped)
        else:
            yield from self._native_occurrences(grouped)

    def _xml_occurrences(
        self, grouped: dict[int, list[_Rule]]
    ) -> Iterator[tuple[Iterator[tuple[_Rule, object]], IssueLocation]]:
        from pyxsd.extension_views import _children, _name, _new_view, _xml_location

        doc = self.document
        selection = doc._xml_extensions

        def children(nodes: Iterable[Any], parent: tuple[PathStep, ...]) -> Iterator[Any]:
            counts: dict[str, int] = {}
            for node in nodes:
                name = _name(doc, node)
                index = counts[name] = counts.get(name, 0) + 1
                yield node, (*parent, PathStep(name, index))

        stack = [children((doc.root,), ())] if doc.root is not None else []
        attribute_rules = selection.snapshot.binding == "xsd" and any(
            rule.spec.selector is not None and rule.spec.selector.receiver == "direct"
            for rules in grouped.values()
            for rule in rules
        )
        while stack:
            item = next(stack[-1], None)
            if item is None:
                stack.pop()
                continue
            node, path = item
            direct = (
                selection.direct_matches_for(node)
                if selection.snapshot.binding == "xml"
                else selection.direct_matches(type(node))
            )
            viewed = selection.matches(path)
            indices = sorted(grouped.keys() & {*direct, *viewed})
            if indices:
                view = _new_view(doc, node, path) if grouped.keys() & set(viewed) else None
                location = _xml_location(doc, node, path) if view is None else view.location
                yield (
                    (
                        (rule, node if index in direct else view)
                        for index in indices
                        for rule in grouped[index]
                    ),
                    location,
                )
            if attribute_rules:
                yield from self._xsd_attributes(node, path, grouped)
            stack.append(children(_children(node), path))

    def _xsd_attributes(
        self, node: Any, path: tuple[PathStep, ...], grouped: dict[int, list[_Rule]]
    ) -> Iterator[tuple[Iterator[tuple[_Rule, object]], IssueLocation]]:
        from pyxsd.extension_views import _xml_location

        doc = self.document
        for descriptor in node.descAttributes().values():
            value = vars(node).get(descriptor._storageKey())
            indices = grouped.keys() & set(doc._xml_extensions.direct_matches(type(value)))
            if not indices:
                continue
            name = type(node)._instance_name_of(descriptor, is_attribute=True)
            location = replace(_xml_location(doc, node, path), attribute=name, span=None)
            if doc.locate(location).status == "attribute":
                yield (
                    ((rule, value) for index in sorted(indices) for rule in grouped[index]),
                    location,
                )

    def _native_occurrences(
        self, grouped: dict[int, list[_Rule]]
    ) -> Iterator[tuple[Iterator[tuple[_Rule, object]], IssueLocation]]:
        from pyxsd.extension_views import AppliedSchema

        doc = self.document
        selection = doc._native_extensions
        pointers = set()
        applications: set[AppliedSchema] = set()
        for index in grouped:
            selector = selection.snapshot.registrations[index].selector
            if selector.kind == "for_pointer":
                pointers.add(selector.arguments[0])
            else:
                applications.add(AppliedSchema(*selector.arguments))
        if applications and self.typed:
            doc._check_alias_expansion()
            for pointer in doc._occurrence_pointers():
                applied, _ = doc._schema_applications_at(pointer)
                if applications.intersection(applied):
                    pointers.add(pointer)
        for pointer in _ordered_pointers(doc, pointers):
            view = doc.view_at(pointer)
            indices = selection.matches(doc, pointer)
            yield (
                ((rule, view) for index in indices for rule in grouped.get(index, ())),
                view.location,
            )

    def _run_one(self, rule: _Rule, receiver: object, location: IssueLocation | None) -> None:
        self.matched_count += 1
        if rule.spec.requires == "typed" and not self.typed:
            self._failure(
                rule.spec, location, "blocked", "Current valid typed evidence is unavailable"
            )
            return
        try:
            for finding in rule.function(receiver):
                normalized = self._normalize(rule.spec, finding, location)
                self.report._add_issue(normalized)
                self.violations += normalized.severity is IssueSeverity.ERROR
            self.evaluated_count += 1
        except Exception as exc:
            self._failure(rule.spec, location, "error", f"{type(exc).__name__}: {exc}")

    def _details(self, rule: ExtensionRule, status: str) -> dict[str, object]:
        return {
            "rule": rule.local_id,
            "collection": rule.collection,
            "revision": rule.revision,
            "policy": self.policy.extension_validation,
            "status": status,
        }

    def _failure(
        self, rule: ExtensionRule, location: IssueLocation | None, status: str, message: str
    ) -> None:
        self.incomplete = True
        if rule.qualified_id in self.required or (
            rule.selector is not None and rule.selector.required
        ):
            self.required_incomplete = True
        self.report._add_issue(
            ValidationIssue(
                IssueSeverity.WARNING if status == "blocked" else IssueSeverity.ERROR,
                f"extension-rule-{status}",
                message,
                phase=_PHASE,
                location=location,
                location_precision="exact" if location is not None else "unknown",
                details=self._details(rule, status),
            )
        )

    def _normalize(
        self, rule: ExtensionRule, finding: object, default: IssueLocation | None
    ) -> ValidationIssue:
        if not isinstance(finding, ValidationIssue):
            raise TypeError("a rule must return ValidationIssue values")
        if (
            not isinstance(finding.severity, IssueSeverity)
            or not isinstance(finding.code, str)
            or not finding.code.strip()
            or not isinstance(finding.message, str)
            or (finding.element is not None and not isinstance(finding.element, str))
            or finding.location_precision not in ("unknown", "exact", "container", "component")
        ):
            raise TypeError("invalid rule finding fields")
        location = default if finding.location is None else self._location(finding.location)
        related = tuple(self._location(item) for item in finding.related_locations)
        details = finding.details if finding.details is not None else {}
        if not isinstance(details, dict):
            raise TypeError("rule finding details must be a dictionary")
        for key in ("link", "guidance"):
            if key in details and not isinstance(details[key], str):
                raise TypeError(f"rule finding {key} must be text")
        annotations = ("expected", "observed", "link", "guidance")
        normalized = _bounded_evidence(
            {key: value for key, value in details.items() if key not in annotations}
        )
        assert isinstance(normalized, dict)
        normalized.update(
            {key: _bounded_evidence(details[key]) for key in annotations if key in details}
        )
        normalized.update(self._details(rule, "finding"))
        source_index = getattr(self.document, "source_index", None)
        if source_index is not None:
            byte_spans = []
            for occurrence in (location, *related[:_MAX_RELATED]):
                span = (
                    source_index.span(occurrence.path)
                    if occurrence is not None and occurrence.attribute is None
                    else None
                )
                byte_spans.append(None if span is None else [span.start, span.end])
            normalized["source_byte_spans"] = byte_spans
        if len(related) > _MAX_RELATED:
            normalized["related_locations_total"] = len(related)
        constraint = finding.constraint
        if constraint is not None:
            if not isinstance(constraint, ConstraintInfo) or not isinstance(constraint.kind, str):
                raise TypeError("invalid rule finding constraint")
            constraint = ConstraintInfo(
                constraint.kind,
                _bounded_evidence(constraint.expected),
                _bounded_evidence(constraint.actual),
            )
        precision = finding.location_precision
        if location is None:
            precision = "unknown"
        elif precision == "unknown":
            precision = "exact"
        return replace(
            finding,
            phase=_PHASE,
            location=location,
            location_precision=precision,
            related_locations=related[:_MAX_RELATED],
            details=normalized,
            constraint=constraint,
        )

    def _location(self, location: IssueLocation) -> IssueLocation:
        from pyxsd.extension_views import _address

        doc = self.document
        if not isinstance(location, IssueLocation) or (
            location._owner is not None and location._owner is not doc._location_token()
        ):
            raise ValueError("foreign rule finding location")
        try:
            if isinstance(location, DataLocation):
                canonical = doc.view_at(location.pointer).location
                if getattr(location, "document_index", None) != canonical.document_index:
                    raise ValueError("foreign stream member")
            else:
                canonical = doc.view_at(_address(location.path)).location
                if location.attribute is not None:
                    lookup = doc.locate(location)
                    if lookup.status != "attribute":
                        raise ValueError("missing attribute")
                    canonical = replace(canonical, attribute=location.attribute, span=None)
            if location.source == canonical.source:
                return canonical
        except (AttributeError, KeyError, ValueError) as exc:
            raise ValueError("foreign or unresolved rule finding location") from exc
        raise ValueError("foreign rule finding source")


def _bounded_evidence(value: object) -> object:
    normalized = _diagnostic_value(value)
    encoded = json.dumps(normalized, ensure_ascii=True, allow_nan=False)
    return {"truncated": True} if len(encoded) > _MAX_EVIDENCE_BYTES else normalized


def _ordered_pointers(document: Any, pointers: set[str]) -> Iterator[str]:
    """Visit selected paths in native document order without expanding aliases."""
    from pyxsd.schemaless.data_pointers import _pointer_token

    positions: dict[int, dict[object, int]] = {}
    ordered: list[tuple[tuple[int, ...], str]] = []
    for pointer in pointers:
        try:
            document._select(pointer)
        except ValueError:
            continue
        value = document._value
        ranks = []
        for raw in pointer.split("/")[1:]:
            segment = _pointer_token(raw, pointer)
            if isinstance(value, dict):
                position = positions.get(id(value))
                if position is None:
                    position = positions[id(value)] = {key: i for i, key in enumerate(value)}
                ranks.append(position[segment])
                value = value[segment]
            else:
                index = int(segment)
                ranks.append(index)
                value = value[index]
        ordered.append((tuple(ranks), pointer))
    for _, pointer in sorted(ordered):
        yield pointer
