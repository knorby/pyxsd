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

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, cast
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import NamespaceBindings, NamespaceContext

if TYPE_CHECKING:
    from pyxsd.nvdl.extensions import ExtensionAction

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
    "SimpleAction",
    "SimpleContext",
    "SimpleMessage",
    "SimpleMode",
    "SimpleNvdlScript",
    "SimpleOption",
    "SimpleRule",
    "SimpleTrigger",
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


_OPTION_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")
_BAD_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _validate_option_name(name: str) -> str:
    """Return *name* when it is an absolute URI, else raise :exc:`ValueError`.

    Shared by the parser (which converts the failure into a located script
    error) and by programmatic loader option normalization, so both paths
    enforce the same absolute-option-URI contract.  Relative references,
    scheme-only values, whitespace/control characters, and malformed
    authorities are rejected.

    :raises ValueError: *name* is not an absolute URI.
    """
    if not name or any(
        character.isspace() or ord(character) < 32 or character == "\\" for character in name
    ):
        raise ValueError(f"option name must be an absolute URI: {name!r}")
    try:
        parts = urlsplit(name)
        # Force authority validation: urlsplit defers port errors until access.
        _ = parts.port
    except ValueError:
        raise ValueError(f"option name must be an absolute URI: {name!r}") from None
    if _OPTION_SCHEME_RE.fullmatch(parts.scheme) is None or not (parts.path or parts.netloc):
        raise ValueError(f"option name must be an absolute URI: {name!r}")
    if _BAD_PERCENT_ESCAPE_RE.search(name) is not None:
        raise ValueError(f"option name must be an absolute URI: {name!r}")
    return name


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
    ``inline_context`` is the parser-owned live namespace context keyed to
    the owned inline-element copy, preserving descendant rebindings that
    the root snapshot cannot express; it is ``None`` for other payloads
    and hand-built references.  Identity equality is used because element
    payloads have no value equality; structural identity belongs to
    digests computed by the schema loader.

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
    inline_context: NamespaceContext | None = None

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
    mode usages; ``contexts`` and ``extensions`` preserve authored order.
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
    extensions: tuple[ExtensionAction, ...] = ()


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


@dataclass(frozen=True, slots=True)
class SimpleTrigger:
    """A ``trigger`` element in simple syntax: split sections at the names."""

    ns: str
    name_list: tuple[str, ...]
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class SimpleMessage:
    """A ``message`` element in simple syntax: text plus optional ``xml:lang``.

    Simplification removes every other qualified attribute, so ``text`` and
    ``language`` are the only content a simple message carries.
    """

    text: str
    language: str | None = None
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class SimpleOption:
    """An ``option`` element in simple syntax, with ``must_support`` defaulted."""

    name: str
    arg: str | None = None
    must_support: bool = False
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class SimpleContext:
    """A ``context`` element in simple syntax, with ``use_mode`` defaulted."""

    path: ContextPath
    use_mode: str
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class SimpleAction:
    """One action in simple syntax.

    ``kind`` is ``validate``, ``attach``, ``attachPlaceholder``, or
    ``unwrap``; ``allow`` and ``reject`` have been lowered to ``validate``
    actions carrying predefined inline schemas.  ``schema`` is present only
    on ``validate`` and retains the shared :class:`SchemaReference` type.
    ``use_mode`` is always present: simplification defaults a missing value
    from the ancestor mode. ``extensions`` is backend metadata and does not
    participate in dispatch.
    """

    kind: str
    use_mode: str
    schema: SchemaReference | None = None
    messages: tuple[SimpleMessage, ...] = ()
    options: tuple[SimpleOption, ...] = ()
    contexts: tuple[SimpleContext, ...] = ()
    location: IssueLocation | None = None
    extensions: tuple[ExtensionAction, ...] = ()


@dataclass(frozen=True, slots=True)
class SimpleRule:
    """A ``namespace`` or ``anyNamespace`` rule in simple syntax.

    ``match`` is the single token ``"elements"`` or ``"attributes"`` and
    ``wild_card`` is defaulted on ``namespace`` rules; both are ``None`` on
    ``anyNamespace`` rules where they do not apply.
    """

    kind: str
    match: str
    namespace_uri: str | None = None
    wild_card: str | None = None
    actions: tuple[SimpleAction, ...] = ()
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class SimpleMode:
    """A named ``mode`` element in simple syntax: flattened, split rules."""

    name: str
    rules: tuple[SimpleRule, ...] = ()
    location: IssueLocation | None = None


@dataclass(frozen=True, slots=True)
class SimpleNvdlScript:
    """A simplified NVDL script: the only input to dispatch.

    ``modes`` maps mode names to their flattened rules and is read-only.
    ``identity`` is the SHA-256 digest of the canonical semantic values
    (start mode, triggers, and modes with their rules, actions, messages,
    options, contexts, schema references, and post-actions); source locations, source
    names, and annotations never contribute, so equivalent scripts share an
    identity.
    """

    start_mode: str
    modes: Mapping[str, SimpleMode]
    triggers: tuple[SimpleTrigger, ...] = ()
    location: IssueLocation | None = None
    base_uri: str | None = None
    source: str | None = None
    _identity: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "modes", MappingProxyType(dict(self.modes)))
        object.__setattr__(self, "_identity", _script_identity(self))

    @property
    def identity(self) -> str:
        """The SHA-256 digest over this script's canonical semantic values."""
        return self._identity


def _schema_value(reference: SchemaReference) -> tuple:
    """The canonical semantic value of one schema reference."""
    if reference.uri is not None:
        payload: tuple = ("reference", reference.uri)
    elif reference.text is not None:
        payload = ("inline-text", reference.text)
    else:
        payload = (
            "inline-element",
            reference.inline_name,
            _element_value(cast(ET.Element, reference.element)),
        )
    context = None
    if reference.namespace_context is not None:
        context = tuple(sorted(reference.namespace_context.as_dict().items()))
    frames = None
    if reference.inline_context is not None:
        frames = tuple(
            tuple(sorted(reference.inline_context.bindings_for(node).items()))
            for node in cast(ET.Element, reference.element).iter()
        )
    return (payload, reference.schema_type, reference.base_uri, context, frames)


def _element_value(root: ET.Element) -> tuple:
    """The canonical structural value of an inline schema element tree.

    Attribute order never contributes; text, tails, and child order do.
    Comments and processing instructions keep their text under a marker
    derived from the node kind.  The walk is iterative so deeply nested
    payloads cannot exhaust the Python call stack.
    """

    def header(element: ET.Element) -> tuple:
        tag = element.tag
        name = tag if isinstance(tag, str) else f"!{getattr(tag, '__name__', type(tag).__name__)}"
        return (name, tuple(sorted(element.attrib.items())), element.text or "")

    # Frames are [element, next_child_index, accumulated_parts].
    stack: list[list] = [[root, 0, [header(root)]]]
    while stack:
        frame = stack[-1]
        element, index, parts = frame[0], frame[1], frame[2]
        if index < len(element):
            frame[1] = index + 1
            child = element[index]
            stack.append([child, 0, [header(child)]])
        else:
            value = tuple(parts)
            stack.pop()
            if stack:
                stack[-1][2].append((value, element.tail or ""))
            else:
                return (value, element.tail or "")
    raise AssertionError("unreachable")  # pragma: no cover


def _action_value(action: SimpleAction) -> tuple:
    schema = None if action.schema is None else _schema_value(action.schema)
    messages = tuple((m.text, m.language) for m in action.messages)
    options = tuple((o.name, o.arg, o.must_support) for o in action.options)
    contexts = tuple(
        (
            tuple((a.rooted, a.names) for a in c.path.alternatives),
            c.use_mode,
        )
        for c in action.contexts
    )
    value = (action.kind, action.use_mode, schema, messages, options, contexts)
    # Extension values omit location from their repr, like the fields above.
    return (*value, action.extensions) if action.extensions else value


def _script_identity(script: SimpleNvdlScript) -> str:
    """SHA-256 over the script's canonical semantic values."""
    modes = tuple(
        (
            name,
            tuple(
                (
                    rule.kind,
                    rule.namespace_uri,
                    rule.wild_card,
                    rule.match,
                    tuple(_action_value(action) for action in rule.actions),
                )
                for rule in script.modes[name].rules
            ),
        )
        for name in sorted(script.modes)
    )
    triggers = tuple((t.ns, t.name_list) for t in script.triggers)
    value = (script.start_mode, triggers, modes)
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()
