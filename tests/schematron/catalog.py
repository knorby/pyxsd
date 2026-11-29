"""Safe readers and materializers for the pinned SchXslt suite.

The upstream suite is a manifest of testcase documents.  Each testcase embeds
its instance documents and one or more Schematron schemas as XML children.
The loader resolves every path component, reads only bounded local files,
selects the schema for the harness binding, and materializes one derived case
directory beneath ``<root>/.cases/<case-id>/``.  Canonical upstream files are
never rewritten.

The loader distinguishes a missing corpus (no manifest) from a malformed one.
A missing corpus can skip full execution; a present manifest with any invalid
case is a catalog failure.
"""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import cast
from xml.dom import Node, minidom
from xml.dom.minidom import Attr
from xml.dom.minidom import Element as DomElement
from xml.parsers.expat import ExpatError

from pyxsd.namespaces import XML_NS
from pyxsd.xpath.engine import XPathEngine
from pyxsd.xpath.environment import XPathStaticContext

from .model import CorpusCase, validate_case_id

__all__ = [
    "CASE_DIRECTORY",
    "CASE_NAMESPACE",
    "DEFAULT_BINDING",
    "MANIFEST_FILE",
    "MAX_CATALOG_BYTES",
    "SCHEMATRON_NS",
    "SCHEMA_FILE",
    "SVRL_NS",
    "CatalogError",
    "CorpusUnavailable",
    "load_cases",
    "require_beneath",
    "schema_check_kinds",
    "validate_expectation",
    "validate_path_component",
    "validate_relative_path",
]

MANIFEST_FILE = "testsuite.xml"
CASE_DIRECTORY = ".cases"
SCHEMA_FILE = "schema.sch"

CASE_NAMESPACE = "tag:dmaus@dmaus.name,2019:Schematron:Testsuite"
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"
SVRL_NS = "http://purl.oclc.org/dsdl/svrl"

#: The binding the harness uses when a case offers a matching or default schema.
DEFAULT_BINDING = "xslt"

#: A case or manifest larger than this is not a plausible pinned test input.
MAX_CATALOG_BYTES = 2 * 1024 * 1024

_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_FEATURE = re.compile(r"[A-Za-z0-9_.:-]+\Z")

#: Prefix bindings available to every authored SVRL expectation.
EXPECTATION_NAMESPACES = {"svrl": SVRL_NS, "xml": XML_NS}

_XMLNS = "http://www.w3.org/2000/xmlns/"


class CatalogError(Exception):
    """Raised when a present suite cannot be interpreted safely."""


class CorpusUnavailable(CatalogError):
    """Raised when the pinned suite is not checked out at all."""


def load_cases(root: Path, *, binding: str = DEFAULT_BINDING) -> tuple[CorpusCase, ...]:
    """Read and materialize the pinned suite beneath *root*.

    ``root`` owns ``testsuite.xml`` and the case files.  Derived files are
    written only beneath ``root/.cases/<case-id>/``.  A missing manifest
    raises :class:`CorpusUnavailable`; every malformed manifest or case raises
    :class:`CatalogError`.  Cases are returned in manifest order.
    """
    root = Path(root)
    manifest = root / MANIFEST_FILE
    try:
        metadata = manifest.lstat()
    except FileNotFoundError as exc:
        raise CorpusUnavailable(f"{manifest}: pinned corpus manifest is missing") from exc
    except NotADirectoryError as exc:
        raise CatalogError(f"{manifest}: corpus root is not a directory: {exc}") from exc
    except OSError as exc:
        raise CatalogError(f"{manifest}: cannot inspect manifest: {exc}") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise CatalogError(f"{manifest}: pinned corpus manifest is not a regular file")

    hrefs = _manifest_entries(manifest)
    cases: list[CorpusCase] = []
    seen: set[str] = set()
    for href in hrefs:
        relative = validate_relative_path(href, "testcase href path")
        case_path = require_beneath(root, root / relative, "testcase href")
        case = _load_case(case_path, root=root, source=href, binding=binding)
        if case.id in seen:
            raise CatalogError(f"{manifest}: duplicate case id {case.id!r}")
        seen.add(case.id)
        cases.append(case)
    return tuple(cases)


# ---------------------------------------------------------------------------
# Path admission
# ---------------------------------------------------------------------------


def validate_path_component(value: str, what: str = "path component") -> str:
    """Return *value* when it is one safe ASCII path component."""
    if not isinstance(value, str) or not value:
        raise CatalogError(f"{what} must be a non-empty string")
    if not value.isascii():
        raise CatalogError(f"{what} must be ASCII: {value!r}")
    if value in {".", ".."} or "/" in value or "\\" in value:
        raise CatalogError(f"{what} must be one relative path component: {value!r}")
    if not _COMPONENT.fullmatch(value):
        raise CatalogError(f"{what} contains unsupported characters: {value!r}")
    return value


def validate_relative_path(value: str, what: str = "path") -> PurePosixPath:
    """Return *value* as a canonical relative path of safe ASCII components."""
    if not isinstance(value, str) or not value:
        raise CatalogError(f"{what} must be a non-empty string")
    if not value.isascii():
        raise CatalogError(f"{what} must be ASCII: {value!r}")
    if "\\" in value:
        raise CatalogError(f"{what} must use '/' separators: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute():
        raise CatalogError(f"{what} must be relative: {value!r}")
    if str(path) != value:
        raise CatalogError(f"{what} is not canonical: {value!r}")
    for part in path.parts:
        validate_path_component(part, what)
    return path


def require_beneath(directory: Path, target: Path, what: str = "path") -> Path:
    """Return resolved *target* when it is strictly inside *directory*.

    Every path that names a file or case directory must pass this check, so a
    symlink or an unanticipated component cannot redirect a write or read
    outside the derived case tree.
    """
    base = directory.resolve()
    resolved = target.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise CatalogError(f"{what} escapes {directory}: {target}")
    return resolved


# ---------------------------------------------------------------------------
# XML reading
# ---------------------------------------------------------------------------


def _read_bytes(path: Path, what: str) -> bytes:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise CatalogError(f"{what}: cannot read {path}: {exc}") from exc
    if len(data) > MAX_CATALOG_BYTES:
        raise CatalogError(f"{what}: file is too large: {path}")
    if b"<!DOCTYPE" in data.upper():
        raise CatalogError(f"{what}: DOCTYPE declarations are not admitted: {path}")
    return data


def _parse_xml(path: Path, what: str) -> minidom.Document:
    data = _read_bytes(path, what)
    try:
        return minidom.parseString(data)
    except ExpatError as exc:
        raise CatalogError(f"{what}: cannot parse {path}: {exc}") from exc


def _elements(node: DomElement) -> list[DomElement]:
    return [child for child in node.childNodes if child.nodeType == Node.ELEMENT_NODE]


def _text(element: DomElement) -> str:
    return "".join(child.data for child in element.childNodes if child.nodeType == Node.TEXT_NODE)


def _attribute_names(element: DomElement) -> set[str]:
    names: set[str] = set()
    attributes = element.attributes
    for index in range(attributes.length):
        attribute = cast(Attr, attributes.item(index))
        if attribute.namespaceURI != _XMLNS:
            names.add(attribute.name)
    return names


def _check_attributes(element: DomElement, allowed: set[str], what: str) -> None:
    unknown = _attribute_names(element) - allowed
    if unknown:
        raise CatalogError(f"{what}: unknown attribute {sorted(unknown)[0]!r}")


def _required_attr(element: DomElement, name: str, what: str) -> str:
    value = element.getAttribute(name)
    if not element.hasAttribute(name) or not value.strip():
        raise CatalogError(f"{what}: missing required {name} attribute")
    return value


def _optional_attr(element: DomElement, name: str) -> str | None:
    if not element.hasAttribute(name):
        return None
    value = element.getAttribute(name)
    return value if value.strip() else None


def _require_namespace(element: DomElement, namespace: str, local: str, what: str) -> None:
    if element.namespaceURI != namespace or element.localName != local:
        raise CatalogError(
            f"{what}: expected <{local}> in {namespace!r}, found <{element.tagName}>"
        )


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def _manifest_entries(manifest: Path) -> tuple[str, ...]:
    document = _parse_xml(manifest, "testcase manifest")
    root = document.documentElement
    assert root is not None
    _require_namespace(root, CASE_NAMESPACE, "testsuite", str(manifest))
    _check_attributes(root, set(), str(manifest))

    labels = 0
    hrefs: list[str] = []
    seen: set[str] = set()
    for child in _elements(root):
        if child.namespaceURI != CASE_NAMESPACE:
            raise CatalogError(f"{manifest}: unknown element <{child.tagName}>")
        if child.localName == "label":
            _check_attributes(child, set(), f"{manifest}: label")
            if not _text(child).strip():
                raise CatalogError(f"{manifest}: label must be non-empty")
            labels += 1
        elif child.localName == "testcase":
            _check_attributes(child, {"href"}, f"{manifest}: testcase")
            href = _required_attr(child, "href", f"{manifest}: testcase")
            relative = validate_relative_path(href, "testcase href path")
            normalized = str(relative)
            if normalized in seen:
                raise CatalogError(f"{manifest}: duplicate testcase href {href!r}")
            seen.add(normalized)
            hrefs.append(href)
        else:
            raise CatalogError(f"{manifest}: unknown element <{child.localName}>")
    if not labels:
        raise CatalogError(f"{manifest}: a testsuite requires at least one label")
    if not hrefs:
        raise CatalogError(f"{manifest}: a testsuite requires at least one testcase")
    return tuple(hrefs)


# ---------------------------------------------------------------------------
# Case
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _DocumentSpec:
    id: str | None
    filename: PurePosixPath
    payload: DomElement


@dataclass(frozen=True)
class _CaseSpec:
    case_id: str
    expect_valid: bool
    features: tuple[str, ...]
    phase: str | None
    primary_id: str
    documents: tuple[_DocumentSpec, ...]
    schema: DomElement
    binding: str
    expectations: tuple[str, ...]


def _load_case(case_path: Path, *, root: Path, source: str, binding: str) -> CorpusCase:
    document = _parse_xml(case_path, "testcase")
    element = document.documentElement
    assert element is not None
    _require_namespace(element, CASE_NAMESPACE, "testcase", source)
    _check_attributes(
        element,
        {"id", "expectValid", "features"},
        f"{source}: testcase",
    )

    raw_id = _required_attr(element, "id", f"{source}: testcase")
    try:
        case_id = validate_case_id(raw_id)
    except ValueError as exc:
        raise CatalogError(f"{source}: {exc}") from exc
    raw_expect = _required_attr(element, "expectValid", f"{source}: {case_id}")
    if raw_expect not in {"true", "false"}:
        raise CatalogError(
            f"{source}: {case_id}: expectValid must be 'true' or 'false', not {raw_expect!r}"
        )
    features = _features(element, source, case_id)

    children: dict[str, list[DomElement]] = {}
    for child in _elements(element):
        if child.namespaceURI != CASE_NAMESPACE:
            raise CatalogError(f"{source}: {case_id}: unknown element <{child.tagName}>")
        if child.localName not in {
            "label",
            "reference",
            "documents",
            "schemas",
            "expectations",
        }:
            raise CatalogError(f"{source}: {case_id}: unknown element <{child.localName}>")
        children.setdefault(child.localName, []).append(child)

    if len(children.get("label", ())) != 1:
        raise CatalogError(f"{source}: {case_id}: requires exactly one <label>")
    label = children["label"][0]
    _check_attributes(label, set(), f"{source}: {case_id}: label")
    if not _text(label).strip():
        raise CatalogError(f"{source}: {case_id}: label must be non-empty")
    if len(children.get("reference", ())) > 1:
        raise CatalogError(f"{source}: {case_id}: accepts at most one <reference>")
    for reference in children.get("reference", ()):
        _check_attributes(reference, set(), f"{source}: {case_id}: reference")
        if not _text(reference).strip():
            raise CatalogError(f"{source}: {case_id}: reference must be non-empty")

    if len(children.get("documents", ())) != 1:
        raise CatalogError(f"{source}: {case_id}: requires exactly one <documents>")
    if len(children.get("schemas", ())) != 1:
        raise CatalogError(f"{source}: {case_id}: requires exactly one <schemas>")

    documents = _documents(children["documents"][0], source, case_id)
    primary_id, schema, selected_binding, phase = _schema(
        children["schemas"][0],
        source,
        case_id,
        binding,
    )
    if primary_id not in {spec.id for spec in documents}:
        raise CatalogError(
            f"{source}: {case_id}: schemas/@document {primary_id!r} does not name a documents entry"
        )

    expectations: list[str] = []
    seen_expectations: set[str] = set()
    for wrapper in children.get("expectations", ()):
        _check_attributes(wrapper, set(), f"{source}: {case_id}: expectations")
        entries = _elements(wrapper)
        if not entries:
            raise CatalogError(
                f"{source}: {case_id}: expectations requires at least one expectation"
            )
        for entry in entries:
            if entry.namespaceURI != CASE_NAMESPACE or entry.localName != "expectation":
                raise CatalogError(f"{source}: {case_id}: unknown element <{entry.tagName}>")
            _check_attributes(entry, {"test"}, f"{source}: {case_id}: expectation")
            expression = _required_attr(
                entry,
                "test",
                f"{source}: {case_id}: expectation",
            )
            validate_expectation(expression)
            if expression in seen_expectations:
                raise CatalogError(f"{source}: {case_id}: duplicate expectation {expression!r}")
            seen_expectations.add(expression)
            expectations.append(expression)

    spec = _CaseSpec(
        case_id=case_id,
        expect_valid=raw_expect == "true",
        features=features,
        phase=phase,
        primary_id=primary_id,
        documents=documents,
        schema=schema,
        binding=selected_binding,
        expectations=tuple(expectations),
    )
    return _materialize(spec, root=root, source=source)


def _features(element: DomElement, source: str, case_id: str) -> tuple[str, ...]:
    raw = _optional_attr(element, "features")
    if raw is None:
        return ()
    features = raw.split()
    seen: set[str] = set()
    for feature in features:
        if not _FEATURE.fullmatch(feature):
            raise CatalogError(f"{source}: {case_id}: feature is not an ASCII token: {feature!r}")
        if feature in seen:
            raise CatalogError(f"{source}: {case_id}: duplicate feature {feature!r}")
        seen.add(feature)
    return tuple(features)


def _documents(
    wrapper: DomElement,
    source: str,
    case_id: str,
) -> tuple[_DocumentSpec, ...]:
    _require_namespace(wrapper, CASE_NAMESPACE, "documents", f"{source}: {case_id}")
    _check_attributes(wrapper, set(), f"{source}: {case_id}: documents")
    entries = _elements(wrapper)
    if not entries:
        raise CatalogError(f"{source}: {case_id}: documents must not be empty")

    documents: list[_DocumentSpec] = []
    seen_filenames: set[str] = set()
    seen_ids: set[str] = set()
    for entry in entries:
        if entry.namespaceURI != CASE_NAMESPACE or entry.localName != "document":
            raise CatalogError(
                f"{source}: {case_id}: unknown element <{entry.tagName}> in documents"
            )
        _check_attributes(entry, {"id", "filename"}, f"{source}: {case_id}: document")
        filename = validate_relative_path(
            _required_attr(entry, "filename", f"{source}: {case_id}: document"),
            f"{source}: {case_id}: document filename path",
        )
        if str(filename) == SCHEMA_FILE:
            raise CatalogError(f"{source}: {case_id}: document filename {filename} is reserved")
        if str(filename) in seen_filenames:
            raise CatalogError(f"{source}: {case_id}: duplicate document filename {filename}")
        seen_filenames.add(str(filename))
        document_id = _optional_attr(entry, "id")
        if document_id is not None:
            document_id = validate_path_component(
                document_id,
                f"{source}: {case_id}: document id",
            )
            if document_id in seen_ids:
                raise CatalogError(f"{source}: {case_id}: duplicate document id {document_id!r}")
            seen_ids.add(document_id)
        payload = _elements(entry)
        if len(payload) != 1:
            raise CatalogError(
                f"{source}: {case_id}: a document entry requires one payload element"
            )
        documents.append(_DocumentSpec(document_id, filename, payload[0]))
    return tuple(documents)


def _schema(
    wrapper: DomElement,
    source: str,
    case_id: str,
    binding: str,
) -> tuple[str, DomElement, str, str | None]:
    _require_namespace(wrapper, CASE_NAMESPACE, "schemas", f"{source}: {case_id}")
    _check_attributes(wrapper, {"document", "phase"}, f"{source}: {case_id}: schemas")
    primary_id = _required_attr(
        wrapper,
        "document",
        f"{source}: {case_id}: schemas",
    )
    validate_path_component(primary_id, f"{source}: {case_id}: schemas/@document")
    phase = _optional_attr(wrapper, "phase")
    if phase is not None and not phase.isascii():
        raise CatalogError(f"{source}: {case_id}: phase must be ASCII")

    entries = _elements(wrapper)
    if not entries:
        raise CatalogError(f"{source}: {case_id}: schemas requires at least one schema")
    declared: list[tuple[DomElement, str | None]] = []
    for entry in entries:
        if entry.namespaceURI != SCHEMATRON_NS or entry.localName != "schema":
            raise CatalogError(
                f"{source}: {case_id}: expected a Schematron schema, found <{entry.tagName}>"
            )
        declared.append((entry, _binding_of(entry, source, case_id)))

    chosen, effective = _select_schema(declared, binding, source, case_id)
    return primary_id, chosen, effective, phase


def _binding_of(element: DomElement, source: str, case_id: str) -> str | None:
    raw = _optional_attr(element, "queryBinding")
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if not _FEATURE.fullmatch(normalized):
        raise CatalogError(
            f"{source}: {case_id}: queryBinding is not an ASCII feature token: {raw!r}"
        )
    return normalized


def _select_schema(
    declared: list[tuple[DomElement, str | None]],
    binding: str,
    source: str,
    case_id: str,
) -> tuple[DomElement, str]:
    for element, declared_binding in declared:
        if declared_binding == binding:
            return element, binding
    for element, declared_binding in declared:
        if declared_binding is None:
            return element, binding
    declared_bindings = sorted(
        {declared_binding for _, declared_binding in declared if declared_binding is not None}
    )
    if len(declared_bindings) == 1:
        return declared[0][0], declared_bindings[0]
    raise CatalogError(
        f"{source}: {case_id}: ambiguous schema bindings {declared_bindings}; "
        f"no {binding!r} or default schema"
    )


# ---------------------------------------------------------------------------
# Materialization
# ---------------------------------------------------------------------------


def _materialize(
    spec: _CaseSpec,
    *,
    root: Path,
    source: str,
) -> CorpusCase:
    case_root = require_beneath(root, root / CASE_DIRECTORY, "case directory")
    case_dir = require_beneath(case_root, case_root / spec.case_id, "case directory")
    try:
        case_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CatalogError(f"{source}: cannot create case directory {case_dir}: {exc}") from exc

    schema_path = _write(
        case_dir,
        PurePosixPath(SCHEMA_FILE),
        _serialize(spec.schema),
        "schema",
    )
    document_paths: list[Path] = []
    primary: Path | None = None
    for document in spec.documents:
        target = _write(
            case_dir,
            document.filename,
            _serialize(document.payload),
            "document",
        )
        document_paths.append(target)
        if document.id == spec.primary_id:
            primary = target
    assert primary is not None

    return CorpusCase(
        id=spec.case_id,
        schema=schema_path,
        document=primary,
        documents=tuple(document_paths),
        phase=spec.phase,
        expect_valid=spec.expect_valid,
        query_binding=spec.binding,
        features=spec.features,
        expectations=spec.expectations,
        source=source,
    )


def _serialize(element: DomElement) -> bytes:
    return element.toxml(encoding="utf-8")


def _write(
    case_dir: Path,
    relative: PurePosixPath,
    data: bytes,
    what: str,
) -> Path:
    target = require_beneath(case_dir, case_dir / relative, f"materialized {what}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CatalogError(f"cannot create directory for {target}: {exc}") from exc
    try:
        if target.is_file() and target.read_bytes() == data:
            return target
        target.write_bytes(data)
    except OSError as exc:
        raise CatalogError(f"cannot write {what} {target}: {exc}") from exc
    return target


# ---------------------------------------------------------------------------
# Schema closure inspection
# ---------------------------------------------------------------------------


def schema_check_kinds(schema: Path, *, root: Path) -> set[str]:
    """Return the ``assert``/``report`` local names in one schema closure.

    Local ``sch:include`` and ``sch:extends`` references are followed relative
    to the containing file, fragments are ignored, cycles terminate, and no
    reference may escape *root*.  This is the structural evidence used when a
    validity disposition claims that a schema has no assertion that could
    fail.
    """
    found: set[str] = set()
    visited: set[Path] = set()

    def visit(path: Path) -> None:
        resolved = require_beneath(root, path, "schema resource")
        if resolved in visited:
            return
        visited.add(resolved)
        document = _parse_xml(resolved, "schema resource")
        for element in document.getElementsByTagName("*"):
            if element.namespaceURI != SCHEMATRON_NS:
                continue
            if element.localName in {"assert", "report"}:
                found.add(element.localName)
            if element.localName not in {"include", "extends"}:
                continue
            href = element.getAttribute("href")
            if not href:
                continue
            reference = href.partition("#")[0]
            if not reference:
                continue
            relative = validate_relative_path(reference, "schema resource path")
            visit(resolved.parent / relative)

    visit(schema)
    return found


def validate_expectation(expression: str) -> None:
    """Reject an SVRL expectation the harness cannot compile.

    Every authored expectation is compiled at catalog load with the standard
    ``svrl`` and ``xml`` prefixes.  A malformed expectation is a malformed
    case manifest, never a case that silently executes with fewer checks.
    """
    static = XPathStaticContext(namespaces=EXPECTATION_NAMESPACES)
    try:
        XPathEngine("3.1").compile(f"boolean({expression})", static)
    except Exception as exc:
        raise CatalogError(
            f"expectation is not a supported XPath expression: {expression!r}: {exc}"
        ) from exc
