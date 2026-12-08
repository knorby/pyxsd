"""Source-aware XPath 3.1 selectors over immutable pipeline snapshots."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import ClassVar, Literal

from pyxsd.locations import PathStep
from pyxsd.pipeline.documents import Occurrence, OccurrenceSet, PipelineDocument
from pyxsd.pipeline.errors import SelectionError
from pyxsd.xdm import XdmItem
from pyxsd.xdm.nodes import XdmNode
from pyxsd.xpath.engine import CompiledExpression, XPathEngine, XPathStaticContext
from pyxsd.xpath.environment import ExpressionEnvironment, Focus

__all__ = ["XPathSelector"]

_ADAPTER_ID = "pyxsd.xpath-selector"
_CARDINALITIES = ("one", "one_or_more", "zero_or_one", "zero_or_more")
_ON_EMPTY = ("allow", "skip", "error")
_NAMESPACE_REASON = "err:XPST0081"


def _checked_expression(expression: str) -> str:
    if not isinstance(expression, str):
        raise TypeError("expression must be a string")
    return str.__str__(expression)


def _checked_namespaces(namespaces: Mapping[str, str] | None) -> Mapping[str, str]:
    if namespaces is None:
        return MappingProxyType({})
    if not isinstance(namespaces, Mapping):
        raise TypeError("namespaces must be a mapping of strings to strings or None")
    copied: dict[str, str] = {}
    for prefix, uri in namespaces.items():
        if not isinstance(prefix, str) or not isinstance(uri, str):
            raise TypeError("namespaces must be a mapping of strings to strings or None")
        prefix = str.__str__(prefix)
        uri = str.__str__(uri)
        if not prefix or not uri:
            raise TypeError("namespaces must map non-empty prefixes to non-empty URIs")
        copied[prefix] = uri
    return MappingProxyType(copied)


def _checked_choice(value: str, name: str, accepted: tuple[str, ...]) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    value = str.__str__(value)
    if value not in accepted:
        choices = ", ".join(repr(choice) for choice in accepted)
        raise ValueError(f"{name} must be one of {choices}")
    return value


def _config_digest(
    expression: str, namespaces: Mapping[str, str], cardinality: str, on_empty: str
) -> str:
    payload = json.dumps(
        [
            _ADAPTER_ID,
            expression,
            sorted(namespaces.items()),
            cardinality,
            on_empty,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8", errors="surrogatepass")).hexdigest()


def _cardinality_allows(cardinality: str, count: int) -> bool:
    if cardinality == "one":
        return count == 1
    if cardinality == "one_or_more":
        return count >= 1
    if cardinality == "zero_or_one":
        return count <= 1
    return True


def _node_path(node: XdmNode) -> tuple[PathStep, ...] | None:
    current: XdmNode | None = node
    while current is not None:
        location = current.source_location()
        if location is not None:
            return location.path
        current = current.parent
    return None


@dataclass(frozen=True, slots=True, init=False)
class XPathSelector:
    """A compiled standalone XPath 3.1 expression bound to source snapshots.

    Use :meth:`compile` to parse the expression once and freeze its namespace
    context. Evaluation runs against the exact XDM snapshot supplied at call
    time and returns one :class:`~pyxsd.pipeline.documents.Occurrence` per
    selected item, carrying the document's provenance, node identity, and
    structured source path where one exists.

    The selector exposes no implicit documents, collections, text resources,
    variables, base URI, or XSLT host functions.
    """

    expression: str
    namespaces: Mapping[str, str] = field(hash=False)
    cardinality: str
    on_empty: str
    _engine: XPathEngine = field(repr=False, compare=False)
    _static_context: XPathStaticContext = field(repr=False, compare=False)
    _compiled: CompiledExpression = field(repr=False, compare=False)
    _config_digest: str = field(repr=False)

    adapter_id: ClassVar[str] = _ADAPTER_ID

    def __init__(
        self,
        expression: str,
        *,
        namespaces: Mapping[str, str] | None = None,
        cardinality: Literal["one", "one_or_more", "zero_or_one", "zero_or_more"] = (
            "zero_or_more"
        ),
        on_empty: Literal["allow", "skip", "error"] = "allow",
    ) -> None:
        expression = _checked_expression(expression)
        bindings = _checked_namespaces(namespaces)
        checked_cardinality = _checked_choice(cardinality, "cardinality", _CARDINALITIES)
        checked_on_empty = _checked_choice(on_empty, "on_empty", _ON_EMPTY)
        engine = XPathEngine("3.1", xslt_functions=False)
        static_context = XPathStaticContext(namespaces=bindings)
        try:
            compiled = engine.compile(expression, static_context)
        except Exception as exc:
            reason = "namespace" if getattr(exc, "code", None) == _NAMESPACE_REASON else "compile"
            raise SelectionError(
                f"cannot compile XPath expression {expression!r}: {exc}",
                reason=reason,
                expression=expression,
            ) from exc
        object.__setattr__(self, "expression", expression)
        object.__setattr__(self, "namespaces", bindings)
        object.__setattr__(self, "cardinality", checked_cardinality)
        object.__setattr__(self, "on_empty", checked_on_empty)
        object.__setattr__(self, "_engine", engine)
        object.__setattr__(self, "_static_context", static_context)
        object.__setattr__(self, "_compiled", compiled)
        object.__setattr__(
            self,
            "_config_digest",
            _config_digest(expression, bindings, checked_cardinality, checked_on_empty),
        )

    @classmethod
    def compile(
        cls,
        expression: str,
        *,
        namespaces: Mapping[str, str] | None = None,
        cardinality: Literal["one", "one_or_more", "zero_or_one", "zero_or_more"] = (
            "zero_or_more"
        ),
        on_empty: Literal["allow", "skip", "error"] = "allow",
    ) -> XPathSelector:
        """Parse and freeze one XPath 3.1 expression.

        :raises TypeError: If the expression or a literal argument is not a
            string, or the namespace bindings are not non-empty strings.
        :raises ValueError: If ``cardinality`` or ``on_empty`` is a string
            outside its accepted literal set.
        :raises ~pyxsd.pipeline.errors.SelectionError: If the engine rejects the expression, including an
            empty source (``reason="compile"``) or an unbound namespace prefix
            (``reason="namespace"``).
        """
        return cls(
            expression,
            namespaces=namespaces,
            cardinality=cardinality,
            on_empty=on_empty,
        )

    @property
    def config_digest(self) -> str:
        """The SHA-256 digest of this selector's canonical configuration."""
        return self._config_digest

    def evaluate(self, document: PipelineDocument, *, action_id: str) -> OccurrenceSet:
        """Evaluate the expression once per snapshot item and collect occurrences.

        The snapshot is read from *document* at the call. Each item is the
        focus of one evaluation, with its 1-based position and the snapshot
        size. Results are concatenated in snapshot order and then checked
        against ``on_empty`` and ``cardinality``.

        :raises TypeError: If *document* is not an exact
            :class:`~pyxsd.pipeline.documents.PipelineDocument` or *action_id*
            is not a non-empty string.
        :raises ~pyxsd.pipeline.errors.SelectionError: If no item was selected under
            ``on_empty="error"`` or the cardinality rule was violated.
        """
        if type(document) is not PipelineDocument:
            raise TypeError("document must be a PipelineDocument")
        if not isinstance(action_id, str):
            raise TypeError("action_id must be a non-empty string")
        action_id = str.__str__(action_id)
        if not action_id:
            raise TypeError("action_id must be a non-empty string")

        snapshot = document.xdm
        selected: list[XdmItem] = []
        if snapshot:
            environment = ExpressionEnvironment()
            size = len(snapshot)
            for position, item in enumerate(snapshot, start=1):
                focus = Focus.singleton(item, position=position, size=size)
                selected.extend(self._engine.evaluate(self._compiled, environment, focus=focus))

        if not selected:
            if self.on_empty == "error":
                raise SelectionError(
                    f"XPath expression {self.expression!r} selected no items "
                    "and on_empty is 'error'",
                    reason="empty",
                    expression=self.expression,
                    action_id=action_id,
                )
            if self.on_empty == "skip":
                return OccurrenceSet(())

        if not _cardinality_allows(self.cardinality, len(selected)):
            raise SelectionError(
                f"XPath expression {self.expression!r} selected {len(selected)} item(s); "
                f"cardinality {self.cardinality!r} does not allow that count",
                reason="cardinality",
                expression=self.expression,
                action_id=action_id,
                expected=self.cardinality,
                actual=len(selected),
            )

        occurrences = []
        for ordinal, item in enumerate(selected):
            if isinstance(item, XdmNode):
                node_id = item.node_id
                path = _node_path(item)
            else:
                node_id = None
                path = None
            occurrences.append(
                Occurrence(
                    item,
                    action_id,
                    document.provenance,
                    ordinal,
                    node_id,
                    path,
                )
            )
        return OccurrenceSet(occurrences)
