"""Independent evaluation of W3C XSLT test-catalog result assertions.

The engine under test returns a :class:`ResultSnapshot` (or a raw value); it
never classifies its own result.  This module parses the catalog's nested
assertion vocabulary, evaluates it, and raises one of three explicit harness
signals when the assertion cannot be decided:

``AssertionGap``
    The assertion family is not implemented or the result does not carry the
    data needed to evaluate it.  The runner reports ``adapter-gap``.

``AssertionDispute``
    The catalog's expectation cannot be interpreted (missing file, malformed
    expected XML, unresolvable error-code prefix, non-numeric count).  The
    runner reports ``corpus-dispute``.

``AssertionFailure``
    The actual result cannot be interpreted (for example malformed XML).  The
    runner reports ``fail``.

XPath assertions use elementpath as a shared substrate.  One ruled exception:
an expression containing a ``schema-element``/``schema-attribute`` kind test is
evaluated by :mod:`pyxsd.xpath` with the case's declared schema pool, because a
node's type annotation exists only in the XDM layer — the harness's elementpath
trees are built from serialized XML, where every node is ``xs:untyped``.  The
engine arm also builds the delivered final result tree from the raw item
sequence, so the assertion's context item is the document node the reference
runner's ``$result`` names.  No other engine code participates in a verdict,
the catalog still supplies every expected value, and the engine never
classifies a case.
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn

from elementpath import (
    DocumentNode,
    ElementNode,
    UnsupportedFeatureError,
    XPathContext,
    XPathNode,
    build_node_tree,
)
from elementpath.exceptions import ElementPathSyntaxError
from elementpath.xpath3 import XPath31Parser
from elementpath.xpath_tokens import XPathArray, XPathMap
from tests.xslt.model import XML_NS, TestCase
from tests.xslt.outcomes import EXPECTED_ERROR_FAMILY, CaseResult

from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xpath import ExpressionEnvironment, Focus, XPathEngine, XPathStaticContext
from pyxsd.xslt.errors import is_budget_alarm
from pyxsd.xslt.results import build_result_tree

if TYPE_CHECKING:  # pragma: no cover - import for type checking only
    from pyxsd.xdm.schema import SchemaPool

#: The XPath version every catalog assertion is evaluated with.
ASSERTION_XPATH_VERSION = "3.1"

#: Resolves the case's declared schema pool on demand (``None``: no
#: declarations or a non-schema-aware profile).  Lazy so an ordinary assertion
#: never pays for composing a pool.
SchemaProvider = Callable[[], "SchemaPool | None"]

#: Assertion-family names recorded as executed.  These name assertion
#: capabilities, never catalog cases.
XPATH_FAMILY = "xpath"
XML_FAMILY = "xml"
STRING_FAMILY = "string"
COUNT_FAMILY = "count"
TYPE_FAMILY = "type"
EMPTY_FAMILY = "empty"
BOOLEAN_FAMILY = "boolean"
VALUE_FAMILY = "value"
SERIALIZATION_FAMILY = "serialization"
MESSAGE_FAMILY = "message"
SECONDARY_FAMILY = "secondary"
WARNING_FAMILY = "warning"

#: XPath error-code namespace.
XQT_ERRORS_NS = "http://www.w3.org/2005/xqt-errors"

#: Standard prefixes available to assertion expressions even when the catalog
#: does not declare them.  Catalog declarations override these entries.
DEFAULT_NAMESPACES: Mapping[str, str] = {
    "xs": "http://www.w3.org/2001/XMLSchema",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "fn": "http://www.w3.org/2005/xpath-functions",
    "map": "http://www.w3.org/2005/xpath-functions/map",
    "array": "http://www.w3.org/2005/xpath-functions/array",
    "math": "http://www.w3.org/2005/xpath-functions/math",
    "err": XQT_ERRORS_NS,
    "xml": XML_NS,
    "xsl": "http://www.w3.org/1999/XSL/Transform",
}

#: Static XPath errors that mean the harness cannot evaluate the family yet.
_GAP_CODES = frozenset(
    {
        "XPST0003",
        "XPST0008",
        "XPST0017",
        "XPST0051",
        "XPST0081",
        "XQST0031",
        "XQST0059",
        "FOAP0001",
    }
)

_CATALOG_NS = "http://www.w3.org/2012/10/xslt-test-catalog"
_WRAPPER = "pyxsd-assertion-wrapper"
_MISSING = object()

#: Longest engine error detail a failure keeps, in characters.
_ERROR_DETAIL_LIMIT = 200

#: Longest expected/actual XML fragment a mismatch detail keeps, in characters.
_FRAGMENT_LIMIT = 120


class AssertionGap(Exception):
    """The harness cannot execute this assertion family."""


class AssertionDispute(Exception):
    """The catalog expectation is unusable or contradictory."""


class AssertionFailure(Exception):
    """The actual result cannot be interpreted by this assertion."""


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _in_catalog_namespace(tag: str) -> bool:
    return not tag.startswith("{") or tag.startswith(f"{{{_CATALOG_NS}}}")


def _namespace_map(declarations: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Merge standard prefixes with one assertion's in-scope declarations.

    The default namespace is deliberately dropped: an unprefixed name in an
    ``assert`` expression is in no namespace, matching the catalog schema.
    """
    namespaces = dict(DEFAULT_NAMESPACES)
    namespaces.update((prefix, uri) for prefix, uri in declarations if prefix)
    return namespaces


def _optional_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("true", "1")


@dataclass(frozen=True)
class ResultSnapshot:
    """Everything an assertion may inspect about one transformation result.

    ``raw`` is the exact principal sequence.  ``xml`` is the principal
    serialization when the principal result is one node; when ``raw`` is empty
    and ``xml`` is present, the principal result is treated as one document
    node.  ``messages`` and ``secondary`` use ``None`` to mean "the executor
    did not provide this data", which is an adapter gap rather than an empty
    result.
    """

    raw: tuple[Any, ...] = ()
    xml: str | None = None
    #: The principal result as delivered (``$result`` in ``runner/assert.xsl``),
    #: as engine XDM items: the raw item sequence when it has items, else —
    #: only then — the delivered document tree.  A tree never displaces
    #: available raw items; ``raw`` stays the comparison view and ``xml`` the
    #: serialization.  Only the schema-aware route reads this field.  Items are
    #: engine nodes compared by identity, so the field is excluded from
    #: ``ResultSnapshot`` equality; two runs of one artifact agree on the
    #: comparison view, not on object identity.
    result_items: tuple[Any, ...] = field(default=(), compare=False)
    #: Whether ``result_items`` are engine nodes the elementpath view cannot
    #: bind.  A message's value is a document node (XSLT 3.0 section 18.1)
    #: whose ``raw`` stays its string value; an assertion that needs a node
    #: context evaluates those items through the engine instead.
    engine_node_context: bool = False
    #: Whether the assertion has no context item by design.  A catalog result
    #: that binds the raw result to a variable (``<output tree="no"
    #: result-var="result"/>``) evaluates its assertion against ``$result``
    #: only, so a multi-item sequence is legal and a path step stays a gap.
    assertion_context_absent: bool = False
    serialized: str | None = None
    messages: tuple[ResultSnapshot, ...] | None = None
    secondary: Mapping[str, ResultSnapshot] | None = None
    warnings: tuple[str, ...] | None = None
    error_code: str | None = None
    error_message: str = ""
    serialization_error_code: str | None = None
    serialization_error_message: str = ""
    serialization_method: str | None = None
    serialization_encoding: str | None = None
    serialization_bom: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "raw", tuple(self.raw))
        object.__setattr__(self, "result_items", tuple(self.result_items))


@dataclass
class AssertionContext:
    """Evaluation state shared by nested assertions."""

    result: ResultSnapshot
    case: TestCase | None = None
    error_mode: bool = False
    coverage: set[str] = field(default_factory=set)
    schema: SchemaProvider | None = None

    def record(self, family: str) -> None:
        self.coverage.add(family)

    def for_result(self, result: ResultSnapshot) -> AssertionContext:
        return AssertionContext(result, self.case, self.error_mode, self.coverage, self.schema)


@dataclass(frozen=True)
class Verdict:
    """A decided assertion: pass, fail, or a strict wrong-error outcome."""

    status: str
    expected: str | None = None
    actual: str | None = None
    detail: str = ""

    @property
    def passed(self) -> bool:
        return self.status == "pass"


def _passed() -> Verdict:
    return Verdict("pass")


def _failed(detail: str = "") -> Verdict:
    return Verdict("fail", detail=detail)


def _wrong(expected: str, actual: str) -> Verdict:
    return Verdict("wrong-error", expected=expected, actual=actual)


def _one_line(text: str, limit: int) -> str:
    """One display line: newlines become spaces and *limit* bounds the result."""
    return re.sub(r"\s*[\r\n]+\s*", " ", text).strip()[:limit]


def _unexpected_error(context: AssertionContext) -> Verdict:
    """A fail verdict that keeps the error the engine actually raised.

    The runner discards a result once an error occurred, so this is the only
    place the raised code and message survive into a signature.  A
    serialization error is reported when that is what decided ``error_mode``.
    An XSLT error's message already leads with its own ``[code]`` label, which
    is dropped here so the code is not repeated.
    """
    result = context.result
    if result.error_code is not None:
        code, message = result.error_code, result.error_message
    elif result.serialization_error_code is not None:
        code, message = result.serialization_error_code, result.serialization_error_message
    else:
        code, message = None, result.error_message or result.serialization_error_message
    label = f"[{code}] " if code is not None else ""
    if label and message.startswith(label):
        message = message[len(label) :]
    message = _one_line(message, _ERROR_DETAIL_LIMIT)
    detail = (
        f"{code}: {message}"
        if code is not None and message
        else (code or message or "unknown error")
    )
    return _failed(f"unexpected error: {_one_line(detail, _ERROR_DETAIL_LIMIT)}")


class Assertion:
    """Base class for one catalog assertion element."""

    family: ClassVar[str | None] = None

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# XPath and raw-result helpers


def _raw_items(result: ResultSnapshot) -> tuple[Any, ...]:
    if result.raw:
        return result.raw
    if result.xml is not None:
        return (_document_node(result.xml),)
    return ()


def _assertion_xml_parser() -> ET.XMLParser:
    """A parser that keeps comments and processing instructions.

    ``ET.fromstring`` defaults drop both node kinds, so an assertion such as
    ``comment() = "..."`` or ``processing-instruction(x) = "..."`` could never
    see a result's comments or PIs even though the transformation emitted them.
    """
    return ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))


def _parse_actual_xml(xml: str) -> ET.Element:
    try:
        return ET.fromstring(xml, parser=_assertion_xml_parser())
    except ET.ParseError:
        try:
            return ET.fromstring(f"<{_WRAPPER}>{xml}</{_WRAPPER}>", parser=_assertion_xml_parser())
        except ET.ParseError as exc:
            raise AssertionFailure(f"actual XML result is not well formed: {exc}") from exc


def _flatten_comment_tails(element: ET.Element) -> None:
    """Move text that follows a comment/PI into ordinary text content.

    ``ET.TreeBuilder(insert_comments=True)`` stores text after a comment or PI
    in that node's ``tail``.  elementpath's element string value walks only
    element text and child tails, so without this the text disappeared from
    ``string()`` even though the comment node was present.  Re-associating the
    tail keeps both the comment and the text visible to assertions.
    """
    previous: ET.Element | None = None
    for child in list(element):
        _flatten_comment_tails(child)
        if callable(child.tag) and child.tail:
            if previous is None:
                element.text = (element.text or "") + child.tail
            else:
                previous.tail = (previous.tail or "") + child.tail
            child.tail = None
        previous = child


def _document_node(xml: str) -> Any:
    if not xml.strip():
        return build_node_tree(ET.ElementTree())
    root = _parse_actual_xml(xml)
    _flatten_comment_tails(root)
    return build_node_tree(ET.ElementTree(root))


def _xpath_value(value: Any, parser: XPath31Parser) -> Any:
    if isinstance(value, (XPathMap, XPathArray)):
        return value
    if isinstance(value, ET.ElementTree):
        return build_node_tree(value)
    if isinstance(value, ET.Element):
        return build_node_tree(value)
    if isinstance(value, Mapping):
        items = [
            (_xpath_value(key, parser), _xpath_value(item, parser)) for key, item in value.items()
        ]
        return XPathMap(parser, items)
    if isinstance(value, list):
        return XPathArray(parser, [_xpath_value(item, parser) for item in value])
    if isinstance(value, tuple):
        return XPathArray(parser, [_xpath_value(item, parser) for item in value])
    return value


_STEP_SYMBOLS = frozenset(
    {
        "(name)",
        "@",
        "attribute",
        "child",
        "descendant",
        "self",
        "parent",
        "ancestor",
        "ancestor-or-self",
        "following",
        "following-sibling",
        "preceding",
        "preceding-sibling",
        "text",
        "node",
        "comment",
        "processing-instruction",
    }
)

_TYPE_PARENT_SYMBOLS = frozenset(
    {
        ":",
        "array",
        "map",
        "function",
        "element",
        "attribute",
        "document-node",
        "schema-element",
        "schema-attribute",
        "comment",
        "text",
        "node",
        "processing-instruction",
        "empty-sequence",
        "item",
        "instance",
        "treat",
        "cast",
        "castable",
        "as",
    }
)


def _is_step(token: Any) -> bool:
    symbol = getattr(token, "symbol", None)
    return symbol in _STEP_SYMBOLS or symbol in {".", ".."} or (symbol == "*" and len(token) == 0)


def _context_node_path(ast: Any) -> bool:
    """Whether an expression has a step that needs the context item as a node.

    A bare ``.`` is valid with any context item, and a variable-rooted path
    such as ``$result/a`` does not depend on the assertion's context item.
    Relative name/axis steps at the top level, ``./a``/``.//a``, and
    context-rooted absolute paths do require a node context.  Predicate focus
    is local to the filtered sequence, so a step inside a predicate is not an
    outer-context dependency.
    """

    def walk(
        token: Any,
        *,
        local_focus: bool,
        rooted_step: bool = False,
        parent: Any | None = None,
    ) -> bool:
        symbol = getattr(token, "symbol", None)
        type_context = (
            parent is not None and getattr(parent, "symbol", None) in _TYPE_PARENT_SYMBOLS
        )
        if symbol in ("/", "//"):
            if len(token) < 2:
                return not local_focus
            left, right = token[0], token[1]
            if _is_step(left):
                if not local_focus:
                    return not type_context
                return walk(left, local_focus=True, rooted_step=True, parent=token) or walk(
                    right, local_focus=True, rooted_step=True, parent=token
                )
            return walk(left, local_focus=local_focus, parent=token) or walk(
                right, local_focus=local_focus, rooted_step=True, parent=token
            )
        if symbol == "[" and len(token) == 2:
            return walk(
                token[0], local_focus=local_focus, rooted_step=rooted_step, parent=token
            ) or walk(token[1], local_focus=True, parent=token)
        if symbol == "[":
            return any(
                walk(
                    child,
                    local_focus=local_focus,
                    rooted_step=rooted_step,
                    parent=token,
                )
                for child in token
            )
        if symbol == ".":
            return False
        if symbol == "$":
            return False
        if symbol == "(name)":
            if type_context or (parent is not None and getattr(parent, "symbol", None) == "$"):
                return False
            return not (rooted_step or local_focus)
        if _is_step(token):
            if type_context:
                return False
            return not (rooted_step or local_focus)
        return any(
            walk(
                child,
                local_focus=local_focus,
                rooted_step=rooted_step,
                parent=token,
            )
            for child in token
        )

    return walk(ast, local_focus=False)


#: Names of zero-argument functions whose omitted argument defaults to the
#: context item.  ``copy-of()`` and ``snapshot()`` are legal XSLT zero-argument
#: forms that the assertion parser cannot build a token for, while ``idref()``
#: has no legal zero-argument form (F&O 3.1 §14.5.3) and is registered
#: conservatively at this AST boundary.  The arity check in
#: ``_references_context_item`` keeps explicit-argument calls out.
_CONTEXT_DEFAULT_FUNCTIONS = frozenset(
    {
        "base-uri",
        "copy-of",
        "data",
        "document-uri",
        "generate-id",
        "has-children",
        "idref",
        "last",
        "local-name",
        "name",
        "namespace-uri",
        "node-name",
        "normalize-space",
        "number",
        "path",
        "position",
        "root",
        "snapshot",
        "string",
        "string-length",
    }
)


def _references_context_item(ast: Any) -> bool:
    """Whether an assertion expression can observe its context item.

    A result-variable assertion genuinely has no focus.  The evaluator still
    needs one context object, so the harness supplies a placeholder only after
    proving the expression cannot read it.  This check is conservative: a
    context-item expression, a context-dependent axis/name step, or a
    zero-argument function whose default argument is the context item all
    count as a reference and make the assertion a gap instead.  The registry
    holds legal zero-argument forms (F&O 3.1 §2.4 defines ``data()`` as
    atomizing the context item) and conservative entries for parser-unsupported
    or invalid forms (``copy-of()``/``snapshot()`` and the one-or-two-argument
    ``idref()`` of F&O 3.1 §14.5.3).
    """
    for token in ast.iter():
        symbol = getattr(token, "symbol", None)
        if symbol in (".", ".."):
            return True
        if symbol in _CONTEXT_DEFAULT_FUNCTIONS and len(token) == 0:
            return True
    return _context_node_path(ast)


def _context_root(item: Any) -> Any | None:
    """The root node required for absolute paths in an XPath assertion."""
    if isinstance(item, DocumentNode):
        return item
    if isinstance(item, ElementNode):
        return item.get_document_node()
    if isinstance(item, XPathNode):
        parent = getattr(item, "parent", None)
        if isinstance(parent, DocumentNode):
            return parent
        if isinstance(parent, ElementNode):
            return parent.get_document_node()
    return None


def _context_item(items: tuple[Any, ...], parser: XPath31Parser) -> Any:
    """The catalog's initial context item for an XPath assertion.

    The upstream runner supplies an empty document when ``$result`` is empty,
    the single item when there is exactly one, and the empty sequence when
    there are several.  elementpath cannot represent an absent context item,
    so a multi-item result is an explicit adapter gap rather than a substituted
    document.
    """
    if not items:
        return build_node_tree(ET.ElementTree())
    if len(items) == 1:
        return _xpath_value(items[0], parser)
    raise AssertionGap("an XPath assertion context is absent for a multi-item result")


_EQNAME = re.compile(r"Q\{([^}]*)\}([A-Za-z_][A-Za-z0-9_.-]*)")


class _AssertionParser(XPath31Parser):
    """An assertion parser that accepts EQNames in sequence-type tests.

    elementpath's kind-test grammar takes a lexical QName or ``*``; XPath 3.1
    also permits ``Q{uri}local``.  The JSON cases use that spelling inside
    ``element(Q{...}name)``, which the substrate rejects with XPST0003.  Bind a
    generated prefix for each EQName before parsing so the assertion measures
    the result rather than the harness grammar.
    """

    def parse(self, source: str) -> Any:
        counter = 0
        rewritten: list[str] = []
        index = 0
        quote: str | None = None
        while index < len(source):
            character = source[index]
            if quote is not None:
                rewritten.append(character)
                if character == quote:
                    if index + 1 < len(source) and source[index + 1] == quote:
                        # XPath doubles a quote to escape it inside a literal.
                        rewritten.append(quote)
                        index += 2
                        continue
                    quote = None
                index += 1
                continue
            if character in ("'", '"'):
                quote = character
                rewritten.append(character)
                index += 1
                continue
            match = _EQNAME.match(source, index)
            if match is not None:
                uri, local = match.groups()
                prefix = next(
                    (p for p, bound in self.namespaces.items() if bound == uri and p),
                    None,
                )
                if prefix is None:
                    counter += 1
                    prefix = f"eq{counter}"
                    self.namespaces[prefix] = uri
                rewritten.append(f"{prefix}:{local}")
                index = match.end()
                continue
            rewritten.append(character)
            index += 1
        return super().parse("".join(rewritten))


def _parser(declarations: Sequence[tuple[str, str]]) -> XPath31Parser:
    return _AssertionParser(namespaces=_namespace_map(declarations))


def _is_gap(exc: BaseException) -> bool:
    if isinstance(exc, UnsupportedFeatureError):
        return True
    if isinstance(exc, ElementPathSyntaxError):
        return True
    code = getattr(exc, "code", "") or ""
    return code.rsplit(":", 1)[-1] in _GAP_CODES


def _binding(
    declarations: Sequence[tuple[str, str]], items: tuple[Any, ...]
) -> tuple[XPath31Parser, dict[str, Any]]:
    parser = _parser(declarations)
    variables: dict[str, Any] = {"result": [_xpath_value(item, parser) for item in items]}
    return parser, variables


def _translate_evaluation_error(exc: Exception, description: str) -> NoReturn:
    if is_budget_alarm(exc):
        raise
    if _is_gap(exc):
        raise AssertionGap(f"cannot evaluate {description}: {exc}") from exc
    raise AssertionFailure(f"{description} failed: {exc}") from exc


_SCHEMA_KIND_TESTS = frozenset({"schema-element", "schema-attribute"})


def _uses_schema_kind_test(ast: Any) -> bool:
    """Whether the parsed expression contains a schema kind test.

    A structural gate on the token tree, never a substring test and never a
    message test; ``ast.iter()`` yields every token, including the child of
    ``document-node(...)`` and the SequenceType of ``instance of``.
    """
    return any(getattr(token, "symbol", None) in _SCHEMA_KIND_TESTS for token in ast.iter())


def _empty_document() -> XdmDocument:
    """An empty document node: the runner's ``$empty-doc`` counterpart.

    ``XdmDocument.parse`` cannot produce one (an empty document is not
    well-formed XML), so the node is built directly, with no children.
    """
    return XdmDocument(
        source_name="<empty>",
        source_index=SourceIndex("<empty>", b"<unused/>"),
        document_uri=None,
        base_uri=None,
    )


def _result_context_item(items: tuple[Any, ...]) -> Any:
    """The context item for the engine arm: the delivered principal result.

    The reference runner's ``$result`` is the principal result as delivered
    (``runner/assert.xsl:180-195``), and the default delivery format builds a
    final result tree, so a single parentless element is that tree's content,
    not a tree of its own.  Focusing it directly would make ``/`` a
    non-document root and wrongly decide ``document-node(...)`` false for a
    valid result.  The engine's tree builder supplies the document node and
    keeps the raw items' type annotations; re-validating that tree at the
    delivery boundary is Task 1k and is not the assertion layer's concern.

    This always sequence-normalizes: the single item is wrapped in a final
    result tree, whatever delivery format produced it.  Raw delivery
    (``<xsl:output tree="no"/>``, where the reference's ``$result`` is the
    raw pre-tree sequence) is not distinguished yet; it is a queued follow-up
    in task 1j's report and needs its own measured brief.
    """
    if not items:
        return _empty_document()
    item = items[0]
    if isinstance(item, XdmNode) and item.kind is NodeKind.ELEMENT and item.parent is None:
        return build_result_tree(items)
    return item


def _evaluate_schema_aware(
    expression: str,
    declarations: Sequence[tuple[str, str]],
    pool: SchemaPool,
    items: tuple[Any, ...],
) -> Any:
    """Evaluate one assertion with the engine, over the delivered items.

    Implements the runner's context-item rule (``runner/assert.xsl:180-195``)
    over ``result_items`` — the ruled raw-sequence reading: one item is the
    delivered principal, an empty result focuses an empty document node, and a
    multi-item result has an absent context item (the runner passes ``()``),
    which stays an explicit gap.  The pool is the case's in-scope schema
    components.  Failures are not caught here: the caller's ``try`` maps them
    through ``_translate_evaluation_error``.

    ``$result`` and the context item are the same delivered principal
    (``runner/assert.xsl:180-195`` binds both to ``$result``), so
    ``$result instance of document-node(schema-element(...))`` answers what
    ``(/) instance of ...`` answers.  An empty result keeps ``$result`` empty
    while focusing an empty document node, exactly as the reference does.
    """
    return _evaluate_engine_items(expression, declarations, items, pool=pool)


def _evaluate_engine_items(
    expression: str,
    declarations: Sequence[tuple[str, str]],
    items: tuple[Any, ...],
    *,
    pool: SchemaPool | None = None,
) -> Any:
    """Evaluate one assertion over engine XDM items under the runner's rule.

    Shared by the schema-aware route and by a snapshot whose delivered items
    the elementpath view cannot bind (a message's content document).
    """
    if len(items) > 1:
        raise AssertionGap("an XPath assertion context is absent for a multi-item result")
    context_item = _result_context_item(items)
    focus = Focus(item=context_item)
    static = XPathStaticContext(
        namespaces=_namespace_map(declarations),
        schema=pool,
        xsd_version=None if pool is None else pool.xsd_version,
    )
    engine = XPathEngine(ASSERTION_XPATH_VERSION)
    compiled = engine.compile(expression, static)
    variables = {"result": (context_item,) if items else ()}
    values = engine.evaluate(
        compiled,
        ExpressionEnvironment(variables=variables),
        focus=focus,
    )
    if len(values) == 1:
        return getattr(values[0], "value", values[0])
    return tuple(getattr(value, "value", value) for value in values)


def _node_context(result: ResultSnapshot) -> Any | None:
    """The principal result's node, re-parsed from its own serialization.

    Only markup a single node result actually produced is accepted: the
    serialization must parse as one element (or document) on its own —
    ``_node_xml`` output.  Text-shaped serializations — an xsl:message's string
    value, or a document reduced to escaped text — are not a node's markup and
    stay a gap.  Used only where the context item would otherwise be missing,
    so no assertion that decides today can change verdict.
    """
    if len(_raw_items(result)) != 1 or result.xml is None:
        return None
    try:
        parsed = ET.fromstring(result.xml, parser=_assertion_xml_parser())
    except ET.ParseError:
        return None
    _flatten_comment_tails(parsed)
    return build_node_tree(ET.ElementTree(parsed))


def _evaluate(
    expression: str,
    *,
    declarations: Sequence[tuple[str, str]],
    result: ResultSnapshot,
    schema: SchemaProvider | None = None,
) -> Any:
    """Compile and evaluate one XPath expression with ``$result`` bound.

    The schema-aware engine route is gated structurally, and the gate cannot
    change a decided verdict:

    1. gate false — no ``schema-element``/``schema-attribute`` token — runs the
       exact elementpath path run before, and the provider is never resolved;
    2. gate true — the harness parser carries no schema pool, so the
       elementpath evaluation of such an expression is an ``XPST0008`` gap
       today; the engine route therefore only ever replaces a gap;
    3. gate true but the pool is ``None`` — the elementpath path runs and the
       ``XPST0008`` gap stands;
    4. ``_node_context`` fires only inside the arm that raises ``AssertionGap``
       today, and declines everything that is not a node's own markup.
    """
    try:
        parser, variables = _binding(declarations, _raw_items(result))
        ast = parser.parse(expression)
        if schema is not None and _uses_schema_kind_test(ast):
            pool = schema()
            if pool is not None:
                return _evaluate_schema_aware(expression, declarations, pool, result.result_items)
        items = _raw_items(result)
        if result.engine_node_context and _context_node_path(ast):
            # The result's delivered items are engine nodes the elementpath
            # view cannot bind (a message's content document).  Only a node
            # context is affected: every other assertion keeps the exact path
            # it had, so a decided verdict cannot move.
            return _evaluate_engine_items(expression, declarations, result.result_items)
        # A catalog result variable means the assertion reads ``$result`` and
        # has no context item.  The evaluator requires some context object, so
        # a focus-independent expression gets an unobservable placeholder after
        # the structural check; anything that can read the focus is a gap, not
        # a verdict decided against a dummy item.
        if result.assertion_context_absent:
            if _references_context_item(ast):
                raise AssertionGap("a result-variable assertion has no context item to reference")
            context_item = ""
        else:
            context_item = _context_item(items, parser)
        root = _context_root(context_item)
        if root is None and _context_node_path(ast):
            document = _node_context(result)
            if document is not None:
                context_item = root = document
        if root is None and _context_node_path(ast):
            raise AssertionGap(
                "an XPath path step requires a node context item: "
                "elementpath would return an empty sequence instead of XPTY0020"
            )
        if root is None:
            return ast.evaluate(XPathContext(item=context_item, variables=variables))
        return ast.evaluate(XPathContext(root=root, item=context_item, variables=variables))
    except AssertionGap:
        raise
    except Exception as exc:  # elementpath's hierarchy is broad
        _translate_evaluation_error(exc, f"assertion XPath {expression!r}")


def _evaluate_context_free(
    expression: str,
    *,
    declarations: Sequence[tuple[str, str]],
    items: tuple[Any, ...] = (),
) -> Any:
    """Evaluate a constructed expression that cannot refer to the context.

    ``assert-type`` is the only caller: its expression is
    ``$result instance of <SequenceType>``, a variable reference followed by a
    sequence type.  Sequence types contain no expressions, so the placeholder
    context item cannot affect the verdict.
    """
    try:
        parser, variables = _binding(declarations, items)
        ast = parser.parse(expression)
        return ast.evaluate(XPathContext(item="", variables=variables))
    except Exception as exc:  # elementpath's hierarchy is broad
        _translate_evaluation_error(exc, f"type assertion {expression!r}")


def _as_expression_items(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (XPathMap, XPathArray)):
        return (value,)
    if isinstance(value, list):
        return tuple(value)
    return (value,)


def _evaluate_expression(
    expression: str, declarations: Sequence[tuple[str, str]]
) -> tuple[Any, ...]:
    """Evaluate a standalone expression (``assert-eq``/``assert-deep-eq``)."""
    parser = _parser(declarations)
    try:
        ast = parser.parse(expression)
        if _context_node_path(ast):
            raise AssertionGap(
                f"expected expression {expression!r} uses a context-item path "
                "but no node context is available"
            )
        return _as_expression_items(ast.evaluate(XPathContext(item="")))
    except AssertionGap:
        raise
    except Exception as exc:
        if _is_gap(exc):
            raise AssertionGap(
                f"cannot evaluate expected expression {expression!r}: {exc}"
            ) from exc
        raise AssertionDispute(f"expected expression {expression!r} failed: {exc}") from exc


def _string_value(items: tuple[Any, ...], declarations: Sequence[tuple[str, str]]) -> str:
    """The catalog's string value of the result sequence.

    ``string-join(for $r in $result return string($r), ' ')`` reads only the
    bound ``$result`` variable, never the XPath context item.  It is therefore
    evaluated context-free and works exactly for zero, one, and multiple items.
    """
    expression = "string-join(for $r in $result return string($r), ' ')"
    try:
        parser, variables = _binding(declarations, items)
        ast = parser.parse(expression)
        value = ast.evaluate(XPathContext(item="", variables=variables))
    except Exception as exc:
        _translate_evaluation_error(exc, "result string value")
    return value if isinstance(value, str) else str(value)


def _normalize_space(value: str) -> str:
    return " ".join(value.split())


# ---------------------------------------------------------------------------
# Expected-file and XML-canonicalization helpers


def _resolve_expected_file(case: TestCase | None, file: str) -> Path:
    if case is None or case.document_root is None:
        raise AssertionGap(f"cannot resolve expected file {file!r} without a corpus root")
    reference = file.split("#", 1)[0].split("?", 1)[0]
    relative = Path(reference)
    if relative.is_absolute():
        raise AssertionDispute(f"expected file {file!r} must be relative")
    base = case.result_base if case.result_base is not None else case.source.parent
    path = (case.document_root / base / relative).resolve()
    root = case.document_root.resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise AssertionDispute(f"expected file {file!r} escapes the corpus root") from exc
    if not path.is_file():
        raise AssertionDispute(f"expected file {file!r} does not exist")
    return path


def _expected_text(
    case: TestCase | None, inline: str, file: str | None, encoding: str | None = None
) -> str:
    if file is None:
        return inline
    data = _resolve_expected_file(case, file).read_bytes()
    if encoding is None:
        declaration = re.search(rb"encoding\s*=\s*[\"']([^\"']+)", data[:256])
        if declaration is not None:
            encoding = declaration.group(1).decode("ascii", "ignore")
    try:
        return data.decode(encoding or "utf-8-sig")
    except (LookupError, UnicodeDecodeError) as exc:
        raise AssertionDispute(f"cannot decode expected file {file!r}: {exc}") from exc


def _strip_xml_declaration(text: str) -> str:
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith("<?xml"):
        end = stripped.find("?>")
        if end != -1:
            return stripped[end + 2 :]
    return stripped


@dataclass(frozen=True)
class _CanonicalNode:
    kind: str
    namespace: str = ""
    local: str = ""
    prefix: str = ""
    value: str = ""
    attributes: tuple[tuple[str, str, str], ...] = ()
    children: tuple[_CanonicalNode, ...] = ()


def _split_expat_name(name: str) -> tuple[str, str, str]:
    parts = name.split("\x01")
    if len(parts) == 1:
        return "", parts[0], ""
    if len(parts) == 2:
        return parts[0], parts[1], ""
    return parts[0], parts[1], parts[2]


def _split_attribute_name(name: str) -> tuple[str, str]:
    parts = name.split("\x01")
    if len(parts) == 1:
        return "", parts[0]
    return parts[0], parts[1]


def _is_pretty_printed(xml: str) -> bool:
    """Whether an expected document indents markup across lines."""
    return re.search(r">\s*\n\s*<", xml) is not None


def _canonicalize(text: str) -> _CanonicalNode:
    document = _strip_xml_declaration(text)
    payload = f"<{_WRAPPER}>{document}</{_WRAPPER}>"
    parser = expat.ParserCreate(namespace_separator="\x01")
    parser.namespace_prefixes = True
    parser.buffer_text = True
    stack: list[list[Any]] = []
    roots: list[_CanonicalNode] = []

    def start(name: str, attributes: dict[str, str]) -> None:
        namespace, local, prefix = _split_expat_name(name)
        attrs = []
        for attr_name, attr_value in attributes.items():
            attr_namespace, attr_local = _split_attribute_name(attr_name)
            attrs.append((attr_namespace, attr_local, attr_value))
        stack.append([namespace, local, prefix, tuple(sorted(attrs)), []])

    def end(_: str) -> None:
        namespace, local, prefix, attrs, children = stack.pop()
        node = _CanonicalNode(
            "element",
            namespace=namespace,
            local=local,
            prefix=prefix,
            attributes=attrs,
            children=tuple(children),
        )
        if stack:
            stack[-1][4].append(node)
        else:
            roots.append(node)

    def characters(data: str) -> None:
        stack[-1][4].append(_CanonicalNode("text", value=data))

    def comment(data: str) -> None:
        stack[-1][4].append(_CanonicalNode("comment", value=data))

    def processing_instruction(target: str, data: str) -> None:
        stack[-1][4].append(_CanonicalNode("pi", local=target, value=data))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    parser.CommentHandler = comment
    parser.ProcessingInstructionHandler = processing_instruction
    try:
        parser.Parse(payload, True)
    except expat.ExpatError as exc:
        raise AssertionDispute(f"cannot parse XML result expectation: {exc}") from exc
    return _CanonicalNode("document", children=tuple(roots))


def _unwrap(node: _CanonicalNode) -> tuple[_CanonicalNode, ...]:
    children = node.children[0].children
    if any(child.kind == "element" for child in children):
        return tuple(
            child for child in children if not (child.kind == "text" and not child.value.strip())
        )
    return children


def _strip_pretty_whitespace(node: _CanonicalNode) -> _CanonicalNode:
    """Remove indentation text from proven element-only structures.

    Indentation is only removable where the parent holds child markup and no
    non-whitespace text: there, a whitespace-only text node is layout, not
    content.  In mixed content every text node is significant, including one
    that happens to be whitespace-only between inline elements, so it is kept.
    The recursion applies the same rule at every level, and only a
    pretty-printed expectation enables the normalization at all.
    """
    if not node.children:
        return node
    children = tuple(_strip_pretty_whitespace(child) for child in node.children)
    has_markup = any(child.kind in ("element", "comment", "pi") for child in children)
    has_text = any(child.kind == "text" and child.value.strip() for child in children)
    if has_markup and not has_text:
        children = tuple(
            child for child in children if not (child.kind == "text" and not child.value.strip())
        )
    return _CanonicalNode(
        node.kind,
        namespace=node.namespace,
        local=node.local,
        prefix=node.prefix,
        value=node.value,
        attributes=node.attributes,
        children=children,
    )


def _canonical_equal(left: _CanonicalNode, right: _CanonicalNode, ignore_prefixes: bool) -> bool:
    if left.kind != right.kind:
        return False
    if left.kind == "element":
        if (left.namespace, left.local) != (right.namespace, right.local):
            return False
        if not ignore_prefixes and left.prefix != right.prefix:
            return False
        if left.attributes != right.attributes:
            return False
        if len(left.children) != len(right.children):
            return False
        return all(
            _canonical_equal(a, b, ignore_prefixes)
            for a, b in zip(left.children, right.children, strict=True)
        )
    if left.kind in ("text", "comment"):
        return left.value == right.value
    return (left.local, left.value) == (right.local, right.value)


def _xml_equal(expected: str, actual: str, ignore_prefixes: bool) -> bool:
    expected_node = _canonicalize(expected)
    try:
        actual_node = _canonicalize(actual)
    except AssertionDispute as exc:
        raise AssertionFailure(f"actual XML result is not well formed: {exc}") from exc
    if _is_pretty_printed(expected):
        expected_node = _strip_pretty_whitespace(expected_node)
        actual_node = _strip_pretty_whitespace(actual_node)
    expected_children = _unwrap(expected_node)
    actual_children = _unwrap(actual_node)
    if len(expected_children) != len(actual_children):
        return False
    return all(
        _canonical_equal(a, b, ignore_prefixes)
        for a, b in zip(expected_children, actual_children, strict=True)
    )


def _display_name(node: _CanonicalNode) -> str:
    return f"{node.prefix}:{node.local}" if node.prefix else node.local


def _display_attribute(namespace: str, local: str) -> str:
    return f"{{{namespace}}}{local}" if namespace else local


def _escape_display(value: str) -> str:
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _render_canonical(node: _CanonicalNode) -> str:
    """One canonical node as display text; the caller bounds the length."""
    if node.kind == "element":
        name = _display_name(node)
        attributes = "".join(
            f' {_display_attribute(namespace, local)}="{_escape_display(value)}"'
            for namespace, local, value in node.attributes
        )
        children = "".join(_render_canonical(child) for child in node.children)
        return f"<{name}{attributes}>{children}</{name}>"
    if node.kind == "text":
        return _escape_display(node.value)
    if node.kind == "comment":
        return f"<!--{node.value}-->"
    return f"<?{node.local} {node.value}?>"


def _path_segments(children: Sequence[_CanonicalNode]) -> list[str | None]:
    """The path segment each child contributes, indexed siblings included."""
    totals = Counter(_display_name(child) for child in children if child.kind == "element")
    positions: Counter[str] = Counter()
    segments: list[str | None] = []
    for child in children:
        if child.kind != "element":
            segments.append(None)
            continue
        name = _display_name(child)
        positions[name] += 1
        segments.append(name if totals[name] == 1 else f"{name}[{positions[name]}]")
    return segments


def _element_difference(
    expected: _CanonicalNode,
    actual: _CanonicalNode,
    path: str,
    ignore_prefixes: bool,
) -> tuple[str, str, _CanonicalNode | None, _CanonicalNode | None] | None:
    """The first structural difference between two canonical elements.

    The result is ``(reason, path, expected node, actual node)``; a node is
    ``None`` where one document has no counterpart.  Mirrors
    :func:`_canonical_equal` so the reason names the same comparison that
    failed.
    """
    if (expected.namespace, expected.local) != (actual.namespace, actual.local):
        return ("element names differ", path, expected, actual)
    if not ignore_prefixes and expected.prefix != actual.prefix:
        return ("element prefixes differ", path, expected, actual)
    if expected.attributes != actual.attributes:
        return ("attributes differ", path, expected, actual)
    left_children = expected.children
    right_children = actual.children
    left_segments = _path_segments(left_children)
    right_segments = _path_segments(right_children)
    for index in range(max(len(left_children), len(right_children))):
        left = left_children[index] if index < len(left_children) else None
        right = right_children[index] if index < len(right_children) else None
        if left is None or right is None:
            segment = (right_segments if left is None else left_segments)[index]
            child_path = f"{path}/{segment}" if segment is not None else path
            reason = (
                "an unexpected node appeared" if left is None else "an expected node is missing"
            )
            return (reason, child_path, left, right)
        segment = left_segments[index] or right_segments[index]
        child_path = f"{path}/{segment}" if segment is not None else path
        if left.kind != right.kind:
            return ("node kinds differ", child_path, left, right)
        if left.kind == "element":
            deeper = _element_difference(left, right, child_path, ignore_prefixes)
            if deeper is not None:
                return deeper
        elif left.kind == "comment":
            if left.value != right.value:
                return ("comment text differs", path, left, right)
        elif left.kind == "text":
            if left.value != right.value:
                return ("text differs", path, left, right)
        elif (left.local, left.value) != (right.local, right.value):
            return ("processing instruction differs", path, left, right)
    return None


def _first_difference(
    expected: str, actual: str, ignore_prefixes: bool
) -> tuple[str, str, _CanonicalNode | None, _CanonicalNode | None] | None:
    """The first difference between two serialized XML documents."""
    expected_node = _canonicalize(expected)
    actual_node = _canonicalize(actual)
    if _is_pretty_printed(expected):
        expected_node = _strip_pretty_whitespace(expected_node)
        actual_node = _strip_pretty_whitespace(actual_node)
    left = _CanonicalNode("element", children=_unwrap(expected_node))
    right = _CanonicalNode("element", children=_unwrap(actual_node))
    difference = _element_difference(left, right, "", ignore_prefixes)
    if difference is None:
        return None
    reason, path, expected_node, actual_node = difference
    return reason, path or "/", expected_node, actual_node


def _xml_mismatch(expected: str, actual: str, ignore_prefixes: bool) -> str:
    """A bounded, deterministic description of one XML mismatch.

    The first line names the first differing element path, which is what a
    census signature groups on; the expected and actual fragments follow on
    their own lines.  A side that is empty or not parsed falls back to its
    length and a serialized prefix.  This never raises: a detail builder must
    not turn a comparison failure into a harness failure.
    """
    base = "actual XML differs from the expected XML"
    difference: tuple[str, str, _CanonicalNode | None, _CanonicalNode | None] | None = None
    if expected.strip() and actual.strip():
        try:
            difference = _first_difference(expected, actual, ignore_prefixes)
        except Exception:  # a detail builder never decides the verdict
            difference = None
    if difference is None:
        line = f"{base}: expected {len(expected)} characters, actual {len(actual)} characters"
        fragments = (_one_line(expected, _FRAGMENT_LIMIT), _one_line(actual, _FRAGMENT_LIMIT))
    else:
        reason, path, expected_node, actual_node = difference
        line = f"{base}: {reason} at {path}"
        fragments = (
            _one_line(_render_canonical(expected_node), _FRAGMENT_LIMIT)
            if expected_node is not None
            else "(none)",
            _one_line(_render_canonical(actual_node), _FRAGMENT_LIMIT)
            if actual_node is not None
            else "(none)",
        )
    return f"{line}\nexpected: {fragments[0]}\nactual: {fragments[1]}"


# ---------------------------------------------------------------------------
# Expected-error normalization


def _normalize_expected_code(
    code: str, declarations: Sequence[tuple[str, str]]
) -> tuple[str | None, str] | None:
    value = code.strip() or "*"
    if value == "*":
        return None
    if value.startswith("Q{"):
        uri, local = value[2:].split("}", 1)
        return (uri or None, local)
    if ":" in value:
        prefix, local = value.split(":", 1)
        namespaces = _namespace_map(declarations)
        resolved = namespaces.get(prefix)
        if resolved is None:
            raise AssertionDispute(f"unresolved error-code prefix {prefix!r} in {code!r}")
        return (resolved, local)
    return (XQT_ERRORS_NS, value)


def _normalize_actual_code(code: str) -> tuple[str | None, str]:
    value = code.strip()
    if value.startswith("Q{"):
        uri, local = value[2:].split("}", 1)
        return (uri or None, local)
    if value.startswith("{"):
        # The engine reports a non-``err:`` dynamic error code in Clark
        # notation (``{uri}local``); the catalog writes the same code as an
        # EQName (``Q{uri}local``).  Both name one code.
        uri, _, local = value[1:].partition("}")
        return (uri or None, local)
    if ":" in value:
        prefix, local = value.split(":", 1)
        if prefix == "err":
            return (XQT_ERRORS_NS, local)
        return (None, value)
    return (XQT_ERRORS_NS, value)


def _display_code(code: tuple[str | None, str] | None) -> str:
    if code is None:
        return "*"
    uri, local = code
    if uri == XQT_ERRORS_NS:
        return local
    if uri is None:
        return f"Q{{}}{local}"
    return f"Q{{{uri}}}{local}"


def _actual_error_code(result: ResultSnapshot) -> str | None:
    return result.error_code if result.error_code is not None else result.serialization_error_code


def _compare_error(
    expected: str, result: ResultSnapshot, declarations: Sequence[tuple[str, str]]
) -> Verdict:
    expected_code = _normalize_expected_code(expected, declarations)
    expected_display = _display_code(expected_code)
    actual_raw = _actual_error_code(result)
    assert actual_raw is not None
    actual_code = _normalize_actual_code(actual_raw)
    actual_display = _display_code(actual_code)
    if expected_code is None:
        return Verdict("pass", expected="*", actual=actual_display)
    if expected_code == actual_code:
        return Verdict("pass", expected=expected_display, actual=actual_display)
    return _wrong(expected_display, actual_display)


# ---------------------------------------------------------------------------
# Assertion implementations


@dataclass(frozen=True)
class AssertionXPath(Assertion):
    expression: str
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = XPATH_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        value = _evaluate(
            f"boolean(({self.expression}))",
            declarations=self.namespaces,
            result=context.result,
            schema=context.schema,
        )
        context.record(XPATH_FAMILY)
        return (
            _passed() if bool(value) else _failed(f"assert expression {self.expression!r} is false")
        )


@dataclass(frozen=True)
class AssertionXML(Assertion):
    expected: str = ""
    file: str | None = None
    ignore_prefixes: bool = False
    xml_version: str | None = None
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = XML_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        if self.xml_version == "1.1":
            raise AssertionGap("XML 1.1 expected results are not supported")
        actual = context.result.xml
        if actual is None:
            raise AssertionGap("assert-xml needs the principal XML result")
        context.record(XML_FAMILY)
        expected = _expected_text(context.case, self.expected, self.file)
        if _xml_equal(expected, actual, self.ignore_prefixes):
            return _passed()
        return _failed(_xml_mismatch(expected, actual, self.ignore_prefixes))


@dataclass(frozen=True)
class AssertionStringValue(Assertion):
    expected: str = ""
    normalize_space: bool = True
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = STRING_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        context.record(STRING_FAMILY)
        actual = _string_value(_raw_items(context.result), self.namespaces)
        expected = self.expected
        if self.normalize_space:
            actual = _normalize_space(actual)
            expected = _normalize_space(expected)
        if actual == expected:
            return _passed()
        return _failed("result string value differs")


@dataclass(frozen=True)
class AssertionCount(Assertion):
    count: int
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = COUNT_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        context.record(COUNT_FAMILY)
        items = _raw_items(context.result)
        if len(items) == self.count:
            return _passed()
        return _failed(f"expected {self.count} items but found {len(items)}")


@dataclass(frozen=True)
class AssertionType(Assertion):
    type_name: str
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = TYPE_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        matched = _evaluate_context_free(
            f"$result instance of {self.type_name}",
            declarations=self.namespaces,
            items=_raw_items(context.result),
        )
        context.record(TYPE_FAMILY)
        return (
            _passed()
            if bool(matched)
            else _failed(f"result is not an instance of {self.type_name}")
        )


@dataclass(frozen=True)
class AssertionEmpty(Assertion):
    expression: str | None = None
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = EMPTY_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        if self.expression is None:
            context.record(EMPTY_FAMILY)
            return _passed() if not _raw_items(context.result) else _failed("result is not empty")
        value = _evaluate(
            f"empty(({self.expression}))",
            declarations=self.namespaces,
            result=context.result,
            schema=context.schema,
        )
        context.record(EMPTY_FAMILY)
        return _passed() if bool(value) else _failed(f"expression {self.expression!r} is not empty")


@dataclass(frozen=True)
class AssertionTrue(Assertion):
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = BOOLEAN_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        context.record(BOOLEAN_FAMILY)
        items = _raw_items(context.result)
        if len(items) == 1 and items[0] is True:
            return _passed()
        return _failed("result is not the singleton boolean true()")


@dataclass(frozen=True)
class AssertionFalse(Assertion):
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = BOOLEAN_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        context.record(BOOLEAN_FAMILY)
        items = _raw_items(context.result)
        if len(items) == 1 and items[0] is False:
            return _passed()
        return _failed("result is not the singleton boolean false()")


def _deep_equal(actual: Sequence[Any], expected: Sequence[Any]) -> bool:
    from elementpath.compare import deep_equal

    try:
        return bool(deep_equal(actual, expected))
    except Exception as exc:
        raise AssertionFailure(f"values are not deep-equal comparable: {exc}") from exc


@dataclass(frozen=True)
class AssertionEq(Assertion):
    expected: str
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = VALUE_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        expected_items = _evaluate_expression(f"({self.expected})", self.namespaces)
        actual_items = _raw_items(context.result)
        parser = _parser(self.namespaces)
        actual_values = [_xpath_value(item, parser) for item in actual_items]
        expected_values = list(expected_items)
        context.record(VALUE_FAMILY)
        if len(actual_values) != 1 or len(expected_values) != 1:
            return _failed("assert-eq requires singleton sequences")
        return (
            _passed()
            if _deep_equal([actual_values[0]], [expected_values[0]])
            else _failed("assert-eq values differ")
        )


@dataclass(frozen=True)
class AssertionDeepEq(Assertion):
    expected: str
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = VALUE_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        expected_items = _evaluate_expression(f"({self.expected})", self.namespaces)
        actual_items = _raw_items(context.result)
        parser = _parser(self.namespaces)
        actual_values = [_xpath_value(item, parser) for item in actual_items]
        context.record(VALUE_FAMILY)
        return (
            _passed()
            if _deep_equal(actual_values, list(expected_items))
            else _failed("assert-deep-eq sequences differ")
        )


@dataclass(frozen=True)
class AssertionPermutation(Assertion):
    expected: str
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = VALUE_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        expected_items = list(_evaluate_expression(f"({self.expected})", self.namespaces))
        actual_items = list(_raw_items(context.result))
        parser = _parser(self.namespaces)
        actual_values = [_xpath_value(item, parser) for item in actual_items]
        context.record(VALUE_FAMILY)
        if len(actual_values) != len(expected_items):
            return _failed("assert-permutation sequences have different lengths")
        remaining = list(expected_items)
        for actual in actual_values:
            for index, expected in enumerate(remaining):
                if _deep_equal([actual], [expected]):
                    remaining.pop(index)
                    break
            else:
                return _failed("assert-permutation sequences differ")
        return _passed() if not remaining else _failed("assert-permutation sequences differ")


@dataclass(frozen=True)
class AssertionMessage(Assertion):
    assertion: Assertion
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = MESSAGE_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        messages = context.result.messages
        if messages is None:
            raise AssertionGap("the result does not provide messages")
        context.record(MESSAGE_FAMILY)
        pending_gap: AssertionGap | None = None
        for message in messages:
            try:
                verdict = self.assertion.evaluate_verdict(context.for_result(message))
            except AssertionGap as exc:
                pending_gap = exc
                continue
            if verdict.passed:
                return verdict
        if pending_gap is not None:
            raise pending_gap
        return _failed("no message satisfies the expected assertion")


@dataclass(frozen=True)
class AssertionResultDocument(Assertion):
    uri: str
    assertion: Assertion
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = SECONDARY_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        secondary = context.result.secondary
        if secondary is None:
            raise AssertionGap("the result does not provide secondary results")
        context.record(SECONDARY_FAMILY)
        candidates = [self.uri]
        if context.case is not None:
            candidates.append(f"{context.case.local_name}/{self.uri}")
            candidates.append(f"{context.case.name}/{self.uri}")
        for candidate in candidates:
            if candidate in secondary:
                return self.assertion.evaluate_verdict(context.for_result(secondary[candidate]))
        suffix = "/" + self.uri.lstrip("/")
        matches = sorted(key for key in secondary if key.endswith(suffix))
        if len(matches) > 1:
            raise AssertionGap(f"secondary result {self.uri!r} is ambiguous")
        if matches:
            return self.assertion.evaluate_verdict(context.for_result(secondary[matches[0]]))
        return _failed(f"secondary result {self.uri!r} was not produced")


@dataclass(frozen=True)
class AssertionSerialization(Assertion):
    """Compare the engine's serialized result with the expected text.

    ``method`` is comparison metadata, not a requirement on the engine: the
    catalog schema says it "identifies the output method used for serialization,
    which affects the way in which the actual results can be compared", and the
    reference corpus runner compares the serialized string alone.  The expected
    file is already serialized text, so a declared method that differs from the
    engine's own reported method is a diagnostic, never a gap.  ``bom``,
    ``encoding``, ``ignore_prefixes``, and the text comparison stay strict.
    """

    expected: str = ""
    file: str | None = None
    method: str | None = None
    encoding: str | None = None
    bom: bool | None = None
    ignore_prefixes: bool = False
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = SERIALIZATION_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        if self.ignore_prefixes:
            raise AssertionGap("prefix-insensitive serialization comparison is not implemented")
        actual = context.result.serialized
        if actual is None:
            raise AssertionGap("assert-serialization needs the engine serialization")
        context.record(SERIALIZATION_FAMILY)
        if self.bom is not None:
            if context.result.serialization_bom is None:
                raise AssertionGap("serialization BOM state is unavailable")
            if context.result.serialization_bom != self.bom:
                return _failed("serialization BOM differs")
        if self.encoding is not None:
            actual_encoding = context.result.serialization_encoding
            if actual_encoding is None:
                raise AssertionGap("the serialization encoding is unavailable")
            if self.encoding != actual_encoding:
                return _failed("serialization encoding differs")
        expected = _expected_text(context.case, self.expected, self.file, self.encoding)
        if actual.replace("\r\n", "\n").replace("\r", "\n") == expected.replace(
            "\r\n", "\n"
        ).replace("\r", "\n"):
            return _passed()
        return _failed("serialization differs from the expected text")


@dataclass(frozen=True)
class AssertionSerializationMatches(Assertion):
    pattern: str = ""
    file: str | None = None
    flags: str = ""
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = SERIALIZATION_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        actual = context.result.serialized
        if actual is None:
            raise AssertionGap("serialization-matches needs the engine serialization")
        context.record(SERIALIZATION_FAMILY)
        pattern = _expected_text(context.case, self.pattern, self.file)
        parser = _parser(self.namespaces)
        try:
            ast = parser.parse("matches($value, $pattern, $flags)")
            matched = ast.evaluate(
                XPathContext(
                    item="",
                    variables={"value": actual, "pattern": pattern, "flags": self.flags},
                )
            )
        except Exception as exc:
            raise AssertionDispute(f"invalid serialization pattern {pattern!r}: {exc}") from exc
        return _passed() if bool(matched) else _failed("serialization does not match the pattern")


@dataclass(frozen=True)
class AssertionSerializationError(Assertion):
    code: str = "*"
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = EXPECTED_ERROR_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        context.record(EXPECTED_ERROR_FAMILY)
        if not context.error_mode:
            expected = _display_code(_normalize_expected_code(self.code, self.namespaces))
            return Verdict(
                "fail", expected=expected, detail=f"expected serialization error {expected}"
            )
        return _compare_error(self.code, context.result, self.namespaces)


@dataclass(frozen=True)
class AssertionExpectedError(Assertion):
    code: str = "*"
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = EXPECTED_ERROR_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        context.record(EXPECTED_ERROR_FAMILY)
        if not context.error_mode:
            expected = _display_code(_normalize_expected_code(self.code, self.namespaces))
            return Verdict(
                "fail", expected=expected, detail=f"expected error {expected} but none was raised"
            )
        return _compare_error(self.code, context.result, self.namespaces)


@dataclass(frozen=True)
class AssertionWarning(Assertion):
    namespaces: tuple[tuple[str, str], ...] = ()
    family: ClassVar[str] = WARNING_FAMILY

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            return _unexpected_error(context)
        warnings = context.result.warnings
        if warnings is None:
            raise AssertionGap("the result does not provide warnings")
        context.record(WARNING_FAMILY)
        return _passed() if warnings else _failed("no warning was emitted")


@dataclass(frozen=True)
class UnsupportedAssertion(Assertion):
    name: str
    namespaces: tuple[tuple[str, str], ...] = ()

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        raise AssertionGap(f"unsupported assertion {self.name!r}")


@dataclass(frozen=True)
class AllOf(Assertion):
    assertions: tuple[Assertion, ...]
    namespaces: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "assertions", tuple(self.assertions))

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        first_wrong: Verdict | None = None
        first_gap: AssertionGap | None = None
        for assertion in self.assertions:
            try:
                verdict = assertion.evaluate_verdict(context)
            except AssertionGap as exc:
                first_gap = first_gap or exc
                continue
            if verdict.status == "fail":
                return verdict
            if verdict.status == "wrong-error":
                first_wrong = first_wrong or verdict
        if first_wrong is not None:
            return first_wrong
        if first_gap is not None:
            raise first_gap
        return _passed()


@dataclass(frozen=True)
class AnyOf(Assertion):
    assertions: tuple[Assertion, ...]
    namespaces: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "assertions", tuple(self.assertions))

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        first_wrong: Verdict | None = None
        first_gap: AssertionGap | None = None
        for assertion in self.assertions:
            try:
                verdict = assertion.evaluate_verdict(context)
            except AssertionGap as exc:
                first_gap = first_gap or exc
                continue
            if verdict.passed:
                return verdict
            if verdict.status == "wrong-error":
                first_wrong = first_wrong or verdict
        if first_wrong is not None:
            return first_wrong
        if first_gap is not None:
            raise first_gap
        return _failed("no alternative assertion passed")


@dataclass(frozen=True)
class Not(Assertion):
    assertion: Assertion
    namespaces: tuple[tuple[str, str], ...] = ()

    def evaluate_verdict(self, context: AssertionContext) -> Verdict:
        if context.error_mode:
            # Mirrors the catalog runner's ``expects-error`` mode: a ``not``
            # wrapper cannot accept any error.
            return _failed("a not() assertion cannot accept an error result")
        verdict = self.assertion.evaluate_verdict(context)
        if verdict.passed:
            return _failed("the negated assertion passed")
        return _passed()


# ---------------------------------------------------------------------------
# Parsing


def _xml_namespace_scopes(xml: str) -> tuple[tuple[tuple[str, str], ...], ...]:
    """Recover in-scope namespaces from a serialized assertion document."""
    scopes: list[tuple[tuple[str, str], ...]] = []
    stack: list[dict[str, str]] = []
    pending: list[tuple[str, str]] = []
    try:
        for event, element in ET.iterparse(io.StringIO(xml), events=("start", "start-ns", "end")):
            if event == "start-ns":
                pending.append((element[0] or "", element[1]))
            elif event == "start":
                scope = dict(stack[-1]) if stack else {}
                scope.update(pending)
                pending = []
                stack.append(scope)
                scopes.append(tuple(scope.items()))
            else:
                stack.pop()
    except ET.ParseError:
        return ()
    return tuple(scopes)


def _single_child(element: ET.Element) -> ET.Element:
    children = [child for child in element if isinstance(child.tag, str)]
    if len(children) != 1:
        raise AssertionDispute(f"<{_local_name(element.tag)}> requires exactly one assertion child")
    return children[0]


def _assertion_text(element: ET.Element) -> str:
    return element.text or ""


def _build_assertion(element: ET.Element, scopes: Any) -> Assertion:
    scope = next(scopes, ())
    name = _local_name(element.tag)
    text = _assertion_text(element)
    if name == "assert":
        return AssertionXPath(text, namespaces=scope)
    if name == "assert-xml":
        return AssertionXML(
            text,
            file=element.get("file"),
            ignore_prefixes=_optional_bool(element.get("ignore-prefixes")),
            xml_version=element.get("xml-version"),
            namespaces=scope,
        )
    if name == "assert-string-value":
        return AssertionStringValue(
            text,
            normalize_space=_optional_bool(element.get("normalize-space"), True),
            namespaces=scope,
        )
    if name == "assert-count":
        value = text.strip()
        try:
            count = int(value)
        except ValueError as exc:
            raise AssertionDispute(f"assert-count value {value!r} is not an integer") from exc
        return AssertionCount(count, namespaces=scope)
    if name == "assert-type":
        return AssertionType(text.strip(), namespaces=scope)
    if name == "assert-empty":
        return AssertionEmpty(text.strip() or None, namespaces=scope)
    if name == "assert-true":
        return AssertionTrue(namespaces=scope)
    if name == "assert-false":
        return AssertionFalse(namespaces=scope)
    if name == "assert-eq":
        return AssertionEq(text, namespaces=scope)
    if name == "assert-deep-eq":
        return AssertionDeepEq(text, namespaces=scope)
    if name == "assert-permutation":
        return AssertionPermutation(text, namespaces=scope)
    if name == "assert-message":
        return AssertionMessage(_build_assertion(_single_child(element), scopes), namespaces=scope)
    if name == "assert-result-document":
        uri = element.get("uri")
        if uri is None or not uri.strip():
            raise AssertionDispute("assert-result-document requires a uri attribute")
        return AssertionResultDocument(
            uri.strip(), _build_assertion(_single_child(element), scopes), namespaces=scope
        )
    if name == "assert-serialization":
        return AssertionSerialization(
            text,
            file=element.get("file"),
            method=element.get("method"),
            encoding=element.get("encoding"),
            bom=_optional_bool(element.get("bom")) if element.get("bom") is not None else None,
            ignore_prefixes=_optional_bool(element.get("ignore-prefixes")),
            namespaces=scope,
        )
    if name == "serialization-matches":
        return AssertionSerializationMatches(
            text,
            file=element.get("file"),
            flags=element.get("flags") or "",
            namespaces=scope,
        )
    if name == "assert-serialization-error":
        return AssertionSerializationError(element.get("code") or "*", namespaces=scope)
    if name == "assert-warning":
        return AssertionWarning(namespaces=scope)
    if name == "error":
        return AssertionExpectedError(element.get("code") or "*", namespaces=scope)
    if name == "all-of":
        return AllOf(
            tuple(
                _build_assertion(child, scopes) for child in element if isinstance(child.tag, str)
            ),
            namespaces=scope,
        )
    if name == "any-of":
        return AnyOf(
            tuple(
                _build_assertion(child, scopes) for child in element if isinstance(child.tag, str)
            ),
            namespaces=scope,
        )
    if name == "not":
        return Not(_build_assertion(_single_child(element), scopes), namespaces=scope)
    return UnsupportedAssertion(name, namespaces=scope)


def parse_result(
    result_xml: str,
    namespace_scopes: tuple[tuple[tuple[str, str], ...], ...] = (),
) -> Assertion:
    """Parse a catalog ``<result>`` fragment into a nested assertion tree."""
    if not result_xml.strip():
        raise AssertionDispute("test case has no expected result")
    try:
        root = ET.fromstring(result_xml)
    except ET.ParseError as exc:
        raise AssertionDispute(f"expected result is not well formed: {exc}") from exc
    if not _in_catalog_namespace(root.tag) or _local_name(root.tag) != "result":
        raise AssertionDispute(f"expected a <result> document, found <{_local_name(root.tag)}>")
    children = [child for child in root if isinstance(child.tag, str)]
    if len(children) != 1:
        raise AssertionDispute(
            f"a <result> must contain exactly one assertion, found {len(children)}"
        )
    scopes = list(namespace_scopes) if namespace_scopes else list(_xml_namespace_scopes(result_xml))
    element_count = len(list(root.iter()))
    if len(scopes) < element_count:
        scopes.extend([()] * (element_count - len(scopes)))
    iterator = iter(scopes)
    next(iterator, ())  # the <result> element itself
    return _build_assertion(children[0], iterator)


# ---------------------------------------------------------------------------
# Public entry points


def _as_sequence(value: Any) -> tuple[Any, ...]:
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    return (value,)


def evaluate_assertion(
    assertion: Assertion,
    *,
    raw_result: Any = _MISSING,
    result: ResultSnapshot | None = None,
    case: TestCase | None = None,
    schema: SchemaProvider | None = None,
) -> bool:
    """Evaluate one assertion against a raw value or a result snapshot.

    A raw value is one item unless it is a tuple/list, which is treated as a
    sequence.  ``AssertionGap`` and ``AssertionDispute`` propagate so callers
    can report the honest harness outcome; an unusable actual result is a
    false assertion.  *schema* resolves the case's declared schema pool for
    the schema-aware route, and is never called for an ordinary assertion.
    """
    if result is None:
        value = () if raw_result is _MISSING else _as_sequence(raw_result)
        result = ResultSnapshot(raw=value)
    context = AssertionContext(
        result,
        case=case,
        error_mode=_actual_error_code(result) is not None,
        schema=schema,
    )
    try:
        return assertion.evaluate_verdict(context).passed
    except AssertionFailure:
        return False


def assert_case(
    case: TestCase,
    result: ResultSnapshot | None = None,
    *,
    raw_result: Any = _MISSING,
    schema: SchemaProvider | None = None,
) -> CaseResult:
    """Decide one catalog case from its actual result."""
    if result is None:
        value = () if raw_result is _MISSING else _as_sequence(raw_result)
        result = ResultSnapshot(raw=value)
    if not case.result_xml.strip():
        return CaseResult.corpus_dispute(case.name, detail="test case has no expected result")
    try:
        assertion = parse_result(case.result_xml, case.namespace_scopes)
    except AssertionDispute as exc:
        return CaseResult.corpus_dispute(case.name, detail=str(exc))
    actual_code = _actual_error_code(result)
    context = AssertionContext(
        result,
        case=case,
        error_mode=actual_code is not None,
        schema=schema,
    )
    try:
        verdict = assertion.evaluate_verdict(context)
    except AssertionGap as exc:
        return CaseResult.adapter_gap(case.name, detail=str(exc), coverage=context.coverage)
    except AssertionDispute as exc:
        return CaseResult.corpus_dispute(case.name, detail=str(exc), coverage=context.coverage)
    except AssertionFailure as exc:
        return CaseResult.failed(case.name, message=str(exc), coverage=context.coverage)
    if verdict.status == "wrong-error":
        return CaseResult.expected_error(
            verdict.expected or "*",
            verdict.actual,
            name=case.name,
            coverage=context.coverage,
        )
    if verdict.passed:
        if context.error_mode:
            return CaseResult.expected_error(
                verdict.expected or "*",
                verdict.actual or actual_code,
                name=case.name,
                coverage=context.coverage,
            )
        return CaseResult.passed(case.name, coverage=context.coverage)
    if verdict.expected is not None:
        return CaseResult.expected_error(
            verdict.expected,
            verdict.actual,
            name=case.name,
            coverage=context.coverage,
        )
    return CaseResult.failed(case.name, message=verdict.detail, coverage=context.coverage)
