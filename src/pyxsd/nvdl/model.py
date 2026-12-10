"""Immutable full-syntax NVDL values.

The parser produces these frozen values without simplifying mode structure,
defaulting attributes, or fetching referenced schemas; the simplifier and
the schema loader consume them unchanged.  Every node retains its source
location, and schema references retain their effective base URI and in-scope
namespace bindings so QName-valued inline schema content resolves exactly as
authored.  Foreign annotations permitted by the grammar are preserved for
the simplifier's annotation-removal pass.

:class:`SchemaReference` is the single reference type shared by full and
simple actions.  Exactly one payload is present: ``uri`` for a referenced
schema, ``text`` for inline text, or ``element`` for inline foreign-element
content (whose Clark name is ``inline_name``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Literal
from xml.etree import ElementTree as ET

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import NamespaceBindings

__all__ = [
    "ContextPath",
    "ContextPathAlternative",
    "ForeignAnnotations",
    "FullAction",
    "FullContext",
    "FullMessage",
    "FullMode",
    "FullNvdlScript",
    "FullOption",
    "FullRule",
    "FullTrigger",
    "NvdlLimits",
    "SchemaReference",
]


@dataclass(frozen=True, slots=True)
class NvdlLimits:
    """Positive-integer budgets for NVDL compilation and dispatch.

    Every field is inclusive: observing exactly the configured value succeeds
    and the next unit raises :class:`~pyxsd.nvdl.NvdlLimitError`.
    ``max_script_elements`` bounds the elements in one script document and is
    charged while parsing; the remaining budgets bound simplification,
    schema loading, sectioning, interpretations, and candidates in later
    stages.  ``max_candidate_elements`` is the cumulative synthesized
    element total for one dispatch.
    """

    max_script_elements: int = 10_000
    max_modes: int = 1_000
    max_sections: int = 100_000
    max_interpretations: int = 10_000
    max_candidates: int = 10_000
    max_candidate_elements: int = 1_000_000
    max_schema_resources: int = 1_000
    max_schema_depth: int = 16

    def __post_init__(self) -> None:
        for limit in fields(self):
            value = getattr(self, limit.name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{limit.name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class ForeignAnnotations:
    """Foreign attributes and elements the full grammar permits on a node.

    ``attributes`` maps expanded attribute names to values in authored order
    and is read-only.  ``elements`` holds the foreign element subtrees in
    authored order; the parser stores detached copies, so later mutation of
    a caller-built input tree cannot change a parsed script.
    """

    attributes: Mapping[str, str] = field(default_factory=dict)
    elements: tuple[ET.Element, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "attributes", MappingProxyType(dict(self.attributes)))


@dataclass(frozen=True, slots=True)
class ContextPathAlternative:
    """One ``|``-separated context-path alternative.

    ``rooted`` records a leading ``/``; ``names`` holds the local-name steps
    from the section toward the descendant the context applies to.
    """

    rooted: bool
    names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ContextPath:
    """A parsed context ``path`` value: one or more alternatives."""

    alternatives: tuple[ContextPathAlternative, ...]


@dataclass(frozen=True, slots=True)
class FullMessage:
    """A ``message`` attribute or element, preserved before simplification.

    ``language`` is the ``xml:lang`` value of a message element and ``space``
    its validated ``xml:space`` value; ``base_uri`` is the authored
    ``xml:base`` value.  ``foreign_attributes`` holds the remaining
    non-XML foreign attributes of a message element.
    """

    text: str
    language: str | None = None
    space: str | None = None
    base_uri: str | None = None
    foreign_attributes: Mapping[str, str] = field(default_factory=dict)
    location: IssueLocation | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "foreign_attributes",
            MappingProxyType(dict(self.foreign_attributes)),
        )


@dataclass(frozen=True, slots=True)
class FullOption:
    """An ``option`` element: ``name``, optional ``arg``, and ``must_support``.

    ``must_support`` is ``None`` when the attribute is absent; simplification
    defaults it to ``False``.
    """

    name: str
    arg: str | None = None
    must_support: bool | None = None
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True, eq=False)
class SchemaReference:
    """One schema payload shared by full and simple ``validate`` actions.

    Exactly one of ``uri``, ``text``, or ``element`` is present.
    ``schema_type`` is the media type authored on the action (``None`` when
    absent; simplification propagates a top-level ``schemaType``).
    ``base_uri`` is the effective base URI at the schema reference, computed
    from inherited ``xml:base`` values before annotation removal.
    ``namespace_context`` is the immutable in-scope binding snapshot at the
    inline element or referencing action.  ``inline_name`` is the Clark name
    of an inline element payload.  ``annotations`` holds the foreign
    attributes authored on a ``schema`` element, preserved for the
    simplifier's annotation-removal pass; its ``elements`` are always empty.
    Identity equality is used because element payloads have no value
    equality; structural identity belongs to digests computed by the schema
    loader.

    :raises ValueError: When zero or several payloads are present.
    """

    uri: str | None = None
    text: str | None = None
    element: ET.Element | None = None
    inline_name: str | None = None
    schema_type: str | None = None
    base_uri: str | None = None
    namespace_context: NamespaceBindings | None = None
    location: IssueLocation | None = None
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)

    def __post_init__(self) -> None:
        present = (self.uri is not None) + (self.text is not None) + (self.element is not None)
        if present != 1:
            raise ValueError("a schema reference needs exactly one of uri, text, or element")

    @property
    def kind(self) -> Literal["reference", "inline-text", "inline-element"]:
        """The payload kind: ``"reference"``, ``"inline-text"``, or ``"inline-element"``."""
        if self.uri is not None:
            return "reference"
        if self.element is not None:
            return "inline-element"
        return "inline-text"


@dataclass(frozen=True, slots=True)
class FullMode:
    """A ``mode`` element in any position (top-level, included, or nested).

    ``name`` is ``None`` for included and nested modes that author none.
    ``included_modes`` and ``rules`` preserve authored order within each
    kind; the grammar requires included modes to precede rules.
    """

    name: str | None = None
    included_modes: tuple[FullMode, ...] = ()
    rules: tuple[FullRule, ...] = ()
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class FullContext:
    """A ``context`` element: a path plus its own mode usage."""

    path: ContextPath
    use_mode: str | None = None
    nested_mode: FullMode | None = None
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class FullAction:
    """One action element (``validate`` through ``cancelNestedActions``).

    ``schema`` is present only on ``validate``.  ``messages`` includes a
    message authored as an attribute, followed by message elements in
    authored order.  ``use_mode`` and ``nested_mode`` are mutually exclusive
    mode usages; ``contexts`` preserves authored order.
    """

    kind: str
    schema: SchemaReference | None = None
    messages: tuple[FullMessage, ...] = ()
    options: tuple[FullOption, ...] = ()
    use_mode: str | None = None
    nested_mode: FullMode | None = None
    contexts: tuple[FullContext, ...] = ()
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class FullRule:
    """A ``namespace`` or ``anyNamespace`` rule.

    ``namespace_uri`` is the ``ns`` value (possibly the empty string) for a
    ``namespace`` rule and ``None`` for ``anyNamespace``.  ``match`` is the
    authored token sequence or ``None`` when absent.
    """

    kind: str
    namespace_uri: str | None = None
    wild_card: str | None = None
    match: tuple[str, ...] | None = None
    actions: tuple[FullAction, ...] = ()
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class FullTrigger:
    """A ``trigger`` element: split sections at the named local names."""

    ns: str
    name_list: tuple[str, ...]
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class FullNvdlScript:
    """A parsed full-syntax NVDL script, before any simplification.

    Either ``rules`` (direct rules with no ``startMode``) or ``modes`` with
    ``start_mode`` is populated, matching the grammar's two top-level
    alternatives.  ``base_uri`` is the effective base URI of the ``rules``
    element and ``source`` its canonical source name when one exists.
    """

    schema_type: str | None = None
    start_mode: str | None = None
    triggers: tuple[FullTrigger, ...] = ()
    rules: tuple[FullRule, ...] = ()
    modes: tuple[FullMode, ...] = ()
    annotations: ForeignAnnotations = field(default_factory=ForeignAnnotations)
    location: IssueLocation | None = None
    base_uri: str | None = None
    source: str | None = None
