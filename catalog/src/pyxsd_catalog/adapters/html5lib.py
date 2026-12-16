"""Import recovered HTML text into an XHTML-namespaced XDM document.

html5lib is an optional dependency of the ``pyxsd-catalog[html5lib]`` extra
and is imported lazily, only when the provider is probed or an HTML occurrence
is imported; importing this module never imports html5lib or a renderer. The
HTML5 parser uses its ElementTree tree builder with XHTML namespacing, and
the recovered tree is converted through the existing XML/XDM parser. Parser
recovery errors are returned as native report evidence rather than validation
results. No script is executed, no subresource is fetched, and an HTML doctype
never triggers DTD validation.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

from pyxsd.pipeline.adapters import AdapterContext, ImportOutcome
from pyxsd.pipeline.documents import Occurrence, PipelineDocument
from pyxsd.pipeline.errors import (
    AdapterExecutionError,
    CapabilityUnavailable,
    Remediation,
)
from pyxsd.pipeline.values import DocumentProvenance, FormatRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.xdm import XdmAtomic
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xsd_data_types import Base64Binary

if TYPE_CHECKING:
    from pyxsd.providers.base import ProviderContext

__all__ = [
    "HTML_FORMAT",
    "Html5libProvider",
    "HtmlImportAdapter",
    "HtmlImportIssue",
    "HtmlImportReport",
    "provider",
]

_CAPABILITY = "parse.html5.xdm"
_ADAPTER_ID = "import.html5.xdm"
_XHTML_NS = "http://www.w3.org/1999/xhtml"
_REMEDIATION_SUMMARY = "Install html5lib with the pyxsd-catalog[html5lib] extra."

#: The runtime format of an imported HTML document.
HTML_FORMAT = FormatRef("text/html", representation="xdm-document")


@dataclass(frozen=True, slots=True)
class HtmlImportIssue:
    """One HTML5 parser recovery diagnostic with its source location.

    ``message`` describes the parser error; ``line`` and ``column`` are the
    parser's one-based line and column where the parser reports them.
    """

    message: str
    line: int | None = None
    column: int | None = None


@dataclass(frozen=True, slots=True)
class HtmlImportReport:
    """Native html5lib evidence returned with one imported HTML document.

    ``parser_version`` is the observed html5lib distribution version,
    ``encoding`` is the encodings evidence detected from declarations or the
    text input, and ``issues`` is the parser's recovery diagnostics in parser
    order. Recovery issues are evidence, not a validation verdict.
    """

    parser_version: str
    encoding: str | None
    issues: tuple[HtmlImportIssue, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "issues", tuple(self.issues))


def _remediation() -> Remediation:
    return Remediation(
        _REMEDIATION_SUMMARY,
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
    )


def _import_html5lib() -> Any:
    """Import and validate the optional html5lib package."""
    module = import_module("html5lib")
    parser = getattr(module, "HTMLParser", None)
    if not callable(parser):
        raise ImportError("html5lib.HTMLParser is unavailable")
    builder = getattr(module, "getTreeBuilder", None)
    if not callable(builder):
        raise ImportError("html5lib.getTreeBuilder is unavailable")
    return module


def _load_html5lib() -> Any:
    """Return html5lib or raise :class:`CapabilityUnavailable` with remediation."""
    try:
        return _import_html5lib()
    except (ImportError, OSError) as exc:
        raise CapabilityUnavailable(
            "capability-unavailable",
            _REMEDIATION_SUMMARY,
            adapter_id=_ADAPTER_ID,
            capabilities=(_CAPABILITY,),
            remediation=_remediation(),
        ) from exc


def _html5lib_version(module: Any) -> str | None:
    try:
        return version("html5lib")
    except PackageNotFoundError:
        candidate = getattr(module, "__version__", None)
        return candidate if isinstance(candidate, str) and candidate else None


def _parser_version(module: Any) -> str:
    value = _html5lib_version(module)
    return "unknown" if value is None else value


def _html_text(item: Any, context: AdapterContext, adapter_id: str) -> str:
    if (
        isinstance(item, XdmAtomic)
        and isinstance(item.value, str)
        and not isinstance(item.value, Base64Binary)
    ):
        return item.string_value
    if isinstance(item, XdmNode) and item.kind is NodeKind.TEXT:
        return item.string_value
    raise AdapterExecutionError(
        f"action {context.action_id!r} requires an HTML string atomic or text node",
        adapter_id=adapter_id,
        reason="shape",
    )


def _make_parser(module: Any) -> Any:
    return module.HTMLParser(
        tree=module.getTreeBuilder("etree"),
        namespaceHTMLElements=True,
    )


def _issue_message(code: str, datavars: Any) -> str:
    if not datavars:
        return code
    details = ", ".join(f"{key}={value}" for key, value in sorted(datavars.items()))
    return f"{code}: {details}"


def _issues(errors: Any) -> tuple[HtmlImportIssue, ...]:
    issues: list[HtmlImportIssue] = []
    for position, code, datavars in errors:
        line, column = position
        issues.append(
            HtmlImportIssue(_issue_message(str(code), datavars), line=line, column=column)
        )
    return tuple(issues)


def _has_meta_encoding(tree: ET.Element) -> bool:
    for element in tree.iter(f"{{{_XHTML_NS}}}meta"):
        if element.attrib.get("charset"):
            return True
        http_equiv = element.attrib.get("http-equiv", "").strip().casefold()
        content = element.attrib.get("content", "").casefold()
        if http_equiv == "content-type" and "charset" in content:
            return True
    return False


def _encoding_evidence(module: Any, text: str, tree: ET.Element) -> str:
    probe = _make_parser(module)
    probe.parse(text.encode("utf-8"))
    encoding, certainty = probe.tokenizer.stream.charEncoding
    name = encoding.name
    if certainty == "certain" or _has_meta_encoding(tree):
        return name
    return "utf-8"


def _parse_html(module: Any, text: str, source_name: str) -> tuple[XdmDocument, HtmlImportReport]:
    if text.startswith("\ufeff"):
        text = text[1:]
    parser = _make_parser(module)
    tree = parser.parse(text)
    issues = _issues(parser.errors)
    encoding = _encoding_evidence(module, text, tree)
    report = HtmlImportReport(_parser_version(module), encoding, issues)
    xml = ET.tostring(tree, encoding="utf-8")
    xdm = XdmDocument.parse(xml, source_name=source_name)
    return xdm, report


@dataclass(frozen=True, slots=True)
class HtmlImportAdapter:
    """Import HTML text as an XHTML-namespaced XDM document with html5lib.

    The selected occurrence item must be a text node or an ``xs:string``
    atomic. The primary document format is
    ``FormatRef("text/html", representation="xdm-document")`` and the native
    value is an :class:`HtmlImportReport` containing parser errors and
    encoding evidence. The recovered tree is produced by html5lib's HTML5
    parser with the ElementTree builder and XHTML namespacing, then converted
    through the existing XDM XML parser. No script is executed, no resource is
    fetched, and no DTD is validated.

    :raises TypeError: If the occurrence or context has the wrong type.
    :raises ~pyxsd.pipeline.errors.CapabilityUnavailable: If html5lib is not
        importable; the remediation names the ``pyxsd-catalog[html5lib]`` extra.
    :raises ~pyxsd.pipeline.errors.AdapterExecutionError: If the selected item
        is neither an HTML string atomic nor a text node.
    """

    adapter_id: str = _ADAPTER_ID
    config_digest: str | None = None

    def import_occurrence(self, occurrence: Occurrence, context: AdapterContext) -> ImportOutcome:
        """Import one HTML occurrence and return its document and native report."""
        if type(occurrence) is not Occurrence:
            raise TypeError("occurrence must be an Occurrence")
        if type(context) is not AdapterContext:
            raise TypeError("context must be an AdapterContext")
        module = _load_html5lib()
        text = _html_text(occurrence.item, context, self.adapter_id)
        xdm, report = _parse_html(module, text, occurrence.origin.source.source_id)
        provenance = DocumentProvenance(
            occurrence.origin.source,
            (occurrence.origin,),
            action_id=context.action_id,
            details={
                "parser_version": report.parser_version,
                "encoding": report.encoding or "",
            },
        )
        document = PipelineDocument((xdm,), HTML_FORMAT, provenance=provenance)
        return ImportOutcome(document, native=report)


class Html5libProvider:
    """Probe whether html5lib is importable for HTML5-to-XDM import.

    The capability ``parse.html5.xdm`` is advertised only when html5lib can be
    imported. Available probes report html5lib's observed name and
    distribution version; unavailable probes carry remediation naming the
    ``pyxsd-catalog[html5lib]`` extra.
    """

    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Report html5lib import capability without parsing a document."""
        try:
            module = _import_html5lib()
        except (ImportError, OSError) as exc:
            return ProviderProbe(
                context.provider_id,
                False,
                frozenset(),
                None,
                None,
                {"error": f"{type(exc).__name__}: {exc}"},
                _remediation(),
            )
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({_CAPABILITY}),
            "html5lib",
            _html5lib_version(module),
            {},
            None,
        )


provider = Html5libProvider
