"""Policy-owned parsing of strict NVDL full syntax (ISO/IEC 19757-4 clause 6.2).

Admission follows the corrected resource-policy rules.  With a caller
:class:`~pyxsd.resource_policy.ResourcePolicy`, named sources are read through
``read(source, base=None, purpose="schema")`` and every XML parse goes through
``parse(data, context)`` with a fresh :class:`NamespaceContext`; the policy's
own configured XML limits govern its parser, and no strict-parser override is
combined with it.  Stream inputs are read once into
:class:`~pyxsd.resource_policy.ResourceData` and parsed through the policy
without a synthetic ``read()`` call.  Already-parsed ``Element`` and
``XdmDocument`` inputs need neither call.

Without a caller policy, named sources must be local references, and parsing
uses :class:`~pyxsd.xml_policy.XmlParserPolicy.strict` plus explicit
:class:`~pyxsd.xml_policy.XmlLimits` budgets.  Both paths reject DTD and
external-entity declarations and perform no implicit network access.

Grammar checks implement the clause 6.2 RELAX NG schema (with the
Corrigendum 1 ``nameList`` requirement of at least one NCName): unknown NVDL
elements and attributes, invalid match/path/media-type/boolean/NCName values,
wrong action cardinality, and conflicting mode usages raise
:class:`~pyxsd.nvdl.NvdlScriptError` with source locations.  Foreign
annotations permitted by the grammar are preserved; the reserved PyXSD
extension namespace raises ``nvdl-extension-disabled``.  No simplification or
schema fetching happens here.
"""

from __future__ import annotations

import copy
import io
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import IO, Literal, NoReturn
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from elementpath.helpers import is_ncname

from pyxsd.catalog.errors import CatalogIdentityError
from pyxsd.catalog.ids import CatalogKind, CatalogRef
from pyxsd.locations import IssueLocation, PathStep
from pyxsd.namespaces import XML_NS, NamespaceContext, parse_with_namespaces
from pyxsd.nvdl.constants import EXTENSION_NS, STRUCTURE_NS
from pyxsd.nvdl.errors import NvdlLimitError, NvdlScriptError
from pyxsd.nvdl.extensions import (
    BIND_TRANSFORM_NS,
    ExtensionAction,
    ExtensionBinding,
    ExtensionTransform,
    NvdlExtensions,
)
from pyxsd.nvdl.model import (
    ContextPath,
    ContextPathAlternative,
    ForeignAnnotations,
    FullAction,
    FullContext,
    FullMessage,
    FullMode,
    FullNvdlScript,
    FullOption,
    FullRule,
    FullTrigger,
    NvdlLimits,
    SchemaReference,
    _validate_option_name,
)
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    is_root_read_source,
    policy_compilation,
    read_resource,
    source_identifier,
)
from pyxsd.resource_refs import MEMORY_SOURCE, require_local_reference, resolve_reference
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

__all__ = [
    "XmlSource",
    "parse_script",
]

#: Sources :func:`parse_script` admits: a named path, a text or binary stream,
#: an already-parsed element, or an XDM document.
XmlSource = str | os.PathLike[str] | IO[str] | IO[bytes] | ET.Element | XdmDocument

_XML_NS = XML_NS
_XML_BASE = f"{{{XML_NS}}}base"
_XML_LANG = f"{{{XML_NS}}}lang"
_XML_SPACE = f"{{{XML_NS}}}space"
# Explicit budgets for the no-policy strict parse.  Element count is charged
# separately as NvdlLimits.max_script_elements so exhaustion raises
# NvdlLimitError with a location instead of a parser-policy error.
_STRICT_XML_LIMITS = XmlLimits(max_bytes=16 * 1024 * 1024, max_depth=256)

_MEDIA_TYPE_TOKEN = r"[0-9A-Za-z!#$%&'*+\-.^_`{|}~]+"
_MEDIA_TYPE_RE = re.compile(rf"{_MEDIA_TYPE_TOKEN}/{_MEDIA_TYPE_TOKEN}")

_MATCH_VALUES = frozenset(
    {("elements",), ("attributes",), ("elements", "attributes"), ("attributes", "elements")}
)
_RESULT_KINDS = frozenset({"attach", "attachPlaceholder", "unwrap"})
_BOOLEAN_VALUES = {"true": True, "1": True, "false": False, "0": False}
_RESERVED_EXTENSIONS = frozenset({EXTENSION_NS, BIND_TRANSFORM_NS})
_POST_ACTION_ATTRS = {
    "bind": {"name", "adapter"},
    "transform": {"name", "ref", "require-valid"},
}


def parse_script(
    source: XmlSource,
    *,
    resource_policy: ResourcePolicy | None = None,
    limits: NvdlLimits | None = None,
    extensions: NvdlExtensions | None = None,
) -> FullNvdlScript:
    """Parse *source* as an NVDL full-syntax script.

    ``source`` is a named path, a readable text or binary stream, an
    already-parsed :class:`xml.etree.ElementTree.Element` root, or an
    :class:`~pyxsd.xdm.nodes.XdmDocument`.  ``limits`` defaults to
    :class:`~pyxsd.nvdl.NvdlLimits` defaults; ``max_script_elements`` is
    charged against every element in the script document while parsing.

    When ``resource_policy`` is supplied it owns named reads and XML parsing
    exactly as documented in the module docstring: named sources call
    ``read(source, base=None, purpose="schema")`` and then
    ``parse(data, context)``.  Without a policy, only local paths are read
    and parsing uses the strict parser profile.  Referenced schemas named by
    ``validate`` elements are not fetched; loading them is a later stage.
    ``extensions`` defaults to strict syntax. With ``BIND_TRANSFORM``,
    direct action children can declare candidate post-actions; catalog
    references are checked for syntax only.

    :raises TypeError: When *source* is not an admitted source type.
    :raises NvdlScriptError: When the script is malformed XML, cannot be
        opened, or violates the clause 6.2 grammar.
    :raises NvdlLimitError: When the script exceeds ``max_script_elements``.
    :raises ResourcePolicyError: When a policy refuses a read or parse, the
        strict parser rejects a declaration, or a no-policy source is remote.
    """
    effective = NvdlLimits() if limits is None else limits
    with policy_compilation(resource_policy, root_read=is_root_read_source(source)):
        root, context, source_name, initial_base = _admit(source, resource_policy)
    parser = _Parser(root, context, source_name, effective, extensions)
    return parser.parse(initial_base)


def _initial_base(source_id: str) -> str | None:
    """The document base for an admitted source name, or ``None`` for memory."""
    return None if source_id == MEMORY_SOURCE else source_id


def _admit(
    source: XmlSource, policy: ResourcePolicy | None
) -> tuple[ET.Element, NamespaceContext, str | None, str | None]:
    """Admit one source into an element tree, namespace context, and base."""
    if isinstance(source, XdmDocument):
        from pyxsd.xdm.document import element_from_xdm

        context = NamespaceContext()
        root = element_from_xdm(source.root_element, context)
        return root, context, source.source_name, source.base_uri
    if isinstance(source, ET.Element):
        root = copy.deepcopy(source)
        root.tail = None
        name = source_identifier(source)
        return root, NamespaceContext(), name, name
    if not isinstance(source, (str, os.PathLike)) and not callable(getattr(source, "read", None)):
        raise TypeError(
            "source must be an XmlSource: str, os.PathLike[str], IO[str], "
            "IO[bytes], ET.Element, or XdmDocument"
        )
    if policy is not None:
        data = read_resource(source, policy, purpose="schema")
        context = NamespaceContext()
        try:
            root = policy.parse(data, context)
        except (ET.ParseError, LookupError, ValueError) as exc:
            raise NvdlScriptError(
                f"{data.source_id}: malformed XML: {exc}", code="nvdl-malformed-xml"
            ) from exc
        return root, context, data.source_id, _initial_base(data.source_id)
    data = _read_local(source)
    context = NamespaceContext()
    try:
        root = parse_with_namespaces(
            io.BytesIO(data.content),
            context,
            policy=XmlParserPolicy.strict(),
            limits=_STRICT_XML_LIMITS,
        )
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise NvdlScriptError(
            f"{data.source_id}: malformed XML: {exc}", code="nvdl-malformed-xml"
        ) from exc
    return root, context, data.source_id, _initial_base(data.source_id)


def _read_local(source: str | os.PathLike[str] | IO[str] | IO[bytes]) -> ResourceData:
    """Read a no-policy local path or stream exactly once."""
    if isinstance(source, (str, os.PathLike)):
        requested = os.fspath(source)
        local = require_local_reference(resolve_reference(requested, base=None), purpose="schema")
        try:
            content = Path(local).read_bytes()
        except OSError as exc:
            raise NvdlScriptError(
                f"{requested}: the NVDL script could not be opened: {exc}",
                code="nvdl-source-unavailable",
            ) from exc
        return ResourceData(requested, content)
    payload = source.read()
    return ResourceData(
        source_identifier(source) or MEMORY_SOURCE,
        payload.encode("utf-8") if isinstance(payload, str) else payload,
    )


def _split_tag(tag: str) -> tuple[str | None, str]:
    """Split a Clark tag into its namespace URI (or ``None``) and local name."""
    if tag.startswith("{"):
        uri, _, local = tag[1:].partition("}")
        return uri, local
    return None, tag


class _Parser:
    """Grammar checks over one admitted script tree."""

    def __init__(
        self,
        root: ET.Element,
        context: NamespaceContext,
        source_name: str | None,
        limits: NvdlLimits,
        extensions: NvdlExtensions | None,
    ) -> None:
        self._root = root
        self._context = context
        self._source_name = source_name
        self._limits = limits
        self._bind_transform = bool(
            (extensions or NvdlExtensions(0)) & NvdlExtensions.BIND_TRANSFORM
        )
        self._locations: dict[int, IssueLocation] = {}

    def parse(self, initial_base: str | None) -> FullNvdlScript:
        """Index locations, charge the element budget, and parse the script."""
        if not isinstance(self._root.tag, str):
            raise NvdlScriptError(
                "the script root must be a rules element", code="nvdl-invalid-root"
            )
        self._index_elements()
        uri, local = _split_tag(self._root.tag)
        if uri in _RESERVED_EXTENSIONS:
            self._reject_extension(self._root, uri)
        if uri != STRUCTURE_NS or local != "rules":
            self._fail(
                f"expected a rules element in the NVDL structure namespace, "
                f"found {self._root.tag!r}",
                self._root,
                code="nvdl-invalid-root",
            )
        return self._parse_rules(self._root, initial_base)

    def _index_elements(self) -> None:
        """Record every element's location and charge ``max_script_elements``."""
        limit = self._limits.max_script_elements
        count = 0
        stack: list[tuple[ET.Element, tuple[PathStep, ...]]] = [
            (self._root, (PathStep(self._root.tag, 1),))
        ]
        while stack:
            element, path = stack.pop()
            count += 1
            if count > limit:
                raise NvdlLimitError(
                    "parse",
                    "max_script_elements",
                    limit,
                    count,
                    location=IssueLocation(self._source_name, path),
                )
            self._locations[id(element)] = IssueLocation(self._source_name, path)
            children: list[tuple[ET.Element, tuple[PathStep, ...]]] = []
            counts: dict[str, int] = {}
            for child in element:
                if not isinstance(child.tag, str):
                    continue
                counts[child.tag] = counts.get(child.tag, 0) + 1
                children.append((child, (*path, PathStep(child.tag, counts[child.tag]))))
            stack.extend(reversed(children))

    def _location(self, element: ET.Element) -> IssueLocation:
        return self._locations[id(element)]

    def _fail(
        self,
        message: str,
        element: ET.Element,
        *,
        code: str = "nvdl-invalid-script",
        attribute: str | None = None,
    ) -> NoReturn:
        location = self._location(element)
        if attribute is not None:
            location = replace(location, attribute=attribute)
        raise NvdlScriptError(message, code=code, location=location)

    def _split(self, element: ET.Element) -> tuple[str | None, str]:
        return _split_tag(element.tag)

    def _reject_extension(
        self, element: ET.Element, uri: str | None, *, attribute: str | None = None
    ) -> NoReturn:
        if uri == BIND_TRANSFORM_NS and self._bind_transform:
            self._fail(
                "NVDL post-actions must be direct children of NVDL actions",
                element,
                code="nvdl-extension-placement",
                attribute=attribute,
            )
        self._fail(
            "the PyXSD NVDL extension namespace is disabled",
            element,
            code="nvdl-extension-disabled",
            attribute=attribute,
        )

    def _children(self, element: ET.Element) -> list[ET.Element]:
        return [child for child in element if isinstance(child.tag, str)]

    def _effective_base(self, parent_base: str | None, element: ET.Element) -> str | None:
        xml_base = element.attrib.get(_XML_BASE)
        if xml_base is None:
            return parent_base
        if parent_base is None:
            return xml_base
        return urljoin(parent_base, xml_base)

    def _check_text(self, element: ET.Element) -> None:
        """Reject non-whitespace character data in a structural element."""
        if element.text is not None and element.text.strip():
            self._fail(
                "unexpected text in a structural NVDL element", element, code="nvdl-invalid-text"
            )
        for child in self._children(element):
            if child.tail is not None and child.tail.strip():
                self._fail(
                    "unexpected text in a structural NVDL element", child, code="nvdl-invalid-text"
                )

    def _attributes(
        self, element: ET.Element, allowed: frozenset[str] | set[str]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Split attributes into allowed grammar values and foreign attributes."""
        grammar: dict[str, str] = {}
        foreign: dict[str, str] = {}
        for name, value in element.attrib.items():
            uri, local = _split_tag(name)
            if uri is None:
                if local not in allowed:
                    self._fail(
                        f"unknown attribute {name!r}",
                        element,
                        code="nvdl-unknown-attribute",
                        attribute=name,
                    )
                grammar[local] = value
            elif uri in _RESERVED_EXTENSIONS:
                self._reject_extension(element, uri, attribute=name)
            elif uri == STRUCTURE_NS:
                self._fail(
                    f"unknown attribute {name!r}",
                    element,
                    code="nvdl-unknown-attribute",
                    attribute=name,
                )
            else:
                foreign[name] = value
        return grammar, foreign

    def _required(self, attrs: dict[str, str], name: str, element: ET.Element) -> str:
        value = attrs.get(name)
        if value is None:
            self._fail(
                f"missing required attribute {name!r}",
                element,
                code="nvdl-missing-attribute",
                attribute=name,
            )
        return value

    def _ncname_value(self, value: str, element: ET.Element, attribute: str) -> str:
        stripped = value.strip()
        if not is_ncname(stripped):
            self._fail(
                f"invalid NCName {value!r}",
                element,
                code="nvdl-invalid-ncname",
                attribute=attribute,
            )
        return stripped

    def _optional_ncname(
        self, value: str | None, element: ET.Element, attribute: str
    ) -> str | None:
        if value is None:
            return None
        return self._ncname_value(value, element, attribute)

    def _required_ncname(self, attrs: dict[str, str], name: str, element: ET.Element) -> str:
        return self._ncname_value(self._required(attrs, name, element), element, name)

    def _optional_media_type(
        self, value: str | None, element: ET.Element, attribute: str = "schemaType"
    ) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if _MEDIA_TYPE_RE.fullmatch(stripped) is None:
            self._fail(
                f"malformed media type {value!r}",
                element,
                code="nvdl-invalid-media-type",
                attribute=attribute,
            )
        return stripped

    def _optional_bool(self, value: str | None, element: ET.Element, attribute: str) -> bool | None:
        if value is None:
            return None
        result = _BOOLEAN_VALUES.get(value.strip())
        if result is None:
            self._fail(
                f"invalid boolean {value!r}",
                element,
                code="nvdl-invalid-boolean",
                attribute=attribute,
            )
        return result

    def _parse_match(self, value: str | None, element: ET.Element) -> tuple[str, ...] | None:
        if value is None:
            return None
        tokens = tuple(value.split())
        if tokens not in _MATCH_VALUES:
            self._fail(
                f"invalid match value {value!r}",
                element,
                code="nvdl-invalid-match",
                attribute="match",
            )
        return tokens

    def _parse_name_list(self, value: str, element: ET.Element) -> tuple[str, ...]:
        tokens = tuple(value.split())
        if not tokens or not all(is_ncname(token) for token in tokens):
            self._fail(
                f"invalid nameList value {value!r}",
                element,
                code="nvdl-invalid-name-list",
                attribute="nameList",
            )
        return tokens

    def _parse_context_path(self, value: str, element: ET.Element) -> ContextPath:
        alternatives: list[ContextPathAlternative] = []
        for part in value.split("|"):
            text = part.strip()
            rooted = text.startswith("/")
            if rooted:
                text = text[1:].strip()
            names = tuple(segment.strip() for segment in text.split("/"))
            if not text or not all(is_ncname(name) for name in names):
                self._fail(
                    f"malformed context path {value!r}",
                    element,
                    code="nvdl-invalid-context-path",
                    attribute="path",
                )
            alternatives.append(ContextPathAlternative(rooted=rooted, names=names))
        return ContextPath(alternatives=tuple(alternatives))

    def _check_extension_subtree(self, element: ET.Element, namespaces: frozenset[str]) -> None:
        """Reject reserved extension markup in an otherwise opaque subtree."""
        for node in element.iter():
            if not isinstance(node.tag, str):
                continue
            uri, _local = _split_tag(node.tag)
            if uri in namespaces:
                self._reject_extension(node, uri)
            for attr_name in node.attrib:
                attr_uri, _attr_local = _split_tag(attr_name)
                if attr_uri in namespaces:
                    self._reject_extension(node, attr_uri, attribute=attr_name)

    def _copy_annotation(self, element: ET.Element) -> ET.Element:
        """Copy a foreign annotation subtree after checking its namespace use."""
        self._check_extension_subtree(element, _RESERVED_EXTENSIONS)
        return copy.deepcopy(element)

    def _only_foreign_children(
        self, element: ET.Element, *, post_actions: dict[str, ExtensionAction] | None = None
    ) -> tuple[ET.Element, ...]:
        """Return foreign annotations, keeping action extensions separately."""
        self._check_text(element)
        foreign: list[ET.Element] = []
        for child in self._children(element):
            uri, local = self._split(child)
            if uri in _RESERVED_EXTENSIONS:
                if post_actions is None:
                    self._reject_extension(child, uri)
                self._parse_post_action(child, uri, local, post_actions)
                continue
            if uri == STRUCTURE_NS:
                self._fail(
                    f"unexpected NVDL element {child.tag!r} here",
                    child,
                    code="nvdl-unknown-element",
                )
            foreign.append(self._copy_annotation(child))
        return tuple(foreign)

    def _parse_post_action(
        self, element: ET.Element, uri: str | None, kind: str, actions: dict[str, ExtensionAction]
    ) -> None:
        if uri != BIND_TRANSFORM_NS or not self._bind_transform:
            self._reject_extension(element, uri)
        allowed = _POST_ACTION_ATTRS.get(kind)
        if allowed is None:
            self._fail(
                f"unknown NVDL post-action {kind!r}", element, code="nvdl-extension-unknown-element"
            )
        for name in element.attrib:
            if name not in allowed:
                self._fail(
                    f"unknown post-action attribute {name!r}",
                    element,
                    code="nvdl-extension-unknown-attribute",
                    attribute=name,
                )
        if len(element) or (element.text or "").strip():
            self._fail(
                "NVDL post-actions must be empty", element, code="nvdl-extension-invalid-content"
            )
        name = element.get("name", "")
        if not is_ncname(name):
            self._fail(
                "a post-action name must be an NCName",
                element,
                code="nvdl-extension-invalid-name",
                attribute="name",
            )
        if name in actions:
            self._fail(
                f"duplicate post-action name {name!r}",
                element,
                code="nvdl-extension-duplicate-name",
                attribute="name",
            )
        if kind == "bind":
            if element.get("adapter") != "auto":
                self._fail(
                    "a post-action binding requires adapter='auto'",
                    element,
                    code="nvdl-extension-invalid-adapter",
                    attribute="adapter",
                )
            actions[name] = ExtensionBinding(name, self._location(element))
        else:
            actions[name] = self._parse_post_transform(element, name)

    def _parse_post_transform(self, element: ET.Element, name: str) -> ExtensionTransform:
        value = element.get("ref")
        if value is None:
            self._fail(
                "a post-action transform requires a catalog ref",
                element,
                code="nvdl-extension-missing-ref",
                attribute="ref",
            )
        try:
            ref = CatalogRef.parse(value)
        except CatalogIdentityError as exc:
            self._fail(str(exc), element, code="nvdl-extension-invalid-ref", attribute="ref")
        if ref.kind is not CatalogKind.TRANSFORM:
            self._fail(
                "ref must name a catalog transform",
                element,
                code="nvdl-extension-invalid-ref",
                attribute="ref",
            )
        require_valid = _BOOLEAN_VALUES.get(element.get("require-valid", "true"))
        if require_valid is None:
            self._fail(
                "require-valid must be true, false, 1, or 0",
                element,
                code="nvdl-extension-invalid-require-valid",
                attribute="require-valid",
            )
        return ExtensionTransform(name, ref, require_valid, self._location(element))

    def _attribute_message(self, element: ET.Element, attrs: dict[str, str]) -> FullMessage | None:
        text = attrs.get("message")
        if text is None:
            return None
        return FullMessage(
            text=text,
            location=replace(self._location(element), attribute="message"),
        )

    # -- grammar productions -------------------------------------------------------

    def _parse_rules(self, element: ET.Element, parent_base: str | None) -> FullNvdlScript:
        base = self._effective_base(parent_base, element)
        attrs, foreign_attrs = self._attributes(element, {"schemaType", "startMode"})
        schema_type = self._optional_media_type(attrs.get("schemaType"), element)
        start_mode = self._optional_ncname(attrs.get("startMode"), element, "startMode")
        self._check_text(element)
        triggers: list[FullTrigger] = []
        rules: list[FullRule] = []
        modes: list[FullMode] = []
        foreign_elements: list[ET.Element] = []
        seen_rule = False
        seen_mode = False
        for child in self._children(element):
            uri, local = self._split(child)
            if uri in _RESERVED_EXTENSIONS:
                self._reject_extension(child, uri)
            if uri != STRUCTURE_NS:
                foreign_elements.append(self._copy_annotation(child))
                continue
            if local == "trigger":
                if seen_rule or seen_mode:
                    self._fail(
                        "trigger elements must precede rules and modes",
                        child,
                        code="nvdl-invalid-structure",
                    )
                triggers.append(self._parse_trigger(child, base))
            elif local == "mode":
                if seen_rule:
                    self._fail(
                        "rules and modes cannot be mixed at the top level",
                        child,
                        code="nvdl-invalid-structure",
                    )
                seen_mode = True
                modes.append(self._parse_mode(child, base, "required"))
            elif local in ("namespace", "anyNamespace"):
                if seen_mode:
                    self._fail(
                        "rules and modes cannot be mixed at the top level",
                        child,
                        code="nvdl-invalid-structure",
                    )
                seen_rule = True
                rules.append(self._parse_rule(child, base))
            else:
                self._fail(
                    f"unknown NVDL element {child.tag!r}", child, code="nvdl-unknown-element"
                )
        if modes and start_mode is None:
            self._fail(
                "top-level modes require a startMode attribute",
                element,
                code="nvdl-missing-attribute",
                attribute="startMode",
            )
        if start_mode is not None and not modes:
            self._fail(
                "startMode requires top-level mode elements",
                element,
                code="nvdl-invalid-structure",
                attribute="startMode",
            )
        return FullNvdlScript(
            schema_type=schema_type,
            start_mode=start_mode,
            triggers=tuple(triggers),
            rules=tuple(rules),
            modes=tuple(modes),
            annotations=ForeignAnnotations(foreign_attrs, tuple(foreign_elements)),
            location=self._location(element),
            base_uri=base,
            source=self._source_name,
        )

    def _parse_trigger(self, element: ET.Element, base: str | None) -> FullTrigger:
        _ = base
        attrs, foreign_attrs = self._attributes(element, {"ns", "nameList"})
        ns = self._required(attrs, "ns", element)
        names = self._parse_name_list(self._required(attrs, "nameList", element), element)
        foreign_elements = self._only_foreign_children(element)
        return FullTrigger(
            ns=ns,
            name_list=names,
            annotations=ForeignAnnotations(foreign_attrs, foreign_elements),
            location=self._location(element),
        )

    def _parse_mode(
        self,
        element: ET.Element,
        parent_base: str | None,
        name_rule: Literal["required", "optional", "forbidden"],
    ) -> FullMode:
        base = self._effective_base(parent_base, element)
        allowed = set() if name_rule == "forbidden" else {"name"}
        attrs, foreign_attrs = self._attributes(element, allowed)
        if name_rule == "required":
            name: str | None = self._required_ncname(attrs, "name", element)
        elif name_rule == "optional":
            name = self._optional_ncname(attrs.get("name"), element, "name")
        else:
            name = None
        self._check_text(element)
        included: list[FullMode] = []
        rules: list[FullRule] = []
        foreign_elements: list[ET.Element] = []
        seen_rule = False
        for child in self._children(element):
            uri, local = self._split(child)
            if uri in _RESERVED_EXTENSIONS:
                self._reject_extension(child, uri)
            if uri != STRUCTURE_NS:
                foreign_elements.append(self._copy_annotation(child))
                continue
            if local == "mode":
                if seen_rule:
                    self._fail(
                        "included modes must precede rules in a mode",
                        child,
                        code="nvdl-invalid-structure",
                    )
                included.append(self._parse_mode(child, base, "optional"))
            elif local in ("namespace", "anyNamespace"):
                seen_rule = True
                rules.append(self._parse_rule(child, base))
            else:
                self._fail(
                    f"unknown NVDL element {child.tag!r}", child, code="nvdl-unknown-element"
                )
        return FullMode(
            name=name,
            included_modes=tuple(included),
            rules=tuple(rules),
            annotations=ForeignAnnotations(foreign_attrs, tuple(foreign_elements)),
            location=self._location(element),
        )

    def _parse_rule(self, element: ET.Element, parent_base: str | None) -> FullRule:
        base = self._effective_base(parent_base, element)
        _uri, local = self._split(element)
        allowed = {"ns", "wildCard", "match"} if local == "namespace" else {"match"}
        attrs, foreign_attrs = self._attributes(element, allowed)
        namespace_uri = self._required(attrs, "ns", element) if local == "namespace" else None
        wild_card = attrs.get("wildCard")
        if wild_card is not None and len(wild_card) > 1:
            self._fail(
                f"wildCard must be at most one character, found {wild_card!r}",
                element,
                code="nvdl-invalid-wildcard",
                attribute="wildCard",
            )
        match = self._parse_match(attrs.get("match"), element)
        self._check_text(element)
        actions: list[FullAction] = []
        foreign_elements: list[ET.Element] = []
        for child in self._children(element):
            uri, child_local = self._split(child)
            if uri in _RESERVED_EXTENSIONS:
                self._reject_extension(child, uri)
            if uri != STRUCTURE_NS:
                foreign_elements.append(self._copy_annotation(child))
                continue
            if child_local == "validate":
                actions.append(self._parse_validate(child, base))
            elif child_local in ("allow", "reject", "attach", "attachPlaceholder", "unwrap"):
                actions.append(self._parse_simple_action(child, base, child_local))
            elif child_local == "cancelNestedActions":
                actions.append(self._parse_cancel(child, base))
            else:
                self._fail(
                    f"unknown NVDL element {child.tag!r}", child, code="nvdl-unknown-element"
                )
        kinds = [action.kind for action in actions]
        if "cancelNestedActions" in kinds:
            if len(actions) != 1:
                self._fail(
                    "cancelNestedActions must be the only action in its rule",
                    element,
                    code="nvdl-cancel-nested-actions-alone",
                )
        elif not actions:
            self._fail(
                "a namespace rule needs at least one action",
                element,
                code="nvdl-missing-action",
            )
        elif sum(1 for kind in kinds if kind in _RESULT_KINDS) > 1:
            self._fail(
                "a rule may contain at most one result action",
                element,
                code="nvdl-multiple-result-actions",
            )
        return FullRule(
            kind=local,
            namespace_uri=namespace_uri,
            wild_card=wild_card,
            match=match,
            actions=tuple(actions),
            annotations=ForeignAnnotations(foreign_attrs, tuple(foreign_elements)),
            location=self._location(element),
        )

    def _parse_validate(self, element: ET.Element, parent_base: str | None) -> FullAction:
        base = self._effective_base(parent_base, element)
        attrs, foreign_attrs = self._attributes(
            element, {"schemaType", "schema", "useMode", "message"}
        )
        schema_type = self._optional_media_type(attrs.get("schemaType"), element)
        use_mode = self._optional_ncname(attrs.get("useMode"), element, "useMode")
        messages: list[FullMessage] = []
        attr_message = self._attribute_message(element, attrs)
        if attr_message is not None:
            messages.append(attr_message)
        options: list[FullOption] = []
        contexts: list[FullContext] = []
        foreign_elements: list[ET.Element] = []
        post_actions: dict[str, ExtensionAction] = {}
        schema_ref: SchemaReference | None = None
        schema_attr = attrs.get("schema")
        if schema_attr is not None:
            if not schema_attr.strip():
                self._fail(
                    "the schema attribute must name a schema IRI",
                    element,
                    code="nvdl-invalid-schema-reference",
                    attribute="schema",
                )
            schema_ref = SchemaReference(
                uri=schema_attr.strip(),
                schema_type=schema_type,
                base_uri=base,
                namespace_context=self._context.snapshot(element),
                location=self._location(element),
            )
        nested_mode: FullMode | None = None
        seen_schema_element = False
        seen_context = False
        self._check_text(element)
        for child in self._children(element):
            uri, local = self._split(child)
            if uri in _RESERVED_EXTENSIONS:
                self._parse_post_action(child, uri, local, post_actions)
                continue
            if uri != STRUCTURE_NS:
                foreign_elements.append(self._copy_annotation(child))
                continue
            if local in ("message", "option"):
                if seen_schema_element or nested_mode is not None or seen_context:
                    self._fail(
                        f"{local} elements must precede the schema and mode usage",
                        child,
                        code="nvdl-invalid-structure",
                    )
                if local == "message":
                    messages.append(self._parse_message(child))
                else:
                    options.append(self._parse_option(child, base))
            elif local == "schema":
                if nested_mode is not None or seen_context:
                    self._fail(
                        "the schema element must precede mode usage",
                        child,
                        code="nvdl-invalid-structure",
                    )
                if schema_ref is not None or seen_schema_element:
                    self._fail(
                        "a validate action needs exactly one schema",
                        child,
                        code="nvdl-multiple-schemas",
                    )
                schema_ref = self._parse_schema_element(child, base, schema_type)
                seen_schema_element = True
            elif local == "mode":
                if seen_context:
                    self._fail(
                        "a nested mode must precede context elements",
                        child,
                        code="nvdl-invalid-structure",
                    )
                if nested_mode is not None:
                    self._fail(
                        "a validate action allows one nested mode",
                        child,
                        code="nvdl-multiple-nested-modes",
                    )
                if use_mode is not None:
                    self._fail(
                        "useMode and a nested mode cannot both be used",
                        child,
                        code="nvdl-conflicting-mode-usage",
                    )
                nested_mode = self._parse_mode(child, base, "forbidden")
            elif local == "context":
                contexts.append(self._parse_context(child, base))
                seen_context = True
            else:
                self._fail(
                    f"unknown NVDL element {child.tag!r}", child, code="nvdl-unknown-element"
                )
        if schema_ref is None:
            self._fail(
                "a validate action needs a schema attribute or schema element",
                element,
                code="nvdl-missing-schema",
            )
        return FullAction(
            kind="validate",
            schema=schema_ref,
            messages=tuple(messages),
            options=tuple(options),
            use_mode=use_mode,
            nested_mode=nested_mode,
            contexts=tuple(contexts),
            annotations=ForeignAnnotations(foreign_attrs, tuple(foreign_elements)),
            location=self._location(element),
            extensions=tuple(post_actions.values()),
        )

    def _parse_schema_element(
        self, element: ET.Element, parent_base: str | None, schema_type: str | None
    ) -> SchemaReference:
        base = self._effective_base(parent_base, element)
        _attrs, foreign_attrs = self._attributes(element, set())
        annotations = ForeignAnnotations(foreign_attrs, ())
        children = self._children(element)
        for child in children:
            self._check_extension_subtree(child, frozenset({BIND_TRANSFORM_NS}))
        if not children:
            return SchemaReference(
                text=element.text or "",
                schema_type=schema_type,
                base_uri=base,
                namespace_context=self._context.snapshot(element),
                location=self._location(element),
                annotations=annotations,
            )
        if len(children) > 1:
            self._fail(
                "a schema element holds text or one foreign element",
                element,
                code="nvdl-invalid-schema-content",
            )
        child = children[0]
        uri, _local = self._split(child)
        if uri == STRUCTURE_NS:
            self._fail(
                "schema content must be text or a foreign element",
                child,
                code="nvdl-invalid-schema-content",
            )
        if element.text is not None and element.text.strip():
            self._fail(
                "unexpected text beside the inline schema element",
                element,
                code="nvdl-invalid-text",
            )
        if child.tail is not None and child.tail.strip():
            self._fail(
                "unexpected text beside the inline schema element", child, code="nvdl-invalid-text"
            )
        owned = copy.deepcopy(child)
        # Transfer every per-element frame to the owned copy so descendant
        # rebindings survive; the root snapshot alone cannot express them.
        inline_context = NamespaceContext()
        for original, copied in zip(child.iter(), owned.iter(), strict=True):
            inline_context.record(copied, dict(self._context.bindings_for(original)))
        return SchemaReference(
            element=owned,
            inline_name=child.tag,
            schema_type=schema_type,
            base_uri=base,
            namespace_context=self._context.snapshot(child),
            location=self._location(element),
            annotations=annotations,
            inline_context=inline_context,
        )

    def _parse_simple_action(
        self, element: ET.Element, parent_base: str | None, kind: str
    ) -> FullAction:
        base = self._effective_base(parent_base, element)
        attrs, foreign_attrs = self._attributes(element, {"message", "useMode"})
        use_mode = self._optional_ncname(attrs.get("useMode"), element, "useMode")
        messages: list[FullMessage] = []
        attr_message = self._attribute_message(element, attrs)
        if attr_message is not None:
            messages.append(attr_message)
        contexts: list[FullContext] = []
        foreign_elements: list[ET.Element] = []
        post_actions: dict[str, ExtensionAction] = {}
        nested_mode: FullMode | None = None
        seen_context = False
        self._check_text(element)
        for child in self._children(element):
            uri, local = self._split(child)
            if uri in _RESERVED_EXTENSIONS:
                self._parse_post_action(child, uri, local, post_actions)
                continue
            if uri != STRUCTURE_NS:
                foreign_elements.append(self._copy_annotation(child))
                continue
            if local == "message":
                if nested_mode is not None or seen_context:
                    self._fail(
                        "message elements must precede mode usage",
                        child,
                        code="nvdl-invalid-structure",
                    )
                messages.append(self._parse_message(child))
            elif local == "mode":
                if seen_context:
                    self._fail(
                        "a nested mode must precede context elements",
                        child,
                        code="nvdl-invalid-structure",
                    )
                if nested_mode is not None:
                    self._fail(
                        f"a {kind} action allows one nested mode",
                        child,
                        code="nvdl-multiple-nested-modes",
                    )
                if use_mode is not None:
                    self._fail(
                        "useMode and a nested mode cannot both be used",
                        child,
                        code="nvdl-conflicting-mode-usage",
                    )
                nested_mode = self._parse_mode(child, base, "forbidden")
            elif local == "context":
                contexts.append(self._parse_context(child, base))
                seen_context = True
            else:
                self._fail(
                    f"unknown NVDL element {child.tag!r}", child, code="nvdl-unknown-element"
                )
        return FullAction(
            kind=kind,
            messages=tuple(messages),
            use_mode=use_mode,
            nested_mode=nested_mode,
            contexts=tuple(contexts),
            annotations=ForeignAnnotations(foreign_attrs, tuple(foreign_elements)),
            location=self._location(element),
            extensions=tuple(post_actions.values()),
        )

    def _parse_cancel(self, element: ET.Element, parent_base: str | None) -> FullAction:
        _ = parent_base
        _attrs, foreign_attrs = self._attributes(element, set())
        post_actions: dict[str, ExtensionAction] = {}
        foreign_elements = self._only_foreign_children(element, post_actions=post_actions)
        return FullAction(
            kind="cancelNestedActions",
            annotations=ForeignAnnotations(foreign_attrs, foreign_elements),
            location=self._location(element),
            extensions=tuple(post_actions.values()),
        )

    def _parse_option(self, element: ET.Element, base: str | None) -> FullOption:
        _ = base
        attrs, foreign_attrs = self._attributes(element, {"name", "arg", "mustSupport"})
        name = self._required(attrs, "name", element)
        try:
            _validate_option_name(name)
        except ValueError as exc:
            self._fail(str(exc), element, code="nvdl-invalid-option-name", attribute="name")
        must_support = self._optional_bool(attrs.get("mustSupport"), element, "mustSupport")
        foreign_elements = self._only_foreign_children(element)
        return FullOption(
            name=name,
            arg=attrs.get("arg"),
            must_support=must_support,
            annotations=ForeignAnnotations(foreign_attrs, foreign_elements),
            location=self._location(element),
        )

    def _parse_message(self, element: ET.Element) -> FullMessage:
        language: str | None = None
        space: str | None = None
        base_value: str | None = None
        foreign: dict[str, str] = {}
        for name, value in element.attrib.items():
            uri, _local = _split_tag(name)
            if name == _XML_LANG:
                language = value
            elif name == _XML_SPACE:
                if value not in ("default", "preserve"):
                    self._fail(
                        f"invalid xml:space value {value!r}",
                        element,
                        code="nvdl-invalid-attribute-value",
                        attribute=name,
                    )
                space = value
            elif name == _XML_BASE:
                base_value = value
            elif uri is None:
                self._fail(
                    f"unknown attribute {name!r} on a message element",
                    element,
                    code="nvdl-unknown-attribute",
                    attribute=name,
                )
            elif uri in _RESERVED_EXTENSIONS:
                self._reject_extension(element, uri, attribute=name)
            elif uri in (_XML_NS, STRUCTURE_NS):
                self._fail(
                    f"unknown attribute {name!r} on a message element",
                    element,
                    code="nvdl-unknown-attribute",
                    attribute=name,
                )
            else:
                foreign[name] = value
        children = self._children(element)
        for child in children:
            self._check_extension_subtree(child, frozenset({BIND_TRANSFORM_NS}))
        if children:
            self._fail(
                "a message element holds text only",
                children[0],
                code="nvdl-invalid-message-content",
            )
        return FullMessage(
            text=element.text or "",
            language=language,
            space=space,
            base_uri=base_value,
            foreign_attributes=foreign,
            location=self._location(element),
        )

    def _parse_context(self, element: ET.Element, parent_base: str | None) -> FullContext:
        base = self._effective_base(parent_base, element)
        attrs, foreign_attrs = self._attributes(element, {"path", "useMode"})
        path = self._parse_context_path(self._required(attrs, "path", element), element)
        use_mode = self._optional_ncname(attrs.get("useMode"), element, "useMode")
        self._check_text(element)
        nested_mode: FullMode | None = None
        foreign_elements: list[ET.Element] = []
        for child in self._children(element):
            uri, local = self._split(child)
            if uri in _RESERVED_EXTENSIONS:
                self._reject_extension(child, uri)
            if uri != STRUCTURE_NS:
                foreign_elements.append(self._copy_annotation(child))
                continue
            if local != "mode":
                self._fail(
                    f"unknown NVDL element {child.tag!r}", child, code="nvdl-unknown-element"
                )
            if use_mode is not None:
                self._fail(
                    "useMode and a nested mode cannot both be used",
                    child,
                    code="nvdl-conflicting-mode-usage",
                )
            if nested_mode is not None:
                self._fail(
                    "a context allows one nested mode",
                    child,
                    code="nvdl-multiple-nested-modes",
                )
            nested_mode = self._parse_mode(child, base, "forbidden")
        return FullContext(
            path=path,
            use_mode=use_mode,
            nested_mode=nested_mode,
            annotations=ForeignAnnotations(foreign_attrs, tuple(foreign_elements)),
            location=self._location(element),
        )
