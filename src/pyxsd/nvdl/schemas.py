"""NVDL candidate-schema loading, language detection, and closure.

:class:`NvdlSchemaLoader` resolves :class:`~pyxsd.nvdl.model.SchemaReference`
values into immutable :class:`SchemaInput` values, detects each schema
language, negotiates the options offered to the selected candidate
adapter, and caches immutable compiled entries under complete keys.

Named references are read through the effective resource policy exactly as
the resource-policy contract requires: ``read(source, base=..., purpose=
"schema")`` followed by ``parse(data, context)`` for XML detection.
Inline text and already-parsed inline elements receive no synthetic read.
When a catalog or verified store is configured, one composed
:class:`~pyxsd.catalog.CatalogResourcePolicy` is built in the constructor
and serves the root and every transitive read, preserving chain-aware
reauthorization of cached records.  A ``catalog:`` reference resolves its
record metadata through the catalog first — a schema record through the
resource it names — and, when the action carries no ``schemaType``, the
resolved resource record's ``media_type`` drives language detection.
Without a caller policy, only local
references are read and parsing uses
:meth:`~pyxsd.xml_policy.XmlParserPolicy.strict` with explicit XML limits;
strict overrides are never combined with a caller policy.  Both paths
reject DTD and external-entity declarations and perform no implicit
network access.

Before a compiled entry is cached or returned, native XSD and RELAX NG
compilation must pass ``require_valid()``: readable but semantically
invalid schemas raise :class:`~pyxsd.nvdl.NvdlSchemaError` with the
reference chain and are never a candidate-invalid verdict.  Inline XSD
compiles from its retained element, namespace bindings, and base URI;
stream-based roots use a named in-memory stream whose name is the
inherited base, so relative includes and QName-valued content keep their
context without re-reading the root through the policy.
"""

from __future__ import annotations

import copy
import hashlib
import io
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from xml.etree import ElementTree as ET

from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.exceptions import PyXSDError, ValidationError
from pyxsd.locations import IssueLocation
from pyxsd.media_types import DTD_MEDIA_TYPES
from pyxsd.media_types import RNC_MEDIA_TYPES as _SHARED_RNC_MEDIA_TYPES
from pyxsd.media_types import XML_MEDIA_TYPES as _SHARED_XML_MEDIA_TYPES
from pyxsd.namespaces import (
    XML_NS,
    XSD_NS,
    NamespaceBindings,
    NamespaceContext,
    local_name,
    namespace_of,
    parse_with_namespaces,
)
from pyxsd.nvdl.adapters import CandidateAdapterRegistry, default_candidate_adapter_registry
from pyxsd.nvdl.constants import (
    PREDEFINED_SCHEMA_NS,
    RELAXNG_COMPACT_LEGACY_MEDIA_TYPE,
    STRUCTURE_NS,
    XML_MEDIA_TYPE,
)
from pyxsd.nvdl.errors import NvdlDiagnostic, NvdlLimitError, NvdlSchemaError, NvdlScriptError
from pyxsd.nvdl.model import (
    FullOption,
    NvdlLimits,
    SchemaReference,
    SimpleOption,
    _element_value,
    _validate_option_name,
)
from pyxsd.pipeline.errors import CapabilityUnavailable, Remediation
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    ResourcePolicyError,
    policy_compilation,
    reject_parser_override,
)
from pyxsd.resource_refs import MEMORY_SOURCE, require_local_reference, resolve_reference
from pyxsd.writers.xml_tag_writer import _escape_attribute, _escape_text
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

if TYPE_CHECKING:
    from pyxsd.catalog import Catalog, VerifiedResourceStore, XmlCatalogResolver
    from pyxsd.dtd.schema import DTDSchema
    from pyxsd.pipeline.documents import PipelineDocument

__all__ = [
    "CandidateContext",
    "CompiledCandidateSchema",
    "NvdlSchemaLoader",
    "SchemaContext",
    "SchemaInput",
    "SchemaResourceIdentity",
]

_RELAXNG_NS = "http://relaxng.org/ns/structure/1.0"
_SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"

#: Languages recognized from a schema document's root namespace.
_LANGUAGE_BY_NAMESPACE = {
    XSD_NS: "xsd",
    _RELAXNG_NS: "relaxng",
    _SCHEMATRON_NS: "schematron",
    STRUCTURE_NS: "nvdl",
    PREDEFINED_SCHEMA_NS: "predefined",
}

#: Shared with association language evidence: one normalized table decides
#: which media types are generic XML and which declare RELAX NG compact
#: syntax (including the ``application/x-rnc`` alias).
_XML_MEDIA_TYPES = _SHARED_XML_MEDIA_TYPES
_RNC_MEDIA_TYPES = _SHARED_RNC_MEDIA_TYPES

# The no-policy strict budget, matching the values the script parser uses.
_STRICT_XML_LIMITS = XmlLimits(max_bytes=16 * 1024 * 1024, max_depth=256)

_MEDIA_TYPE_TOKEN = r"[0-9A-Za-z!#$%&'*+\-.^_`{|}~]+"
_MEDIA_TYPE_RE = re.compile(rf"{_MEDIA_TYPE_TOKEN}/{_MEDIA_TYPE_TOKEN}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


class _NamedBytesIO(io.BytesIO):
    """An in-memory byte stream carrying its source identity as ``name``."""

    def __init__(self, content: bytes, name: str) -> None:
        super().__init__(content)
        self.name = name


def _root_uri(tag: str | None) -> str | None:
    """The namespace URI of a Clark name, or ``None`` for a plain name."""
    if tag is None:
        return None
    return namespace_of(tag)


def _language_for_namespace(uri: str | None) -> str | None:
    """The detected language for a root namespace URI, if registered."""
    if uri is None:
        return None
    return _LANGUAGE_BY_NAMESPACE.get(uri)


def _declaration_spelling(prefix: str) -> str:
    """The XML attribute spelling of one namespace declaration."""
    return "xmlns" if prefix == "" else f"xmlns:{prefix}"


def _bound_prefix(frame: Mapping[str, str], uri: str, *, attribute: bool) -> str | None:
    """An existing prefix bound to *uri*, preferring an authored spelling.

    Attributes never use the default namespace, so *attribute* excludes
    the empty prefix.  The frame preserves parse order, so the first
    authored binding for a URI wins without inventing a prefix.
    """
    for prefix, bound in frame.items():
        if bound != uri:
            continue
        if prefix == "" and attribute:
            continue
        return prefix
    return None


def _fresh_prefix(frame: Mapping[str, str], declarations: Mapping[str, str]) -> str:
    """A deterministic generated prefix that collides with no binding."""
    index = 0
    while True:
        prefix = f"ns{index}"
        if prefix not in frame and prefix not in declarations:
            return prefix
        index += 1


def _transfer_context(
    source: ET.Element, copied: ET.Element, context: NamespaceContext
) -> NamespaceContext:
    """Re-key *context*'s per-element frames onto a deepcopy of *source*."""
    transferred = NamespaceContext()
    for original, duplicate in zip(source.iter(), copied.iter(), strict=True):
        transferred.record(duplicate, dict(context.bindings_for(original)))
    transferred.root_bindings = dict(context.bindings_for(source))
    return transferred


def _serialize_element(
    element: ET.Element,
    bindings: NamespaceBindings | None,
    context: NamespaceContext | None = None,
) -> bytes:
    """Serialize an inline element with inherited bindings declared.

    With a live *context*, declarations are emitted on the elements that
    own each frame so descendant rebindings keep their inner URIs;
    otherwise the flat *bindings* snapshot is declared at the root only.

    The writer chooses lexical names from the recorded frames and
    generates a prefix only for a namespace no authored prefix names.
    Generated prefixes therefore never collide with an authored
    ``ns0``-style prefix (ElementTree's writer ignores manually declared
    ``xmlns:*`` attributes and can emit the same name twice).  Expanded
    names, frames, authored prefixes, text, tails, comments, and
    processing instructions are otherwise preserved, and the input tree
    is never mutated.
    """
    output: list[str] = ["<?xml version='1.0' encoding='utf-8'?>\n"]
    operations: list[tuple[str, object, dict[str, str]]] = [("node", element, {})]
    while operations:
        kind, payload, inherited = operations.pop()
        if kind == "text" or kind == "tail":
            output.append(_escape_text(payload))
            continue
        if kind == "close":
            output.append(f"</{payload}>")
            continue
        node = cast(ET.Element, payload)
        if node.tag is ET.Comment:
            output.append(f"<!--{node.text or ''}-->")
            continue
        if node.tag is ET.ProcessingInstruction:
            output.append(f"<?{node.text or ''}?>")
            continue
        if context is not None:
            target = dict(context.bindings_for(node))
        elif node is element and bindings is not None:
            target = dict(bindings.as_dict())
        else:
            target = dict(inherited)
        declarations: dict[str, str] = {}
        for prefix, uri in target.items():
            if prefix == "xml":
                continue
            if inherited.get(prefix) == uri:
                continue
            if prefix == "" and uri == "" and "" not in inherited:
                continue
            declarations[prefix] = uri
        if "" in inherited and not target.get("") and inherited.get(""):
            declarations[""] = ""
        frame = dict(target)
        attributes = dict(node.attrib)
        for name in tuple(attributes):
            if name == "xmlns":
                frame[""] = attributes.pop(name)
                declarations[""] = frame[""]
            elif name.startswith("xmlns:"):
                declared_prefix = name.split(":", 1)[1]
                frame[declared_prefix] = attributes.pop(name)
                declarations[declared_prefix] = frame[declared_prefix]
        tag = node.tag
        assert isinstance(tag, str)
        namespace_uri = namespace_of(tag)
        local = local_name(tag)
        if namespace_uri is None:
            lexical_name = local
            if frame.get(""):
                declarations[""] = ""
                frame[""] = ""
        elif namespace_uri == XML_NS:
            lexical_name = f"xml:{local}"
        else:
            element_prefix = _bound_prefix(frame, namespace_uri, attribute=False)
            if element_prefix is None:
                element_prefix = _fresh_prefix(frame, declarations)
                frame[element_prefix] = namespace_uri
                declarations[element_prefix] = namespace_uri
            lexical_name = f"{element_prefix}:{local}" if element_prefix else local
        attribute_values: list[tuple[str, str]] = []
        for name, value in attributes.items():
            attribute_uri = namespace_of(name)
            if attribute_uri is None:
                lexical_attribute = name
            elif attribute_uri == XML_NS:
                lexical_attribute = f"xml:{local_name(name)}"
            else:
                attribute_prefix = _bound_prefix(frame, attribute_uri, attribute=True)
                if attribute_prefix is None:
                    attribute_prefix = _fresh_prefix(frame, declarations)
                    frame[attribute_prefix] = attribute_uri
                    declarations[attribute_prefix] = attribute_uri
                lexical_attribute = f"{attribute_prefix}:{local_name(name)}"
            attribute_values.append((lexical_attribute, value))
        output.append(f"<{lexical_name}")
        for prefix, declared_uri in declarations.items():
            output.append(f' {_declaration_spelling(prefix)}="{_escape_attribute(declared_uri)}"')
        for name, value in attribute_values:
            output.append(f' {name}="{_escape_attribute(value)}"')
        if node.text is None and not len(node):
            output.append("/>")
            continue
        output.append(">")
        operations.append(("close", lexical_name, {}))
        for child in reversed(list(node)):
            operations.append(("tail", child.tail or "", {}))
            operations.append(("node", child, frame))
        if node.text:
            operations.append(("text", node.text, {}))
        continue
    return "".join(output).encode("utf-8")


def _compact_namespace_declarations(content: bytes) -> tuple[frozenset[str], bool]:
    """Return authored prefix declarations and whether a default exists.

    The native compact lexer supplies the token stream, so declaration-like
    text in comments, documentation comments, or quoted strings is one opaque
    token and cannot suppress inherited bindings.  Only the actual
    ``namespace prefix = ...`` and ``default namespace [prefix] = ...``
    preamble productions count.
    """
    from pyxsd.relaxng.compact.lexer import TokenKind, lex_compact
    from pyxsd.relaxng.limits import BudgetCounter

    tokens = lex_compact(
        content,
        source_id=MEMORY_SOURCE,
        budget=BudgetCounter("compile"),
    )
    prefixes: set[str] = set()
    default = False
    index = 0
    while index < len(tokens) - 1:
        token = tokens[index]
        if token.kind is TokenKind.KEYWORD and token.value == "namespace":
            # The grammar uses this keyword only for a declaration; the next
            # token is the authored prefix (or EOF in malformed input, which
            # native compilation reports after this streaming step).
            prefixes.add(tokens[index + 1].value)
            index += 3
            continue
        if token.kind is TokenKind.KEYWORD and token.value == "datatypes":
            # ``datatypes prefix = literal`` is another preamble production.
            # A literal may concatenate segments with ``~``; comments and
            # whitespace are absent from the native token stream.
            index += 3
            while index < len(tokens) - 1 and tokens[index].kind is TokenKind.LITERAL_SEGMENT:
                index += 1
                if (
                    index < len(tokens) - 1
                    and tokens[index].kind is TokenKind.SYMBOL
                    and tokens[index].value == "~"
                ):
                    index += 1
                    continue
                break
            continue
        if token.kind is TokenKind.KEYWORD and token.value == "default":
            first = min(index + 2, len(tokens) - 1)
            if tokens[first].kind is TokenKind.SYMBOL and tokens[first].value == "=":
                default = True
                index = first + 1
            else:
                prefixes.add(tokens[first].value)
                default = True
                index = first + 2
            continue
        break
    return frozenset(prefixes), default


def _compact_stream_bytes(content: bytes, bindings: NamespaceBindings | None) -> bytes:
    """Prepend inherited namespace declarations a compact text does not own."""
    if bindings is None:
        return content
    declared, default_declared = _compact_namespace_declarations(content)
    lines: list[str] = []
    for prefix, uri in bindings.as_dict().items():
        if prefix == "xml":
            continue
        escaped = uri.replace("\\", "\\\\").replace('"', '\\"')
        if prefix == "":
            if default_declared:
                continue
            lines.append(f'default namespace = "{escaped}"')
        else:
            if prefix in declared:
                continue
            lines.append(f'namespace {prefix} = "{escaped}"')
    if not lines:
        return content
    return ("\n".join(lines) + "\n").encode("utf-8") + content


@dataclass(frozen=True, slots=True)
class SchemaResourceIdentity:
    """One resource in a loader closure.

    ``location`` is the resolved alias the resource was read through (the
    authored ``catalog:`` URI for catalog references), ``digest`` is the
    SHA-256 of its bytes or, for inline element payloads, of its canonical
    structural content, ``language`` is the detected language, and
    ``parents`` is the flattened root-first chain of ancestor identities
    for nested loads.  ``media_type`` records the authored or inferred
    media type when one is known.

    :raises TypeError: ``parents`` holds a non-identity value.
    :raises ValueError: ``location`` or ``language`` is empty, or
        ``digest`` is not 64 lowercase hexadecimal digits.
    """

    location: str
    digest: str
    language: str
    parents: tuple[SchemaResourceIdentity, ...] = ()
    media_type: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.location, str) or not self.location.strip():
            raise ValueError("location must be a non-empty string")
        if not isinstance(self.digest, str) or _DIGEST_RE.fullmatch(self.digest) is None:
            raise ValueError("digest must contain exactly 64 lowercase hexadecimal digits")
        if not isinstance(self.language, str) or not self.language:
            raise ValueError("language must be a non-empty string")
        parents = tuple(self.parents)
        for parent in parents:
            if not isinstance(parent, SchemaResourceIdentity):
                raise TypeError("parents must contain SchemaResourceIdentity values")
        object.__setattr__(self, "parents", parents)

    @property
    def chain(self) -> tuple[SchemaResourceIdentity, ...]:
        """The ancestor chain followed by this identity, root first."""
        return (*self.parents, self)


@dataclass(frozen=True, slots=True, eq=False)
class SchemaInput:
    """One loaded schema ready for a candidate adapter.

    ``identity`` is the closure identity computed by the loader.
    ``content`` holds the bytes to stream to native engines: the exact
    read bytes for referenced schemas, and for inline-text stream
    languages the parsed root serialized with inherited bindings declared
    (the identity digest still covers the authored text); ``element`` holds the retained or
    policy-parsed root element for XML payloads and is the only payload
    for inline-element XSD.  ``namespace_context`` is the immutable
    binding snapshot in scope at the payload and ``parsed_context`` the
    live parser context for parsed XML roots.  ``base_uri`` is the
    effective base for this schema's relative resources: the document's
    canonical source for referenced schemas, the inherited base for
    inline payloads.  ``location`` is the script occurrence.  At least
    one of ``content`` and ``element`` must be present.

    :raises ValueError: Neither ``content`` nor ``element`` is present.
    """

    identity: SchemaResourceIdentity
    language: str
    content: bytes | None = None
    element: ET.Element | None = None
    media_type: str | None = None
    namespace_context: NamespaceBindings | None = None
    parsed_context: NamespaceContext | None = None
    base_uri: str | None = None
    location: IssueLocation | None = None
    diagnostics: tuple[NvdlDiagnostic, ...] = ()

    def __post_init__(self) -> None:
        if self.content is None and self.element is None:
            raise ValueError("a schema input needs content bytes or an element")
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))

    def open_stream(self) -> io.BytesIO:
        """Return a named in-memory stream over this schema's bytes.

        The stream name is ``base_uri`` when present — the canonical
        verified source for referenced schemas, the inherited base for
        inline payloads — falling back to the identity location, so
        relative resources resolve as authored.  Inline elements
        serialize with their inherited namespace bindings declared;
        compact text gains declarations for inherited prefixes it does
        not already declare.
        """
        if self.content is not None:
            if self.language == "relaxng-compact":
                data = _compact_stream_bytes(self.content, self.namespace_context)
            else:
                data = self.content
        else:
            data = _serialize_element(
                cast(ET.Element, self.element), self.namespace_context, self.parsed_context
            )
        name = self.base_uri if self.base_uri is not None else self.identity.location
        return _NamedBytesIO(data, name)


@dataclass(frozen=True, slots=True)
class SchemaContext:
    """The loading context offered to a candidate adapter's ``compile``.

    ``resource_policy`` is the effective policy (the caller's policy, the
    composed catalog policy, or ``None``); ``xml_policy`` and
    ``xml_limits`` carry the strict no-policy posture and must never be
    combined with a policy.  ``options`` are the normalized options the
    action offered, ``depth`` is this load's 1-based nesting depth, and
    ``parents`` is the flattened ancestor identity chain.  :meth:`load_nested`
    delegates to the bound loader so nested NVDL schemas share this
    loader's closure, cache, and budgets.

    :raises ValueError: A resource policy is combined with XML overrides.
    :raises ValueError: From :meth:`load_nested` when no loader is bound.
    """

    loader: NvdlSchemaLoader | None = field(default=None, repr=False)
    resource_policy: ResourcePolicy | None = None
    xml_policy: XmlParserPolicy | None = None
    xml_limits: XmlLimits | None = None
    catalog: Catalog | None = None
    resource_store: VerifiedResourceStore | None = None
    uri_resolver: XmlCatalogResolver | None = None
    registry: CandidateAdapterRegistry | None = None
    limits: NvdlLimits = field(default_factory=NvdlLimits)
    options: tuple[SimpleOption, ...] = ()
    attribute_mode: bool = False
    depth: int = 0
    parents: tuple[SchemaResourceIdentity, ...] = ()

    def __post_init__(self) -> None:
        reject_parser_override(self.resource_policy, self.xml_policy, self.xml_limits)
        object.__setattr__(self, "options", tuple(self.options))
        object.__setattr__(self, "parents", tuple(self.parents))

    def load_nested(
        self,
        reference: SchemaReference,
        *,
        attribute_mode: bool = False,
        options: Iterable[SimpleOption | FullOption] = (),
    ) -> CompiledCandidateSchema:
        """Load a nested schema through the bound loader and shared closure."""
        if self.loader is None:
            raise ValueError("this schema context is not bound to a loader")
        return self.loader.load(reference, attribute_mode=attribute_mode, options=options)


@dataclass(frozen=True, slots=True)
class CandidateContext:
    """The validation context offered to a candidate adapter's ``validate``.

    ``compiled`` is the selected compiled entry; the resource-policy
    posture fields mirror the posture the entry was compiled under and
    must never combine a policy with XML overrides.  ``attribute_mode``
    records whether the candidate is an attribute-section candidate.
    ``original_document`` retains the authoritative original
    ``PipelineDocument`` concrete candidate adapters derive candidate
    inputs from; it defaults to ``None`` so existing fake adapters remain
    constructible without it, while every concrete adapter requires it.

    :raises TypeError: ``original_document`` is not a ``PipelineDocument``.
    :raises ValueError: A resource policy is combined with XML overrides.
    """

    compiled: CompiledCandidateSchema
    attribute_mode: bool = False
    resource_policy: ResourcePolicy | None = None
    xml_policy: XmlParserPolicy | None = None
    xml_limits: XmlLimits | None = None
    limits: NvdlLimits = field(default_factory=NvdlLimits)
    loader: NvdlSchemaLoader | None = field(default=None, repr=False)
    depth: int = 0
    parents: tuple[SchemaResourceIdentity, ...] = ()
    original_document: PipelineDocument | None = None

    def __post_init__(self) -> None:
        reject_parser_override(self.resource_policy, self.xml_policy, self.xml_limits)
        object.__setattr__(self, "parents", tuple(self.parents))
        if self.original_document is not None:
            from pyxsd.pipeline.documents import PipelineDocument

            if type(self.original_document) is not PipelineDocument:
                raise TypeError("original_document must be a PipelineDocument or None")


@dataclass(frozen=True, slots=True, eq=False)
class CompiledCandidateSchema:
    """One immutable compiled candidate schema.

    ``identity`` is the closure identity of the source resource,
    ``schema`` the (possibly attribute-rewritten) input that was compiled,
    ``effective_options`` the read-only option values the adapter actually
    applied, ``diagnostics`` the detection and negotiation warnings in
    deterministic order, and ``native`` the adapter's compiled native
    object when it supplied one, otherwise the loader's native gate
    result.  The policy posture
    fields record how transitive resources must be read at candidate
    validation time, and ``cache_key`` is the complete loader cache key.

    :raises ValueError: ``adapter_id`` or ``language`` is empty, or a
        resource policy is combined with XML overrides.
    """

    identity: SchemaResourceIdentity
    adapter_id: str
    language: str
    schema: SchemaInput
    effective_options: Mapping[str, str | None] = field(default_factory=dict)
    native: object | None = None
    diagnostics: tuple[NvdlDiagnostic, ...] = ()
    attribute_mode: bool = False
    resource_policy: ResourcePolicy | None = None
    xml_policy: XmlParserPolicy | None = None
    xml_limits: XmlLimits | None = None
    cache_key: tuple[object, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.adapter_id, str) or not self.adapter_id:
            raise ValueError("adapter_id must be a non-empty string")
        if not isinstance(self.language, str) or not self.language:
            raise ValueError("language must be a non-empty string")
        reject_parser_override(self.resource_policy, self.xml_policy, self.xml_limits)
        object.__setattr__(
            self, "effective_options", MappingProxyType(dict(self.effective_options))
        )
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "cache_key", tuple(self.cache_key))

    @property
    def key(self) -> str:
        """The deterministic cache-key digest for this compiled entry."""
        material = (
            self.identity.location,
            self.identity.digest,
            self.language,
            self.attribute_mode,
            self.cache_key,
        )
        return hashlib.sha256(repr(material).encode("utf-8")).hexdigest()


OptionInput = SimpleOption | FullOption


def _normalize_options(
    options: Iterable[OptionInput],
) -> tuple[SimpleOption, ...]:
    """Normalize full/simple option values, defaulting ``mustSupport``.

    Every name must be an absolute URI, under the same validator the
    parser applies, so programmatic inputs are rejected before any read
    or adapter call.
    """
    normalized: list[SimpleOption] = []
    for option in options:
        if isinstance(option, SimpleOption):
            _validate_option_name(option.name)
            normalized.append(option)
        elif isinstance(option, FullOption):
            _validate_option_name(option.name)
            normalized.append(
                SimpleOption(
                    name=option.name,
                    arg=option.arg,
                    must_support=bool(option.must_support),
                    location=option.location,
                )
            )
        else:
            raise TypeError("options must contain SimpleOption or FullOption values")
    return tuple(normalized)


def _options_key(options: tuple[SimpleOption, ...]) -> tuple[tuple[str, bool, str, bool], ...]:
    """The canonical requested-options component of a cache key."""
    return tuple(
        sorted(
            (option.name, option.arg is not None, option.arg or "", option.must_support)
            for option in options
        )
    )


def _normalized_media(value: str | None, location: IssueLocation | None) -> str | None:
    """Strip and lowercase a media type, rejecting malformed values."""
    if value is None:
        return None
    stripped = value.strip().lower()
    if _MEDIA_TYPE_RE.fullmatch(stripped) is None:
        raise NvdlScriptError(
            f"malformed media type {value!r}",
            code="nvdl-invalid-media-type",
            location=location,
        )
    return stripped


def _legacy_rnc_warning(location: IssueLocation | None) -> NvdlDiagnostic:
    return NvdlDiagnostic(
        "nvdl-legacy-rnc-media-type",
        "media type application/x-rnc is the legacy RELAX NG compact spelling",
        location,
        severity="warning",
    )


class NvdlSchemaLoader:
    """Resolve, detect, compile, and cache candidate schemas.

    The constructor accepts the D3/D2 inputs: an optional underlying
    :class:`~pyxsd.resource_policy.ResourcePolicy`, an optional
    :class:`~pyxsd.catalog.Catalog` with a
    :class:`~pyxsd.catalog.VerifiedResourceStore`, an optional
    :class:`~pyxsd.catalog.XmlCatalogResolver` for OASIS location
    resolution, the candidate adapter registry, and NVDL limits.
    Catalog or store compilation requires an explicit non-``None``
    underlying policy: the missing-policy case raises
    :class:`~pyxsd.catalog.CatalogDefinitionError` before any read,
    because the composed catalog policy needs callable ``read``/``parse``
    behavior.  A pre-composed ``CatalogResourcePolicy`` for the same
    catalog and store is reused instead of being wrapped twice.

    One loader owns one closure and one compiled cache.  Loads are
    sequential: nested loads made by an adapter during ``compile`` share
    the active stack, charge the depth and resource budgets, and record
    parent identities in the closure.

    :raises TypeError: An argument has the wrong type; a resolver lacks
        callable ``resolve_uri``/``resolve_system`` methods.
    :raises CatalogDefinitionError: A catalog or store is supplied
        without the explicit underlying policy, store, or catalog needed
        to compose the effective policy.
    """

    def __init__(
        self,
        *,
        resource_policy: ResourcePolicy | None = None,
        catalog: Catalog | None = None,
        resource_store: VerifiedResourceStore | None = None,
        uri_resolver: XmlCatalogResolver | None = None,
        registry: CandidateAdapterRegistry | None = None,
        limits: NvdlLimits | None = None,
    ) -> None:
        from pyxsd.catalog.policy import CatalogResourcePolicy
        from pyxsd.catalog.registry import Catalog as _Catalog

        if registry is None:
            registry = default_candidate_adapter_registry()
        elif not isinstance(registry, CandidateAdapterRegistry):
            raise TypeError("registry must be a CandidateAdapterRegistry or None")
        if limits is None:
            limits = NvdlLimits()
        elif not isinstance(limits, NvdlLimits):
            raise TypeError("limits must be an NvdlLimits value or None")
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
                effective = CatalogResourcePolicy(
                    catalog,
                    resource_policy,
                    store=resource_store,
                    location_resolver=uri_resolver,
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
        if isinstance(effective, CatalogResourcePolicy):
            catalog = effective.catalog
        self._registry = registry
        self._limits = limits
        self._effective_policy = effective
        self._catalog = catalog
        self._resource_store = resource_store
        self._uri_resolver = uri_resolver
        self._pre_resolve_oasis = uri_resolver is not None and not (
            isinstance(effective, CatalogResourcePolicy) and effective.location_resolver is not None
        )
        self._cache: dict[tuple[object, ...], CompiledCandidateSchema] = {}
        self._closure: dict[SchemaResourceIdentity, None] = {}
        self._active: list[SchemaResourceIdentity] = []

    @property
    def resource_policy(self) -> ResourcePolicy | None:
        """The effective policy serving every read of this loader."""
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
        """The configured OASIS location resolver, if any."""
        return self._uri_resolver

    @property
    def registry(self) -> CandidateAdapterRegistry:
        """The candidate adapter registry consulted by this loader."""
        return self._registry

    @property
    def limits(self) -> NvdlLimits:
        """The NVDL limits charged by this loader."""
        return self._limits

    @property
    def closure(self) -> tuple[SchemaResourceIdentity, ...]:
        """Successfully loaded identities in completion order.

        A nested child completes before its parent, so children precede
        the parents that loaded them; each identity's ``parents`` chain
        still records the full ancestry.
        """
        return tuple(self._closure)

    @property
    def cache_size(self) -> int:
        """The number of compiled entries in this loader's cache."""
        return len(self._cache)

    def load(
        self,
        reference: SchemaReference,
        *,
        attribute_mode: bool = False,
        options: Iterable[OptionInput] = (),
    ) -> CompiledCandidateSchema:
        """Load and compile the schema named by *reference*.

        ``options`` are the action's offered options (simple values, or
        full values whose absent ``mustSupport`` defaults to false).
        ``attribute_mode`` selects the adapter's attribute rewriting and
        is part of the cache key.  Equal references with equal options
        compile once; a resolved alias, changed bytes, language, option,
        or mode is a distinct entry.

        :raises TypeError: ``attribute_mode`` is not a bool, an option has
            the wrong type, or the adapter returns a wrong-typed result.
        :raises ValueError: The adapter raises it without options offered.
        :raises NvdlScriptError: The reference needs a media type or
            ``schemaType``, carries an unsupported fragment, or names a
            malformed media type.
        :raises NvdlSchemaError: The schema is unreadable, malformed XML,
            or fails native semantic compilation.
        :raises NvdlLimitError: ``max_schema_depth`` or
            ``max_schema_resources`` is exhausted.
        :raises CapabilityUnavailable: No adapter serves the detected
            language, or a required option is unsupported, mismatched, or
            unparseable.
        :raises ResourcePolicyError: The effective policy or the strict
            no-policy parser refuses a read or parse.
        """
        if type(attribute_mode) is not bool:
            raise TypeError("attribute_mode must be a bool")
        requested = _normalize_options(options)
        depth = len(self._active) + 1
        if depth > self._limits.max_schema_depth:
            raise NvdlLimitError(
                "schema-load",
                "max_schema_depth",
                self._limits.max_schema_depth,
                depth,
                location=reference.location,
            )
        schema = self._detect(reference)
        resource_key = (schema.identity.location, schema.identity.digest, schema.language)
        if any(
            (active.location, active.digest, active.language) == resource_key
            for active in self._active
        ):
            raise NvdlSchemaError(
                f"nested schema cycle detected at {schema.identity.location!r} "
                f"({schema.identity.language})",
                code="nvdl-schema-cycle",
                location=reference.location,
                chain=schema.identity.chain,
            )
        bindings_key: tuple[tuple[str, str], ...] = ()
        if reference.kind == "inline-text" and reference.namespace_context is not None:
            bindings_key = tuple(sorted(reference.namespace_context.as_dict().items()))
        cache_key: tuple[object, ...] = (
            schema.identity.location,
            schema.identity.digest,
            schema.language,
            attribute_mode,
            _options_key(requested),
            bindings_key,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            from pyxsd.dtd.schema import DTDSchema

            if not isinstance(cached.native, DTDSchema) or self._verify_dtd_dependencies(
                cached.native
            ):
                self._record_identity(schema.identity)
                return cached
        adapter = self._registry.require(schema.language)
        counted = self._counted_resource_keys()
        if resource_key not in counted and len(counted) >= self._limits.max_schema_resources:
            raise NvdlLimitError(
                "schema-load",
                "max_schema_resources",
                self._limits.max_schema_resources,
                len(counted) + 1,
                location=reference.location,
            )
        context = self._make_context(schema, requested, attribute_mode, depth)
        self._active.append(schema.identity)
        try:
            compile_input = schema
            if attribute_mode:
                compile_input = adapter.rewrite_attributes(schema)
                if not isinstance(compile_input, SchemaInput):
                    raise TypeError("rewrite_attributes() must return a SchemaInput")
            try:
                compiled = adapter.compile(compile_input, context)
            except CapabilityUnavailable:
                raise
            except ValueError as exc:
                if requested:
                    summary = "the candidate adapter could not parse an offered option argument"
                    raise CapabilityUnavailable(
                        "nvdl-option-argument-invalid",
                        summary,
                        capabilities=tuple(option.name for option in requested),
                        adapter_id=adapter.adapter_id,
                        remediation=Remediation(
                            summary,
                            adapter_id=adapter.adapter_id,
                            capabilities=tuple(option.name for option in requested),
                        ),
                    ) from exc
                raise
            if not isinstance(compiled, CompiledCandidateSchema):
                raise TypeError("compile() must return a CompiledCandidateSchema")
            native = self._native_gate(compile_input, compiled.native, schema.identity)
            warnings = [*schema.diagnostics, *compiled.diagnostics]
            effective_options = dict(compiled.effective_options)
            for option in requested:
                self._negotiate(adapter.adapter_id, option, effective_options, warnings)
            dtd_closure = self._dtd_dependencies(native, schema)
            final = replace(
                compiled,
                identity=schema.identity,
                adapter_id=adapter.adapter_id,
                language=schema.language,
                schema=compile_input,
                effective_options=effective_options,
                native=compiled.native if compiled.native is not None else native,
                diagnostics=tuple(warnings),
                attribute_mode=attribute_mode,
                resource_policy=self._effective_policy,
                xml_policy=None if self._effective_policy is not None else XmlParserPolicy.strict(),
                xml_limits=None if self._effective_policy is not None else _STRICT_XML_LIMITS,
                cache_key=(*cache_key, dtd_closure) if dtd_closure else cache_key,
            )
        finally:
            self._active.pop()
        self._cache[cache_key] = final
        self._record_identity(schema.identity)
        for identity in dtd_closure:
            self._record_identity(identity)
        return final

    # -- context and bookkeeping -----------------------------------------------------

    def _dtd_dependencies(
        self, native: object, schema: SchemaInput
    ) -> tuple[SchemaResourceIdentity, ...]:
        from pyxsd.dtd.schema import DTDSchema

        if not isinstance(native, DTDSchema):
            return ()
        parents = {native.dependencies[0].source_id: schema.identity}
        identities: list[SchemaResourceIdentity] = []
        counted = self._counted_resource_keys()
        for edge in native.dependencies[1:]:
            base = edge.reference.base_uri
            assert base is not None
            parent = parents[base]
            identity = SchemaResourceIdentity(
                edge.source_id, edge.sha256, "dtd", parent.chain, schema.media_type
            )
            depth = len(identity.chain)
            if depth > self._limits.max_schema_depth:
                raise NvdlLimitError(
                    "schema-load",
                    "max_schema_depth",
                    self._limits.max_schema_depth,
                    depth,
                    location=schema.location,
                )
            counted.add((identity.location, identity.digest, identity.language))
            if len(counted) > self._limits.max_schema_resources:
                raise NvdlLimitError(
                    "schema-load",
                    "max_schema_resources",
                    self._limits.max_schema_resources,
                    len(counted),
                    location=schema.location,
                )
            identities.append(identity)
            parents[edge.source_id] = identity
        return tuple(identities)

    def _verify_dtd_dependencies(self, native: DTDSchema) -> bool:
        from pyxsd.dtd.limits import _Budget
        from pyxsd.dtd.resources import _DTDResources

        reader = native._reader
        resources = _DTDResources(
            reader.resource_policy, reader.uri_resolver, _Budget(reader.limits, "grammar")
        )
        with policy_compilation(reader.resource_policy, root_read=False):
            for edge in native.dependencies[1:]:
                reference = edge.reference
                assert reference.system_id is not None and reference.base_uri is not None
                mapped = resources.mapping(
                    reference.public_id, reference.system_id, reference.base_uri
                )
                resources.read(mapped or reference.system_id, reference)
                if resources.dependencies[-1] != edge:
                    return False
        return True

    def _current_parents(self) -> tuple[SchemaResourceIdentity, ...]:
        if self._active:
            return self._active[-1].chain
        return ()

    def _make_context(
        self,
        schema: SchemaInput,
        requested: tuple[SimpleOption, ...],
        attribute_mode: bool,
        depth: int,
    ) -> SchemaContext:
        strict_posture = self._effective_policy is None
        return SchemaContext(
            loader=self,
            resource_policy=self._effective_policy,
            xml_policy=XmlParserPolicy.strict() if strict_posture else None,
            xml_limits=_STRICT_XML_LIMITS if strict_posture else None,
            catalog=self._catalog,
            resource_store=self._resource_store,
            uri_resolver=self._uri_resolver,
            registry=self._registry,
            limits=self._limits,
            options=requested,
            attribute_mode=attribute_mode,
            depth=depth,
            parents=schema.identity.parents,
        )

    def _counted_resource_keys(self) -> set[tuple[str, str, str]]:
        keys = {
            (identity.location, identity.digest, identity.language)
            for identity in (*self._closure, *self._active)
        }
        return keys

    def _record_identity(self, identity: SchemaResourceIdentity) -> None:
        self._closure.setdefault(identity, None)

    def _negotiate(
        self,
        adapter_id: str,
        option: SimpleOption,
        effective: dict[str, str | None],
        warnings: list[NvdlDiagnostic],
    ) -> None:
        """Apply one offered option against the adapter's effective values."""
        prefix = f"{option.location}: " if option.location is not None else ""
        if option.name not in effective:
            if option.must_support:
                summary = (
                    f"{prefix}option {option.name!r} is not supported by adapter {adapter_id!r}"
                )
                raise CapabilityUnavailable(
                    "nvdl-option-unsupported",
                    summary,
                    capabilities=(option.name,),
                    adapter_id=adapter_id,
                    remediation=Remediation(
                        summary, adapter_id=adapter_id, capabilities=(option.name,)
                    ),
                )
            warnings.append(
                NvdlDiagnostic(
                    "nvdl-option-ignored",
                    f"option {option.name!r} is not supported by adapter {adapter_id!r} "
                    "and is ignored",
                    option.location,
                    severity="warning",
                )
            )
            return
        if effective[option.name] != option.arg:
            if option.must_support:
                summary = (
                    f"{prefix}option {option.name!r} requires argument {option.arg!r} "
                    f"but adapter {adapter_id!r} applied {effective[option.name]!r}"
                )
                raise CapabilityUnavailable(
                    "nvdl-option-value-mismatch",
                    summary,
                    capabilities=(option.name,),
                    adapter_id=adapter_id,
                    remediation=Remediation(
                        summary, adapter_id=adapter_id, capabilities=(option.name,)
                    ),
                )
            warnings.append(
                NvdlDiagnostic(
                    "nvdl-option-value-mismatch",
                    f"option {option.name!r} requires argument {option.arg!r} "
                    f"but adapter {adapter_id!r} applied {effective[option.name]!r}",
                    option.location,
                    severity="warning",
                )
            )

    # -- detection ---------------------------------------------------------------------

    def _detect(self, reference: SchemaReference) -> SchemaInput:
        if reference.kind == "reference":
            return self._detect_reference(reference)
        if reference.kind == "inline-element":
            return self._detect_inline_element(reference)
        return self._detect_inline_text(reference)

    def _unknown_language(
        self, reference: SchemaReference, root_tag: str | None
    ) -> CapabilityUnavailable:
        subject = f"root element {root_tag!r}" if root_tag is not None else "schema"
        summary = f"no registered schema language recognizes {subject}"
        return CapabilityUnavailable(
            "nvdl-unknown-schema-language",
            summary,
            capabilities=(root_tag,) if root_tag is not None else (),
            remediation=Remediation(
                summary,
                capabilities=(root_tag,) if root_tag is not None else (),
                alternatives=tuple(sorted(a.adapter_id for a in self._registry.adapters)),
            ),
        )

    def _detect_reference(self, reference: SchemaReference) -> SchemaInput:
        uri = cast(str, reference.uri)
        if "#" in uri:
            raise NvdlScriptError(
                "fragment identifiers are not supported for NVDL schema references",
                code="nvdl-schema-fragment-unsupported",
                location=reference.location,
            )
        media = _normalized_media(reference.schema_type, reference.location)
        is_catalog = uri.startswith("catalog:")
        warnings: list[NvdlDiagnostic] = []
        if is_catalog:
            if self._catalog is None:
                summary = "a catalog: schema reference requires a configured Catalog"
                raise CapabilityUnavailable(
                    "nvdl-catalog-not-configured",
                    summary,
                    capabilities=("catalog",),
                    remediation=Remediation(summary, capabilities=("catalog",)),
                )
            # Metadata resolution only: resolving the record reads no content.
            # A SchemaRecord is read through the resource it names, never by
            # passing the schema record itself to the composed policy.
            from pyxsd.catalog.records import ResourceRecord, SchemaRecord

            record = self._catalog.resolve(uri)
            if isinstance(record, SchemaRecord):
                # Catalog loading guarantees a schema's resource names a
                # ResourceRecord, so the cast cannot hide a kind mismatch.
                record = cast(ResourceRecord, self._catalog.resolve(record.resource))
            elif not isinstance(record, ResourceRecord):
                raise CatalogDefinitionError(
                    "NVDL schema references require a schema or resource record; "
                    f"{record.id} is a {record.id.kind.value}"
                )
            read_source = str(record.id)
            if media is None:
                media = _normalized_media(record.media_type, reference.location)
        else:
            if reference.base_uri is not None:
                read_source = resolve_reference(
                    uri, base=reference.base_uri, resolve_symlinks=False
                )
            else:
                read_source = uri
            if self._pre_resolve_oasis:
                resolver = cast("XmlCatalogResolver", self._uri_resolver)
                mapped = resolver.resolve_uri(read_source)
                if mapped is None:
                    mapped = resolver.resolve_system(read_source)
                if mapped is not None:
                    read_source = mapped
        if self._effective_policy is not None:
            data = self._effective_policy.read(
                read_source, base=reference.base_uri, purpose="schema"
            )
            content = data.content
            source_id = data.source_id
            location = uri if is_catalog else read_source
        else:
            identifier = resolve_reference(read_source, base=None)
            local = require_local_reference(identifier, purpose="schema")
            try:
                content = Path(local).read_bytes()
            except OSError as exc:
                raise NvdlSchemaError(
                    f"{read_source}: the schema could not be opened: {exc}",
                    code="nvdl-schema-unavailable",
                    location=reference.location,
                ) from exc
            source_id = identifier
            location = identifier
        digest = hashlib.sha256(content).hexdigest()
        parents = self._current_parents()
        if media in _RNC_MEDIA_TYPES:
            if media == RELAXNG_COMPACT_LEGACY_MEDIA_TYPE:
                warnings.append(_legacy_rnc_warning(reference.location))
            identity = SchemaResourceIdentity(location, digest, "relaxng-compact", parents, media)
            return SchemaInput(
                identity=identity,
                language="relaxng-compact",
                content=content,
                media_type=media,
                # External documents stand alone: the script's bindings must
                # not rewrite compact declarations or QName values.
                namespace_context=None,
                base_uri=source_id,
                location=reference.location,
                diagnostics=tuple(warnings),
            )
        if media is not None and media not in _XML_MEDIA_TYPES:
            non_xml_language = "dtd" if media in DTD_MEDIA_TYPES else media
            identity = SchemaResourceIdentity(location, digest, non_xml_language, parents, media)
            return SchemaInput(
                identity=identity,
                language=non_xml_language,
                content=content,
                media_type=media,
                namespace_context=None,
                base_uri=source_id,
                location=reference.location,
            )
        root, live = self._parse_xml_bytes(content, location, reference, absent_media=media is None)
        language = _language_for_namespace(_root_uri(root.tag))
        if language is None:
            raise self._unknown_language(reference, root.tag)
        effective_media = media if media is not None else XML_MEDIA_TYPE
        identity = SchemaResourceIdentity(location, digest, language, parents, effective_media)
        return SchemaInput(
            identity=identity,
            language=language,
            content=content,
            element=root,
            media_type=effective_media,
            namespace_context=live.snapshot(root),
            parsed_context=live,
            base_uri=source_id,
            location=reference.location,
            diagnostics=tuple(warnings),
        )

    def _detect_inline_text(self, reference: SchemaReference) -> SchemaInput:
        media = _normalized_media(reference.schema_type, reference.location)
        if media is None:
            raise NvdlScriptError(
                "inline schema text requires a schemaType media type",
                code="nvdl-schema-type-required",
                location=reference.location,
            )
        content = cast(str, reference.text).encode("utf-8")
        location = reference.base_uri if reference.base_uri is not None else MEMORY_SOURCE
        digest = hashlib.sha256(content).hexdigest()
        parents = self._current_parents()
        warnings: list[NvdlDiagnostic] = []
        if media in _RNC_MEDIA_TYPES:
            if media == RELAXNG_COMPACT_LEGACY_MEDIA_TYPE:
                warnings.append(_legacy_rnc_warning(reference.location))
            identity = SchemaResourceIdentity(location, digest, "relaxng-compact", parents, media)
            return SchemaInput(
                identity=identity,
                language="relaxng-compact",
                content=content,
                media_type=media,
                namespace_context=reference.namespace_context,
                base_uri=reference.base_uri,
                location=reference.location,
                diagnostics=tuple(warnings),
            )
        if media not in _XML_MEDIA_TYPES:
            non_xml_language = "dtd" if media in DTD_MEDIA_TYPES else media
            identity = SchemaResourceIdentity(location, digest, non_xml_language, parents, media)
            return SchemaInput(
                identity=identity,
                language=non_xml_language,
                content=content,
                media_type=media,
                namespace_context=reference.namespace_context,
                base_uri=reference.base_uri,
                location=reference.location,
            )
        root, live = self._parse_xml_bytes(content, location, reference, absent_media=False)
        language = _language_for_namespace(_root_uri(root.tag))
        if language is None:
            raise self._unknown_language(reference, root.tag)
        inherited = (
            dict(reference.namespace_context.as_dict()) if reference.namespace_context else {}
        )
        # Merge inherited bindings under every live frame without overwriting
        # local declarations, preserving descendant rebindings.
        for node in root.iter():
            frame = {**inherited, **live.bindings_for(node)}
            live.record(node, frame)
        merged_context = live
        merged_context.root_bindings = dict(live.bindings_for(root))
        merged = dict(live.bindings_for(root))
        identity = SchemaResourceIdentity(location, digest, language, parents, media)
        # Stream-based languages re-read the root from bytes, so serialize the
        # parsed root with inherited bindings declared.  XSD keeps the exact
        # authored bytes alongside its retained element path.
        stream_content = (
            content
            if language == "xsd"
            else _serialize_element(root, NamespaceBindings.from_mapping(merged), merged_context)
        )
        return SchemaInput(
            identity=identity,
            language=language,
            content=stream_content,
            element=root,
            media_type=media,
            namespace_context=NamespaceBindings.from_mapping(merged),
            parsed_context=merged_context,
            base_uri=reference.base_uri,
            location=reference.location,
        )

    def _detect_inline_element(self, reference: SchemaReference) -> SchemaInput:
        source_element = cast(ET.Element, reference.element)
        element = copy.deepcopy(source_element)
        parsed_context = None
        if reference.inline_context is not None:
            parsed_context = _transfer_context(source_element, element, reference.inline_context)
        tag = element.tag if isinstance(element.tag, str) else reference.inline_name
        media = _normalized_media(reference.schema_type, reference.location)
        language = _language_for_namespace(_root_uri(tag))
        warnings: list[NvdlDiagnostic] = []
        if language is None:
            if media is None or media in _XML_MEDIA_TYPES:
                raise self._unknown_language(reference, tag)
            language = "relaxng-compact" if media in _RNC_MEDIA_TYPES else media
            if media == RELAXNG_COMPACT_LEGACY_MEDIA_TYPE:
                warnings.append(_legacy_rnc_warning(reference.location))
        location = reference.base_uri if reference.base_uri is not None else MEMORY_SOURCE
        context_items = (
            tuple(sorted(reference.namespace_context.as_dict().items()))
            if reference.namespace_context is not None
            else ()
        )
        frames: tuple[tuple[tuple[str, str], ...], ...] = ()
        if reference.inline_context is not None:
            frames = tuple(
                tuple(sorted(reference.inline_context.bindings_for(node).items()))
                for node in source_element.iter()
            )
        material = (reference.inline_name, _element_value(element), context_items, frames)
        digest = hashlib.sha256(repr(material).encode("utf-8")).hexdigest()
        identity = SchemaResourceIdentity(
            location, digest, language, self._current_parents(), media
        )
        return SchemaInput(
            identity=identity,
            language=language,
            element=element,
            media_type=media,
            namespace_context=reference.namespace_context,
            parsed_context=parsed_context,
            base_uri=reference.base_uri,
            location=reference.location,
            diagnostics=tuple(warnings),
        )

    def _parse_xml_bytes(
        self,
        content: bytes,
        name: str,
        reference: SchemaReference,
        *,
        absent_media: bool,
    ) -> tuple[ET.Element, NamespaceContext]:
        """Parse XML bytes through the effective policy posture."""
        data = ResourceData(name, content)
        context = NamespaceContext()
        try:
            if self._effective_policy is not None:
                root = self._effective_policy.parse(data, context)
            else:
                root = parse_with_namespaces(
                    io.BytesIO(content),
                    context,
                    policy=XmlParserPolicy.strict(),
                    limits=_STRICT_XML_LIMITS,
                )
        except ResourcePolicyError:
            raise
        except (ET.ParseError, LookupError, ValueError) as exc:
            if absent_media:
                raise NvdlScriptError(
                    "a non-XML schema reference requires a schemaType media type",
                    code="nvdl-schema-type-required",
                    location=reference.location,
                ) from exc
            raise NvdlSchemaError(
                f"{name}: malformed schema XML: {exc}",
                code="nvdl-schema-malformed-xml",
                location=reference.location,
            ) from exc
        return root, context

    # -- native semantic gate ------------------------------------------------------------

    def _gate_error(
        self, schema: SchemaInput, identity: SchemaResourceIdentity, message: str, report=None
    ) -> NvdlSchemaError:
        diagnostics: tuple[NvdlDiagnostic, ...] = ()
        if report is not None:
            diagnostics = tuple(
                NvdlDiagnostic("nvdl-schema-invalid", issue.message, issue.location)
                for issue in report.errors
            )
        return NvdlSchemaError(
            message,
            code="nvdl-schema-invalid",
            location=schema.location,
            diagnostics=diagnostics,
            chain=identity.chain,
        )

    def _native_gate(
        self, schema: SchemaInput, native: object | None, identity: SchemaResourceIdentity
    ) -> object | None:
        """Require native XSD/RELAX NG compilation to pass before caching."""
        if native is not None and callable(getattr(native, "require_valid", None)):
            try:
                cast(Any, native).require_valid()
            except ValidationError as exc:
                raise self._gate_error(
                    schema,
                    identity,
                    f"schema {identity.location!r} ({schema.language}) is not valid: {exc}",
                    report=exc.report,
                ) from exc
            return native
        probe: object | None = None
        if schema.language == "xsd":
            probe = self._probe_xsd(schema, identity)
        elif schema.language == "relaxng":
            probe = self._probe_relaxng(schema, identity, syntax="xml")
        elif schema.language == "relaxng-compact":
            probe = self._probe_relaxng(schema, identity, syntax="compact")
        if probe is not None:
            try:
                cast(Any, probe).require_valid()
            except ValidationError as exc:
                raise self._gate_error(
                    schema,
                    identity,
                    f"schema {identity.location!r} ({schema.language}) is not valid: {exc}",
                    report=exc.report,
                ) from exc
        return probe

    def _gate_posture(self) -> dict[str, object]:
        if self._effective_policy is not None:
            return {"resource_policy": self._effective_policy}
        return {"xml_policy": XmlParserPolicy.strict(), "xml_limits": _STRICT_XML_LIMITS}

    def _probe_xsd(self, schema: SchemaInput, identity: SchemaResourceIdentity) -> object:
        from pyxsd.schema import Schema

        try:
            if schema.element is not None:
                element = copy.deepcopy(schema.element)
                context = schema.parsed_context
                if context is not None:
                    context = _transfer_context(schema.element, element, context)
                else:
                    context = NamespaceContext()
                    bindings = (
                        schema.namespace_context.as_dict()
                        if schema.namespace_context is not None
                        else {}
                    )
                    context.root_bindings = dict(bindings)
                    context.record(element, dict(bindings))
                return Schema.compile(
                    element,
                    namespace_context=context,
                    base_uri=schema.base_uri,
                    **self._gate_posture(),  # type: ignore[arg-type]
                )
            return Schema.compile(
                cast(Any, schema.open_stream()),
                base_uri=schema.base_uri,
                **self._gate_posture(),  # type: ignore[arg-type]
            )
        except ResourcePolicyError:
            raise
        except (PyXSDError, ET.ParseError, LookupError, ValueError, OSError) as exc:
            raise self._gate_error(
                schema,
                identity,
                f"schema {identity.location!r} ({schema.language}) could not be compiled: {exc}",
            ) from exc

    def _probe_relaxng(
        self, schema: SchemaInput, identity: SchemaResourceIdentity, *, syntax: str
    ) -> object:
        from pyxsd.relaxng import RelaxNGSchema

        posture = (
            self._gate_posture()
            if syntax == "xml"
            else (
                {"resource_policy": self._effective_policy}
                if self._effective_policy is not None
                else {}
            )
        )
        try:
            return RelaxNGSchema.compile(
                schema.open_stream(),
                syntax=cast(Any, syntax),
                **posture,
            )
        except ResourcePolicyError:
            raise
        except (PyXSDError, ET.ParseError, LookupError, ValueError, OSError) as exc:
            raise self._gate_error(
                schema,
                identity,
                f"schema {identity.location!r} ({schema.language}) could not be compiled: {exc}",
            ) from exc
