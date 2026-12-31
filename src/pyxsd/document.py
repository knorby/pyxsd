"""The instance document: the interaction hub.

A :class:`Document` pairs a compiled :class:`~pyxsd.schema.Schema` (or
``None`` for a schemaless document) with one bound instance tree and the
merged :class:`~pyxsd.validation.ValidationReport` for the run (schema-phase
issues followed by this document's instance-phase issues). It is what
:meth:`pyxsd.schema.Schema.parse` returns, and the object callers
inspect (``report``/``is_valid``/``require_valid``) and write out
(``write``/``to_string``).
"""

from __future__ import annotations

import json
import logging
import os.path
from collections.abc import Callable, Iterator, Mapping
from io import StringIO
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

from pyxsd.exceptions import PyXSDError, ValidationError
from pyxsd.extension_validation import _ValidationOwner
from pyxsd.locations import IssueLocation, NodeLookup, ParseProvenance
from pyxsd.tree import iter_tree
from pyxsd.validation import ValidationReport
from pyxsd.writers.xml_tree_writer import XmlTreeWriter

if TYPE_CHECKING:
    from pyxsd.data_conversion.contracts import Fidelity, FormatName, JsonValue
    from pyxsd.dtd_declarations import DocumentDeclarations
    from pyxsd.extension_views import XmlView
    from pyxsd.operations import ExtensionInventory
    from pyxsd.schema import Schema
    from pyxsd.xdm.nodes import XdmDocument

logger = logging.getLogger(__name__)


def write_tree(root: Any, output: str | Path | os.PathLike[str] | IO[str]) -> None:
    """Sends a pythonic instance tree to the tree writer.

    - ``root``: the root instance of a tree. Must be
      formatted in the program's tree structure.

    - ``output``: the file object (or path) to write the tree to.
      Paths are opened and closed here; file objects passed by the
      caller are flushed but left open.
    """
    if isinstance(output, (str, os.PathLike)):
        with open(output, "w", encoding="utf-8") as outputFile:
            XmlTreeWriter(root, outputFile)
    else:
        XmlTreeWriter(root, output)
        output.flush()
    logger.debug("Data sent to the writer...")


class Document(_ValidationOwner):
    """A schema-bound instance document: the interaction hub.

    ``schema`` is ``None`` for a schemaless document. Schema-dependent
    operations such as :meth:`revalidate` reject that case explicitly;
    traversal, XPath, writing, and the native exports still operate on the
    document's root.
    """

    #: The schema the document was parsed against, or ``None`` when the
    #: document is schemaless.
    schema: Schema | None
    #: The bound root instance, or ``None`` when binding failed (for
    #: example an unknown document root element).
    root: Any
    #: The source the document was parsed from, as given to ``parse``.
    source: str | Path | os.PathLike[str] | IO[str] | ET.Element | None

    def __init__(
        self,
        schema: Schema | None,
        root: Any,
        source: str | Path | os.PathLike[str] | IO[str] | ET.Element | None,
        report: ValidationReport,
        *,
        provenance: ParseProvenance | None = None,
        declarations: DocumentDeclarations | None = None,
        xdm_capture: Any = None,
        _xml_extensions: Any = None,
    ) -> None:
        self.schema = schema
        self.root = root
        self.source = source
        self._report = report
        self._provenance = provenance
        self._declarations = declarations
        self._xdm_capture = xdm_capture
        self._xml_extensions = _xml_extensions
        if _xml_extensions is not None:
            _xml_extensions.validate_required(self)

    def locate(self, location: IssueLocation) -> NodeLookup:
        """Resolve a source occurrence in this parse, not by value or local name.

        Addresses are parse-revision-specific. Manually built/transformed
        Documents have no provenance until freshly parsed with revalidate().
        Attribute lookups return the original lexical attribute value.
        """
        if self._provenance is None:
            return NodeLookup(location, None, "missing")
        return self._provenance.locate(location)

    def view_at(self, address: str) -> XmlView:
        """Return a read-only view of one element in the current bound tree.

        Use an absolute path of expanded names, with one-based indices
        counted among siblings of the same name. If any index is supplied,
        omitted indices mean one. Otherwise the full path must match exactly
        one element. The view is available even without registered mixins.

        :raises KeyError: If no element matches.
        :raises ValueError: If the address is ambiguous, malformed or names an attribute.
        """
        from pyxsd.extension_views import _view_at

        return _view_at(self, address)

    def methods_at(self, address: str) -> ExtensionInventory:
        """Describe the winning registered members and operations at *address*.

        Direct and view members resolve independently and retain their
        receiver kind. Inspection does not read descriptors or invoke the
        members. Address rules and errors are the same as :meth:`view_at`.
        """
        from pyxsd.extension_views import _methods_at

        return _methods_at(self, address)

    @property
    def report(self) -> ValidationReport:
        """The merged report: schema-phase issues, then instance-phase."""
        return self._report

    def _extension_base_report(self) -> ValidationReport | None:
        return self.report if self.schema is not None else None

    def _location_token(self) -> object:
        if self._provenance is not None:
            return self._provenance._location_owner
        from pyxsd._lexical.tree import LexicalElement

        if isinstance(self.root, LexicalElement):
            source = self.root.source_location
            if source is not None and source._owner is not None:
                return source._owner
        return super()._location_token()

    def _extension_freshness(self) -> Callable[[], bool]:
        from pyxsd.xdm.document import _bound_snapshot, _InvalidBoundTree

        baseline, nodes = _bound_snapshot(self.root)

        def current() -> bool:
            try:
                signature, live_nodes = _bound_snapshot(self.root)
            except _InvalidBoundTree:
                return False
            return signature == baseline and all(
                original is live for original, live in zip(nodes, live_nodes, strict=True)
            )

        return current

    @property
    def is_valid(self) -> bool:
        """Whether the report holds no error-severity issues."""
        return not self.report.has_errors

    def require_valid(self) -> None:
        """Raises :class:`pyxsd.ValidationError` if the report has errors."""
        if self.report.has_errors:
            raise ValidationError(
                f"the document is not valid: {self.report.error_count} error(s); "
                "inspect ValidationError.report",
                self.report,
            )

    def write(self, dest: str | Path | os.PathLike[str] | IO[str]) -> None:
        """Writes the bound tree to *dest* (a path or a file object)."""
        if self.root is None:
            raise PyXSDError("the document has no root to write")
        write_tree(self.root, dest)

    def to_string(self) -> str:
        """Returns the bound tree serialized as XML text."""
        if self.root is None:
            raise PyXSDError("the document has no root to write")
        output = StringIO()
        write_tree(self.root, output)
        return output.getvalue()

    def to_xdm(self) -> XdmDocument:
        """Returns the coherent XDM view captured by this parse.

        Capture is opt-in: the document must have been parsed with
        ``Schema.parse(..., capture_xdm=True)``.  For a path or readable
        stream the returned tree is source-complete (comments, processing
        instructions, namespace declarations, and occurrence annotations
        survive) and immutable. XSD capture of a pre-parsed ``Element`` uses
        its ElementTree serialization. RELAX NG captures a pre-parsed
        ``Element`` structurally, without source bytes or spans. A text
        stream is normalized to UTF-8 with the declaration encoding
        rewritten to match the bytes.
        If the bound tree was edited, replaced, or built by the caller, this
        raises :class:`~pyxsd.xdm.errors.XdmInputError` instead of returning
        a view that disagrees with the document.
        """
        from pyxsd.xdm.errors import XdmInputError

        capture = self._xdm_capture
        if capture is None:
            raise XdmInputError(
                "this document was parsed without XDM capture; "
                "parse it with capture_xdm=True to obtain an XDM view"
            )
        if self.root is not capture.root:
            raise XdmInputError(
                "the bound tree changed since XDM capture; "
                "parse the document again with capture_xdm=True"
            )
        return capture.validated_xdm()

    def to_dict(self, *, typed: bool = True, always_list: bool = False) -> dict:
        """Returns the bound tree as a plain dict with raw Python scalars.

        The export convention (child element keys, ``@`` attributes, the
        ``$`` text key, repeated children as lists) is documented in
        ``docs/data-model.md``. For an element whose content admits
        character data (mixed content, ``xs:anyType``, wildcard
        pass-through), ``$`` holds all of its recorded character data in
        document order: the leading text followed by every child's
        ``_tail_``, concatenated. The dict shape cannot represent
        text/element interleaving; :meth:`to_string` and :meth:`xpath`
        are the faithful mixed-content views.

        This is the raw native interface: typed values remain the bound
        XSD scalar objects. :meth:`to_data` is its JSON-safe counterpart.
        """
        if self.root is None:
            raise PyXSDError("the document has no root to export")
        # Deferred for the same cold-import reason as ``transform``: the
        # export module pulls in the datatype stack.
        from pyxsd.dict_export import bound_to_dict

        return bound_to_dict(self.root, typed=typed, always_list=always_list)

    def to_data(
        self,
        *,
        format: FormatName = "pyxsd",
        fidelity: Fidelity = "best-effort",
        typed: bool = True,
        always_list: bool = False,
    ) -> JsonValue:
        """Returns the bound tree under an explicit JSON data contract.

        ``format="pyxsd"`` keeps the native :meth:`to_dict` structure and
        converts its scalars to JSON-safe values. ``format="pyxsd-json"``
        uses the compiled schema's layout and the root-preserving
        ``Q{uri}local`` profile. ``typed`` and ``always_list`` are
        native-only options; another format rejects a non-default value
        with ``ValueError``.
        """
        if self.root is None:
            raise PyXSDError("the document has no root to export")
        # Deferred for the same cold-import reason as ``to_dict``.
        from pyxsd.data_conversion.export import bound_to_data

        return bound_to_data(
            self.root,
            format=format,
            fidelity=fidelity,
            typed=typed,
            always_list=always_list,
        )

    def to_json(
        self,
        *,
        indent: int | None = None,
        format: FormatName = "pyxsd",
        fidelity: Fidelity = "best-effort",
        typed: bool = True,
        always_list: bool = False,
    ) -> str:
        """Returns :meth:`to_data` encoded as standards-compliant JSON text.

        No fallback serializer is used: every value is already JSON-safe
        and non-finite floats use their ``INF``/``-INF``/``NaN`` strings.
        """
        return json.dumps(
            self.to_data(
                format=format,
                fidelity=fidelity,
                typed=typed,
                always_list=always_list,
            ),
            indent=indent,
            allow_nan=False,
        )

    def transform(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Document | Any:
        """Applies *fn* to the document.


        A :class:`~pyxsd.document_transform.DocumentTransform` is
        dispatched first: ``fn.transform_document(self)`` runs the whole
        document through it and the returned document is passed through
        unchanged.  Document transforms carry their own configuration,
        so extra call arguments are rejected.

        Any other callable keeps the legacy root-callable behavior:

        - ``fn(root, *args, **kwargs)`` may return a new tree root, which
          becomes the root of a new document against the same schema —
          or anything else, including ``None``, which is returned
          unchanged. The schema-specific node check is the narrow
          ``_document_for_node_result`` hook: XSD wraps a bound
          ``SchemaBase`` root, while RELAX NG wraps its lexical
          ``RelaxNGElement`` tree. When a transform mutates the tree in
          place and returns ``None``, the original document remains
          available to the caller; no new document is created.

        A returned document shares this document's report, which
        reflects the tree as it was parsed, not the transformed shape;
        :meth:`revalidate` is the refresh path.
        """
        # Imported here (not at module level): dispatch must not drag a
        # transform engine into a cold import of this module.
        from pyxsd.document_transform import DocumentTransform

        if isinstance(fn, DocumentTransform):
            if args or kwargs:
                raise TypeError(
                    "a DocumentTransform receives the document alone; "
                    "configure it through its own constructor instead"
                )
            return fn.transform_document(self)
        result = fn(self.root, *args, **kwargs)
        return self._document_for_node_result(result)

    def _document_for_node_result(self, root: Any) -> Any:
        """Wrap a schema-specific tree result as a new document.

        This is the narrow schema-neutral seam for root-callable transform
        results. The XSD document accepts only a bound
        :class:`~pyxsd.schema_base.SchemaBase` root and returns anything
        else unchanged; schema subclasses override it for their own node
        types. The wrapping document deliberately keeps this document's
        report snapshot, so the result is stale until :meth:`revalidate`.
        """
        # Imported here (not at module level): a module-level import of
        # schema_base would drag the element_representatives stack in
        # behind this module, and that stack's internal import order is
        # load-bearing — entering it through schema_base from cold
        # breaks it. Deferred, the import stays cold-safe.
        from pyxsd.schema_base import SchemaBase

        if isinstance(root, SchemaBase):
            transformed = Document(
                schema=self.schema,
                root=root,
                source=self.source,
                report=self._report,
                declarations=self._declarations,
            )
            transformed._inherit_stale_validation(self)
            return transformed
        return root

    def revalidate(self) -> Document:
        """Re-parses the serialized tree, returning a fresh :class:`Document`.

        The bound tree is written out and parsed again against the same
        schema, so the returned document carries a fresh instance report
        for the tree's current shape (transforms may have changed it).
        The :attr:`source` is carried over, and so is the original
        parse's DTD declaration evidence: serialization drops the
        DOCTYPE, so rebinding with the recorded evidence keeps a declared
        ``ENTITY``/``ENTITIES`` value valid, while complete evidence
        still rejects an undeclared replacement value. A document with no
        evidence (a caller-built tree, a custom policy parse) stays
        lexical-only instead of inventing an empty declaration set.

        A plain ``Document(schema=None)`` raises
        :class:`~pyxsd.exceptions.PyXSDError` because there is no schema to
        bind against. Use ``SchemalessDocument.revalidate()`` to refresh a
        schemaless document from its current lexical tree.
        """
        if self.schema is None:
            raise PyXSDError("this document has no schema to revalidate against")
        again = self.schema._parse_instance(
            StringIO(self.to_string()), declarations=self._declarations
        )
        again.source = self.source
        return again

    def walk(self) -> Iterator[Any]:
        """Yields every node of the bound tree, pre-order."""
        return iter_tree(self.root)

    def xpath(self, expr: str, *, namespaces: dict[str, str] | None = None) -> Any:
        """Evaluates an XPath expression over the bound tree.

        Returns node results as the **original bound instances** and
        passes scalar results (numbers, strings, booleans) through. The
        expression is evaluated with the document's root element as the
        context item, so an absolute path starts ``/root``. *namespaces*
        maps query prefixes to namespace URIs.

        The query runs over a projection of the bound tree, so it sees
        exactly what the object model holds: descriptor write-through is
        reflected, ``text`` mirrors ``_value_`` and a child's ``tail``
        mirrors its recorded ``_tail_``, so mixed character data is
        queryable in document order. Parsing does not preserve comment
        nodes, and an element with ``_value_ is None`` projects
        ``text=None``. The projection is document-faithful, not
        source-XPath-exact: element-only content's recorded layout
        whitespace (the tails between block children) is part of the text
        a value query returns. See ``docs/data-model.md``.
        """
        if self.root is None:
            raise PyXSDError("the document has no root to query")
        # Deferred for the same cold-import reason as ``to_dict``.
        from pyxsd.xpath_api import project, select

        et_root, mapping = project(self.root)
        results = select(et_root, expr, namespaces=namespaces)
        if isinstance(results, list):
            return [mapping.get(result, result) for result in results]
        return results

    def find(self, path: str, *, namespaces: dict[str, str] | None = None) -> Any:
        """Finds the first node matching an ElementTree path.

        Unlike :meth:`xpath`, this accepts ElementTree's path subset
        (``{uri}name`` qualified names, ``*``, ``.``, ``..``, ``//``).
        Returns the original bound node, or ``None``. The projection
        contract documented on :meth:`xpath` applies here too.
        """
        if self.root is None:
            raise PyXSDError("the document has no root to query")
        from pyxsd.xpath_api import project

        et_root, mapping = project(self.root)
        found = et_root.find(path, namespaces)
        if found is None:
            return None
        return mapping.get(found, found)

    def findall(self, path: str, *, namespaces: dict[str, str] | None = None) -> list[Any]:
        """Finds every node matching an ElementTree path.

        Like :meth:`find`, but returns a list of the original bound
        nodes (possibly empty). See :meth:`xpath` for the projection
        contract.
        """
        if self.root is None:
            raise PyXSDError("the document has no root to query")
        from pyxsd.xpath_api import project

        et_root, mapping = project(self.root)
        return [mapping.get(element, element) for element in et_root.findall(path, namespaces)]

    def querySelector(
        self,
        selector: str,
        *,
        namespaces: Mapping[str | None, str] | None = None,
    ) -> Any | None:
        """Return the first element matching a CSS *selector*, or ``None``.

        Returns the original bound node (an XSD, RELAX NG, or schemaless XML
        element) so its methods, extensions, and identity are preserved.
        Matching runs in XML mode over a projection of the current bound
        tree, so committed mutations are visible; internal transform
        comment placeholders and unapplied schema defaults stay absent.
        A comma-separated selector
        list is one query; the document element itself is a candidate.

        *namespaces* maps selector prefixes to namespace URIs, with ``None``
        as the key for the default namespace; prefixes in the selector are
        independent of prefixes in the source XML. Unprefixed type selectors
        match any namespace unless ``None`` binds a default, while
        unprefixed attribute selectors match unqualified attributes.

        :raises ~pyxsd.PyXSDError: If the document has no root element.
        :raises pyxsd.css.SelectorError: If *selector* is invalid or uses an
            unsupported selector feature.
        """
        if self.root is None:
            raise PyXSDError("the document has no root to query")
        from pyxsd.css._selectors import iter_matches

        return next(iter_matches(self.root, selector, namespaces), None)

    def querySelectorAll(
        self,
        selector: str,
        *,
        namespaces: Mapping[str | None, str] | None = None,
    ) -> list[Any]:
        """Return a static list of elements matching a CSS *selector*.

        Like :meth:`querySelector`, but returns every matching bound node
        once in document order (possibly an empty list). The returned list
        is a snapshot of matches; the nodes themselves remain live, and a
        later query projects the tree again. See :meth:`querySelector` for
        namespace and error rules.
        """
        if self.root is None:
            raise PyXSDError("the document has no root to query")
        from pyxsd.css._selectors import iter_matches

        return list(iter_matches(self.root, selector, namespaces))
