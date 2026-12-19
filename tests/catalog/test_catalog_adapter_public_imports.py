"""Supported core import boundary for the official catalog adapters and runners."""

from __future__ import annotations

import ast
import importlib
import socket
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CATALOG_SRC = ROOT / "catalog" / "src"
PYXSD_CATALOG = CATALOG_SRC / "pyxsd_catalog"

#: Core modules an official catalog adapter or runner may import.  Everything
#: here is either a documented facade or a module listed in
#: ``docs/conf.py``'s ``PUBLIC_API_MODULES``.  Deep implementation modules
#: (for example ``pyxsd.xdm.nodes`` or ``pyxsd.xslt.serialization``) are not
#: part of this supported surface.
SUPPORTED_CORE_MODULES = frozenset(
    {
        "pyxsd",
        "pyxsd.catalog",
        "pyxsd.formats.xhtml",
        "pyxsd.locations",
        "pyxsd.pipeline.adapters",
        "pyxsd.pipeline.documents",
        "pyxsd.pipeline.errors",
        "pyxsd.pipeline.providers",
        "pyxsd.pipeline.resources",
        "pyxsd.pipeline.values",
        "pyxsd.providers",
        "pyxsd.providers.local",
        "pyxsd.relaxng",
        "pyxsd.resource_policy",
        "pyxsd.schemaless",
        "pyxsd.source_spans",
        "pyxsd.xdm",
        "pyxsd.xslt",
    }
)


@dataclass(frozen=True)
class _CoreImport:
    path: str
    line: int
    phase: str
    module: str
    names: tuple[str, ...]


def _is_pyxsd_module(name: str) -> bool:
    return name == "pyxsd" or name.startswith("pyxsd.")


class _CoreImportCollector(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.imports: list[_CoreImport] = []
        self._type_checking = 0

    def visit_If(self, node: ast.If) -> None:
        test = node.test
        guarded = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )
        if not guarded:
            self.generic_visit(node)
            return
        self._type_checking += 1
        for statement in node.body:
            self.visit(statement)
        self._type_checking -= 1
        for statement in node.orelse:
            self.visit(statement)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if _is_pyxsd_module(alias.name):
                self._record(node.lineno, alias.name, ())

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module is not None and _is_pyxsd_module(node.module):
            self._record(node.lineno, node.module, tuple(alias.name for alias in node.names))

    def _record(self, line: int, module: str, names: tuple[str, ...]) -> None:
        phase = "type-checking" if self._type_checking else "runtime"
        self.imports.append(_CoreImport(self.path, line, phase, module, names))


def _catalog_python_files() -> tuple[Path, ...]:
    files: list[Path] = []
    for directory in (PYXSD_CATALOG / "adapters", PYXSD_CATALOG / "runners"):
        files.extend(sorted(directory.rglob("*.py")))
    return tuple(files)


def _catalog_core_imports() -> tuple[_CoreImport, ...]:
    imports: list[_CoreImport] = []
    for path in _catalog_python_files():
        relative = path.relative_to(ROOT).as_posix()
        collector = _CoreImportCollector(relative)
        collector.visit(ast.parse(path.read_text(encoding="utf-8"), filename=relative))
        imports.extend(collector.imports)
    return tuple(imports)


def _public_api_modules() -> set[str]:
    module = ast.parse((ROOT / "docs" / "conf.py").read_text(encoding="utf-8"))
    (registered,) = (
        statement.value
        for statement in module.body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "PUBLIC_API_MODULES"
            for target in statement.targets
        )
    )
    return set(ast.literal_eval(registered.args[0]))


def test_import_boundary_enumerates_adapter_and_runner_files_and_phases():
    files = _catalog_python_files()
    relative_files = {path.relative_to(PYXSD_CATALOG).as_posix() for path in files}
    assert {
        "adapters/pandoc.py",
        "adapters/html5lib.py",
        "adapters/xrechnung_reportlab.py",
        "runners/weasyprint.py",
    } <= relative_files
    imports = _catalog_core_imports()
    assert imports
    assert {record.phase for record in imports} == {"runtime", "type-checking"}


def test_supported_core_import_modules_are_registered_public_api_modules():
    assert _public_api_modules() >= SUPPORTED_CORE_MODULES


def test_catalog_adapter_and_runner_imports_use_supported_core_modules():
    violations = []
    for record in _catalog_core_imports():
        if record.module not in SUPPORTED_CORE_MODULES:
            names = f": {', '.join(record.names)}" if record.names else ""
            violations.append(
                f"{record.path}:{record.line}: {record.phase} import of "
                f"{record.module}{names} is not a supported core import"
            )
    assert not violations, "Unsupported core imports in catalog adapters/runners:\n" + "\n".join(
        violations
    )


def test_catalog_adapter_and_runner_imported_symbols_are_public():
    violations = []
    for record in _catalog_core_imports():
        if not record.names:
            continue
        try:
            module = importlib.import_module(record.module)
        except Exception as error:
            violations.append(
                f"{record.path}:{record.line}: cannot import {record.module}: {error}"
            )
            continue
        exported = getattr(module, "__all__", None)
        if exported is None:
            violations.append(
                f"{record.path}:{record.line}: {record.module} has no supported __all__"
            )
            continue
        missing = sorted(set(record.names) - set(exported))
        if missing:
            violations.append(
                f"{record.path}:{record.line}: {record.module} does not export "
                + ", ".join(missing)
            )
    assert not violations, "Private or missing catalog adapter imports:\n" + "\n".join(violations)


def test_schemaless_json_projection_exports_round_trip_and_errors():
    from pyxsd.schemaless import JsonParseError, encode_json, from_json, xdm_to_native
    from pyxsd.xdm import XdmAtomic

    document = from_json('{"total": 10.5, "flags": [true, null], "name": "caf\\u00e9"}')
    native = xdm_to_native(document.to_xdm())
    assert native == {
        "total": Decimal("10.5"),
        "flags": [True, None],
        "name": "caf\u00e9",
    }
    assert encode_json(native) == ('{"total": 10.5, "flags": [true, null], "name": "caf\\u00e9"}')
    assert encode_json({"value": Decimal("1.50")}, indent=2) == '{\n  "value": 1.50\n}'
    with pytest.raises(JsonParseError, match="cyclic"):
        cyclic: list[object] = []
        cyclic.append(cyclic)
        encode_json(cyclic)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most one item"):
        xdm_to_native((XdmAtomic.integer(1), XdmAtomic.integer(2)))


def test_xdm_facade_preserves_node_identity_and_kind():
    from pyxsd.xdm import NodeKind, XdmDocument, XdmNode

    document = XdmDocument.parse(b'<root a="1"><child>text</child><!--note--></root>')
    assert isinstance(document, XdmDocument)
    assert isinstance(document, XdmNode)
    root = document.root_element
    assert root is document.root_element
    assert root.document is document
    assert root.kind is NodeKind.ELEMENT
    assert root.kind.value == "element"
    assert document.kind is NodeKind.DOCUMENT
    attribute = root.attribute("a")
    assert attribute is root.attribute("a")
    assert attribute is not None
    assert attribute.kind is NodeKind.ATTRIBUTE
    child = root.children[0]
    assert child is root.children[0]
    assert child.kind is NodeKind.ELEMENT
    text = child.children[0]
    assert text is child.children[0]
    assert text.kind is NodeKind.TEXT


def test_xdm_element_conversion_is_supported_through_the_documented_facade():
    public_modules = _public_api_modules()
    assert "pyxsd.xdm" in public_modules
    assert "pyxsd.xdm.document" not in public_modules
    guide = (ROOT / "docs" / "data-model.md").read_text(encoding="utf-8")
    assert "from pyxsd.xdm import element_from_xdm" in guide

    from pyxsd.xdm import XdmDocument, element_from_xdm

    root = XdmDocument.parse(b'<root a="1">before<item/>after</root>').root_element
    element = element_from_xdm(root)
    assert (element.tag, element.attrib, element.text) == ("root", {"a": "1"}, "before")
    (child,) = element
    assert (child.tag, child.tail) == ("item", "after")


def test_ordinary_xsd_parse_does_not_load_xdm_capture():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """\
import sys
from io import StringIO
from pyxsd import compile

schema = compile(StringIO(
    '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
))
schema.parse(StringIO("<root>value</root>"))
assert "pyxsd.xdm.document" not in sys.modules
""",
        ],
        check=True,
        timeout=30,
    )


def test_root_base64_binary_export_round_trips_bytes():
    from pyxsd import Base64Binary

    value = Base64Binary("SGVsbG8=")
    assert isinstance(value, str)
    assert value.to_bytes() == b"Hello"
    with pytest.raises(TypeError):
        Base64Binary("not base64!")


def test_root_xsd_namespace_export_is_exact():
    import pyxsd
    from pyxsd import XSD_NS

    assert XSD_NS == "http://www.w3.org/2001/XMLSchema"
    assert pyxsd.XSD_NS is XSD_NS
    assert isinstance(XSD_NS, str)


def test_resource_policy_classification_performs_no_retrieval(monkeypatch, tmp_path):
    from pyxsd.resource_policy import MEMORY_SOURCE, ResourceRef, classify_resource

    def deny(*args, **kwargs):
        raise AssertionError("resource classification must not open or connect")

    monkeypatch.setattr("builtins.open", deny)
    monkeypatch.setattr(socket, "socket", deny)
    path = tmp_path / "schema.xsd"
    cases = [
        ("/workspace/main.xsd", ResourceRef("local", "/workspace/main.xsd")),
        ("relative/main.xsd", ResourceRef("local", "relative/main.xsd")),
        (path, ResourceRef("local", str(path))),
        (MEMORY_SOURCE, ResourceRef("memory", "<memory>")),
        (
            "https://schemas.example/main.xsd",
            ResourceRef("remote", "https://schemas.example/main.xsd"),
        ),
        (
            "http://schemas.example/main.xsd",
            ResourceRef("remote", "http://schemas.example/main.xsd"),
        ),
        ("file:///etc/passwd", ResourceRef("remote", "file:///etc/passwd")),
        (r"C:\schemas\main.xsd", ResourceRef("local", r"C:\schemas\main.xsd")),
        ("C:/schemas/main.xsd", ResourceRef("local", "C:/schemas/main.xsd")),
    ]
    for source, expected in cases:
        assert classify_resource(source) == expected
    assert MEMORY_SOURCE == "<memory>"


def test_policy_compilation_enters_only_the_capability_marker_without_reading():
    from pyxsd.resource_policy import policy_compilation

    events: list[tuple[str, bool]] = []

    class ScopedPolicy:
        def read(self, *args, **kwargs):
            raise AssertionError("policy_compilation must not read resources")

        def parse(self, *args, **kwargs):
            raise AssertionError("policy_compilation must not parse resources")

        @contextmanager
        def _pyxsd_compilation_scope(self, *, root_read: bool):
            events.append(("enter", root_read))
            try:
                yield
            finally:
                events.append(("exit", root_read))

    with policy_compilation(ScopedPolicy(), root_read=True):
        assert events == [("enter", True)]
    assert events == [("enter", True), ("exit", True)]

    class UnmarkedPolicy:
        def compilation(self, *, root_read: bool = True):
            raise AssertionError("an unrelated compilation method must not be called")

        def read(self, *args, **kwargs):
            raise AssertionError("policy_compilation must not read resources")

        def parse(self, *args, **kwargs):
            raise AssertionError("policy_compilation must not parse resources")

    with policy_compilation(UnmarkedPolicy(), root_read=False):
        pass
    with policy_compilation(None, root_read=False):
        pass


def test_source_spans_is_intentionally_registered_and_documented():
    import pyxsd.source_spans as source_spans

    assert "pyxsd.source_spans" in _public_api_modules()
    assert source_spans.__doc__ and source_spans.__doc__.strip()
    assert set(source_spans.__all__) == {"SourceIndex", "SourceSpan"}
    api = (ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    assert "pyxsd.source_spans.SourceIndex" in api
    assert "pyxsd.source_spans.SourceSpan" in api
