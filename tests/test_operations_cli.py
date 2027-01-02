"""Exercise the catalog-backed CLI, including the installed trust boundary."""

from __future__ import annotations

import importlib.metadata
import json
import sys
import tomllib
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from tests.catalog.test_extension_inventory import collection_entry, envelope_toml

from pyxsd import Extensions, operation, validation_rule
from pyxsd.__main__ import main
from pyxsd.validation import IssueSeverity, ValidationIssue

XML = "catalog:demo/schema/shapes@1"
JSON = "catalog:demo/format/data@1"
OP = "demo:shapes@1#operation:direct:scaled"
CSS_OP = "demo:shapes@1#operation:view:count_rectangles"
NATIVE_OP = "demo:data@1#operation:view:label"
RNG = "catalog:demo/schema/rng@1"
NATIVE_SCHEMA = "catalog:demo/schema/data@1"
LEXICAL = "catalog:demo/format/lexical@1"
LEXICAL_OP = "demo:lexical@1#operation:direct:scaled"
LEXICAL_VIEW = "demo:lexical@1#operation:view:count_rectangles"
PACKAGE = "t16_extension_fixture"
XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:complexType name="Rectangle">
    <xs:attribute name="width" type="xs:integer" use="required"/>
  </xs:complexType>
  <xs:element name="drawing">
    <xs:complexType><xs:sequence>
      <xs:element name="rect" type="Rectangle" maxOccurs="unbounded"/>
    </xs:sequence><xs:attribute name="many" type="xs:boolean"/></xs:complexType>
  </xs:element>
</xs:schema>"""
RNG_BYTES = b"""<element name="drawing" xmlns="http://relaxng.org/ns/structure/1.0">
  <zeroOrMore><element name="rect"><attribute name="width"><data type="integer" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/></attribute></element></zeroOrMore>
</element>"""
JSON_SCHEMA = b"""{"type": "object", "required": ["items"],
  "properties": {"items": {"type": "array"}}}"""
FORMAT_SCHEMA = b"""{"type": "object", "properties": {
  "d": {"type": "string", "format": "date-time"}}}"""


class Rectangle:
    @operation
    def scaled(self, factor: Decimal) -> Decimal:
        """Scale the rectangle width.

        :example: scaled(factor="2.00")
        """
        return Decimal(self.width) * factor

    @operation
    def approximate(self, scale: float = 2.0) -> float:
        """Return a float scale."""
        return scale * self.width

    @operation
    def fails(self) -> int:
        """Raise a receiver failure."""
        raise ValueError("failed inside the receiver")

    @operation
    def nothing(self, nothing: None = None) -> int:
        """Accept only a null argument."""
        return 2

    @operation
    def plain(self) -> int:
        return 1


class Label:
    __slots__ = ()

    @operation
    def label(self, text: str) -> str:
        """Return the requested label."""
        return text

    @operation
    def items(self, values: list[str]) -> list[str]:
        """Return the JSON list unchanged."""
        return values


class DrawingView:
    __slots__ = ()

    @operation
    def count_rectangles(self) -> int:
        return len(self.document.querySelectorAll("drawing > rect[width]"))


def shapes():
    extensions = Extensions(collection="demo:shapes", revision="1")
    extensions.for_type("Rectangle", mixin=Rectangle)
    extensions.for_occurrence("/drawing", mixin=DrawingView)

    @validation_rule("too-wide", requires="lexical")
    def check_width(document):
        return [ValidationIssue(IssueSeverity.ERROR, "too-wide", "The drawing is too wide.")]

    @validation_rule("many-findings", requires="lexical")
    def many_findings(document):
        return [
            ValidationIssue(IssueSeverity.ERROR, f"too-wide-{index}", f"Repeated {index}.")
            for index in range(70)
        ]

    extensions.for_document(check_width)
    extensions.for_document(many_findings)
    return extensions


class LexicalRectangle:
    @operation
    def scaled(self, factor: Decimal) -> Decimal:
        return Decimal(self.attribute_lexical("width")) * factor


def lexical():
    extensions = Extensions(collection="demo:lexical", revision="1")
    extensions.for_element("rect", mixin=LexicalRectangle)
    extensions.for_occurrence("/drawing", mixin=DrawingView)

    @validation_rule("too-wide", requires="lexical")
    def check_lexical_width(document):
        return [ValidationIssue(IssueSeverity.ERROR, "too-wide", "The drawing is too wide.")]

    extensions.for_document(check_lexical_width)
    return extensions


def data():
    extensions = Extensions(collection="demo:data", revision="1")
    for pointer in ("/items/0", "/items/1"):
        extensions.for_pointer(pointer, mixin=Label)

    @validation_rule("needs-typed", requires="typed")
    def needs_typed(document):
        return ()

    extensions.for_document(needs_typed)
    return extensions


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    package = tmp_path / PACKAGE
    package.mkdir()
    (package / "__init__.py").touch()
    marker = package / "imported"
    (package / "bindings.py").write_text(
        "from pathlib import Path\n"
        f"from {__name__} import data, lexical, shapes\n"
        "Path(__file__).with_name('imported').touch()\n",
        encoding="ascii",
    )
    entries = [
        collection_entry(
            name=name,
            revision="1",
            target=target,
            binding=binding,
            supplier="t16-extension-fixture",
            entry_point=name,
            inventory=tomllib.loads(factory().describe().to_manifest()),
        )
        for name, target, binding, factory in [
            ("shapes", XML, "xsd", shapes),
            ("data", JSON, "json", data),
            ("lexical", LEXICAL, "xml", lexical),
        ]
    ]
    manifest = (
        envelope_toml(
            payload={
                "collections": entries,
                "defaults": [
                    {"target": XML, "keys": ["demo:shapes@1"]},
                    {"target": JSON, "keys": ["demo:data@1"]},
                    {"target": LEXICAL, "keys": ["demo:lexical@1"]},
                ],
            }
        )
        + f"""
[resources.shapes]
revision = "1"
path = "shapes.xsd"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[resources.rng]
revision = "1"
path = "shapes.rng"
sha256 = "{sha256(RNG_BYTES).hexdigest()}"
media_type = "application/xml"

[resources.json-schema]
revision = "1"
path = "data.schema.json"
sha256 = "{sha256(JSON_SCHEMA).hexdigest()}"
media_type = "application/schema+json"

[resources.format-schema]
revision = "1"
path = "format.schema.json"
sha256 = "{sha256(FORMAT_SCHEMA).hexdigest()}"
media_type = "application/schema+json"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"

[schemas.rng]
revision = "1"
language = "rng"
resource = "resource/rng@1"

[schemas.data]
revision = "1"
language = "json-schema"
resource = "resource/json-schema@1"

[schemas.data-format]
revision = "1"
language = "json-schema"
resource = "resource/format-schema@1"
engine_settings = {{ format_assertion = true }}

[schemas.bad-settings]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
engine_settings = {{ nope = true }}

[schemas.bad-type-settings]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
engine_settings = {{ xsd_version = 1 }}

[schemas.shapes-v10]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
engine_settings = {{ xsd_version = "1.0" }}

[schemas.shapes-v09]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
engine_settings = {{ xsd_version = "9.0" }}

[schemas.rng-settings]
revision = "1"
language = "rng"
resource = "resource/rng@1"
engine_settings = {{ nope = true }}

[schemas.data-bad-settings]
revision = "1"
language = "json-schema"
resource = "resource/json-schema@1"
engine_settings = {{ nope = true }}

[schemas.data-wrong-settings]
revision = "1"
language = "json-schema"
resource = "resource/json-schema@1"
engine_settings = {{ format_assertion = "yes" }}

[schemas.unsupported]
revision = "1"
language = "schematron"
resource = "resource/shapes@1"

[formats.drawing]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
root_local_names = ["drawing"]

[formats.data]
revision = "1"
representation = "xdm-map"
media_type = "application/json"

[formats.yaml]
revision = "1"
representation = "xdm-map"
media_type = "application/yaml"

[formats.toml]
revision = "1"
representation = "xdm-map"
media_type = "application/toml"

[formats.lexical]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo+xml"
root_local_names = ["drawing"]

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[profiles.check]
revision = "1"
source_format = "format/drawing@1"
actions = [{{ id = "check-shapes", kind = "validate", schema = "schema/shapes@1" }}]
"""
    )
    (package / "catalog.toml").write_text(manifest, encoding="utf-8")
    (package / "shapes.xsd").write_bytes(XSD)
    (package / "shapes.rng").write_bytes(RNG_BYTES)
    (package / "data.schema.json").write_bytes(JSON_SCHEMA)
    (package / "format.schema.json").write_bytes(FORMAT_SCHEMA)
    info = tmp_path / "t16_extension_fixture-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: t16-extension-fixture\nVersion: 1.0\n", encoding="ascii")
    (info / "entry_points.txt").write_text(
        f"[pyxsd.catalog]\nt16 = {PACKAGE}\n"
        f"[pyxsd.bindings]\nshapes = {PACKAGE}.bindings:shapes\ndata = {PACKAGE}.bindings:data\n"
        f"lexical = {PACKAGE}.bindings:lexical\n",
        encoding="ascii",
    )
    (info / "RECORD").write_text(
        "".join(
            f"{PACKAGE}/{name},,\n"
            for name in (
                "__init__.py",
                "bindings.py",
                "catalog.toml",
                "shapes.xsd",
                "shapes.rng",
                "data.schema.json",
                "format.schema.json",
            )
        ),
        encoding="ascii",
    )
    dist = importlib.metadata.Distribution.at(info)
    points = list(dist.entry_points)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda *, group: tuple(point for point in points if point.group == group),
    )
    drawing = tmp_path / "drawing.xml"
    drawing.write_bytes(b'<drawing><rect width="2"/><rect width="4"/></drawing>')
    (tmp_path / "many.xml").write_bytes(b'<drawing many="true"><rect width="2"/></drawing>')
    native = tmp_path / "data.json"
    native.write_bytes(b'{"items": [{"name": "A"}, {"name": "B"}]}')
    (tmp_path / "invalid.json").write_bytes(b'{"items": 3}')
    (tmp_path / "datetime.json").write_bytes(b'{"d": "not-a-datetime"}')
    (tmp_path / "data.yaml").write_text("- name: A\n- name: B\n", encoding="utf-8")
    (tmp_path / "data.toml").write_text("[[items]]\nname = 'A'\n", encoding="utf-8")
    try:
        yield package, marker, drawing, native
    finally:
        sys.modules.pop(f"{PACKAGE}.bindings", None)
        sys.modules.pop(PACKAGE, None)


def _run(capsys, *args):
    try:
        status = main(list(args))
    except SystemExit as error:
        status = error.code
    output = capsys.readouterr()
    return status or 0, output.out, output.err


def _trust(name):
    return "--trust-extension", f"demo:{name}@1={PACKAGE}.bindings:{name}"


def test_css_view_operation(workspace, capsys):
    _package, marker, drawing, _native = workspace
    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        "--target",
        XML,
        "--installed-catalogs",
        "--operations",
        "selected",
        "--include-operation",
        CSS_OP,
        "--json",
    )
    assert status == 0, (error, text)
    assert CSS_OP in [item["operation_id"] for item in json.loads(text)["operations"]]
    assert not marker.exists()

    denied_status, _denied_out, _denied_err = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing",
        "--operation",
        CSS_OP,
        "--operations",
        "selected",
        "--include-operation",
        CSS_OP,
        "--json",
    )
    assert denied_status != 0 and not marker.exists()

    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing",
        "--operation",
        CSS_OP,
        "--operations",
        "selected",
        "--include-operation",
        CSS_OP,
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, (error, text)
    assert marker.exists()
    assert json.loads(text)["items"][0]["value"] == 2


@pytest.mark.parametrize("machine", [False, True], ids=["human", "json"])
def test_cli_policy_is_not_parse_strictness(workspace, capsys, machine):
    package, marker, drawing, native = workspace
    output = ("--json",) if machine else ()
    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        "--target",
        XML,
        "--installed-catalogs",
        *output,
    )
    assert status == 0, error
    assert OP in text and not marker.exists()

    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing/rect",
        "--many",
        "--operation",
        OP,
        "--arg",
        "factor=1.50",
        "--operations",
        "selected",
        "--include-operation",
        OP,
        *_trust("shapes"),
        *output,
    )
    assert status == 0, (error, text)
    if machine:
        batch = json.loads(text)
        assert batch["total"] == 2 and batch["complete"]
        assert [item["value"] for item in batch["items"]] == ["3.00", "6.00"]
        assert [item["location"]["path"][-1]["index"] for item in batch["items"]] == [1, 2]
    else:
        assert "3.00" in text and "6.00" in text
    assert marker.exists()

    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(native),
        "--target",
        JSON,
        "--installed-catalogs",
        "--pointer",
        "/items/1",
        "--pointer",
        "/items/0",
        "--many",
        "--operation",
        NATIVE_OP,
        "--arg",
        "text=null",
        *_trust("data"),
        *output,
    )
    assert status == 0, error
    if machine:
        items = json.loads(text)["items"]
        assert [item["location"]["pointer"] for item in items] == ["/items/1", "/items/0"]
        assert [item["value"] for item in items] == ["null", "null"]
    else:
        assert text.index("/items/1") < text.index("/items/0")

    for policy, expected in (("report", 0), ("enforce", 1)):
        status, text, error = _run(
            capsys,
            "validate",
            str(drawing),
            "--target",
            XML,
            "--strict",
            "--installed-catalogs",
            "--extension-validation",
            policy,
            *_trust("shapes"),
            *output,
        )
        assert status == expected, error
        assert "too-wide" in text
        if machine:
            result = json.loads(text)
            assert result["base_valid"] is True and result["rules_valid"] is False
            assert result["effective_valid"] is (policy == "report")
        else:
            assert "base_valid: true" in text and "rules_valid: false" in text

    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--include-rule",
        "too-wide",
        "--extension-validation",
        "enforce",
        *output,
    )
    assert status == 3 and "host grant" in error
    assert _run(
        capsys,
        "-s",
        str(package / "shapes.xsd"),
        "-i",
        str(drawing),
        "--strict",
    ) == (0, "", "")


@pytest.mark.parametrize(
    "args",
    [
        ("operations", "describe", "--unknown"),
        ("operations", "describe"),
        ("operations", "describe", "--target", XML, "--select", "/drawing"),
        ("operations", "describe", "doc.xml", "--target", XML, "--select", "/", "--pointer", ""),
        (
            "validate",
            "doc.xml",
            "--target",
            XML,
            "--extension-validation",
            "off",
            "--include-rule",
            "too-wide",
        ),
        ("validate", "doc.xml", "--target", XML, "--trust-extension", "demo:shapes@1"),
        (
            "operations",
            "call",
            "doc.xml",
            "--target",
            XML,
            "--select",
            "/drawing",
            "--operation",
            OP,
            "--operations",
            "off",
        ),
    ],
)
def test_extension_cli_usage_errors(capsys, args):
    status, _, error = _run(capsys, *args, "--json")
    assert status == 2
    assert json.loads(error)["error"]["exit_code"] == 2


def test_metadata_does_not_load_suppliers_or_download(workspace, capsys, tmp_path):
    package, marker, drawing, _ = workspace
    manifest = tmp_path / "remote.toml"
    manifest.write_text(
        (package / "catalog.toml")
        .read_text(encoding="utf-8")
        .replace(
            'path = "shapes.xsd"',
            'url = "https://example.test/shapes.xsd"',
        ),
        encoding="utf-8",
    )
    cache = tmp_path / "cache"
    args = ("--catalog", str(manifest), "--cache-root", str(cache))
    assert _run(capsys, "catalog", "list", *args, "--json")[0] == 0
    status, text, error = _run(capsys, "catalog", "show", XML, *args)
    assert status == 0, error
    assert OP in text
    status, text, error = _run(
        capsys, "operations", "describe", "--target", XML, *args, "--allow-network", "--json"
    )
    assert status == 0, error
    operations = json.loads(text)["operations"]
    assert any(item["operation_id"] == OP for item in operations)
    assert not cache.exists() and not marker.exists()
    status, _, error = _run(capsys, "validate", str(drawing), "--target", XML, *args, "--offline")
    assert status == 3 and "cache" in error
    assert not cache.exists() and not marker.exists()


def test_metadata_descriptions_and_catalog_surfaces(workspace, capsys):
    _, marker, _, _ = workspace
    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        "--target",
        XML,
        "--installed-catalogs",
        *_trust("shapes"),
    )
    assert status == 0, error
    assert "operation: " + OP in text
    assert "collection: demo:shapes@1 (selected)" in text
    assert 'example: scaled(factor="2.00")' in text
    assert "rule: demo:shapes@1#too-wide (lexical)" in text
    assert "member: scaled (method" in text
    assert not marker.exists()

    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        "--target",
        XML,
        "--installed-catalogs",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--collection",
        "demo:shapes@1",
        "--exclude-rule",
        "many-findings",
        "--json",
    )
    assert status == 0, error
    payload = json.loads(text)
    assert payload["policy"]["operations"] == "off"
    assert payload["policy"]["collections"] == ["demo:shapes@1"]
    assert payload["policy"]["exclude"] == ["many-findings"]
    assert payload["operations"] == [] and payload["rules"] == []
    assert payload["claims"][0]["selected"] is True
    assert payload["claims"][0]["operations_enabled"] is False

    status, text, error = _run(
        capsys,
        "catalog",
        "list",
        "--installed-catalogs",
        "--json",
    )
    assert status == 0, error
    listed = json.loads(text)
    assert [item["key"] for item in listed["extensions"]] == [
        "demo:data@1",
        "demo:lexical@1",
        "demo:shapes@1",
    ]
    assert all(item["default"] for item in listed["extensions"])
    status, text, error = _run(capsys, "catalog", "list", "--installed-catalogs")
    assert status == 0, error
    assert "extension demo:shapes@1 (xsd) -> " + XML in text

    status, text, error = _run(
        capsys,
        "catalog",
        "show",
        XML,
        "--installed-catalogs",
        *_trust("shapes"),
    )
    assert status == 0, error
    assert "operation: " + OP in text
    assert not marker.exists()
    status, text, error = _run(
        capsys,
        "catalog",
        "show",
        XML,
        "--installed-catalogs",
        "--json",
    )
    assert status == 0, error
    shown = json.loads(text)
    assert shown["record"]["id"] == XML
    assert shown["methods"]["target"] == XML
    assert [op["name"] for op in shown["methods"]["operations"] if op["name"] == "approximate"]
    assert any(rule["local_id"] == "too-wide" for rule in shown["methods"]["rules"])


@pytest.mark.parametrize(
    "args",
    [
        ("operations", "describe", "--target", XML, "--many", "--json"),
        ("operations", "describe", "--target", XML, "--operation", OP, "--json"),
        ("operations", "describe", "--target", XML, "--arg", "factor=1", "--json"),
        ("operations", "describe", "--target", XML, "--select", "/drawing", "--json"),
        ("operations", "describe", "--json"),
        ("operations", "describe", "--target", "catalog:demo/profile/check@1", "--json"),
        ("operations", "describe", "--target", "catalog:demo/schema/missing@1", "--json"),
        (
            "operations",
            "describe",
            "--target",
            XML,
            "--extension-validation",
            "off",
            "--include-rule",
            "too-wide",
            "--json",
        ),
        ("operations", "call", "doc.xml", "--target", XML, "--json"),
        (
            "operations",
            "call",
            "doc.xml",
            "--target",
            XML,
            "--select",
            "/",
            "--pointer",
            "",
            "--operation",
            OP,
            "--json",
        ),
        ("operations", "call", "doc.xml", "--target", XML, "--select", "/", "--json"),
        (
            "operations",
            "call",
            "doc.xml",
            "--target",
            XML,
            "--select",
            "/",
            "--operation",
            OP,
            "--operations",
            "off",
            "--json",
        ),
        ("catalog", "list", "--extension-validation", "off", "--include-rule", "x", "--json"),
        ("catalog", "show", XML, "--extension-validation", "off", "--include-rule", "x", "--json"),
        ("operations", "describe", "--target", XML, "--trust-extension", "broken", "--json"),
        (
            "operations",
            "describe",
            "--target",
            XML,
            "--trust-extension",
            "demo:x@1=a:b=c",
            "--json",
        ),
    ],
)
def test_extension_cli_usage_and_target_errors(workspace, capsys, args):
    status, _, error = _run(capsys, *args)
    if any("missing@1" in item for item in args):
        assert status == 3
    else:
        assert status == 2
    assert json.loads(error)["error"]["exit_code"] == status
    status, _, human_error = _run(capsys, "operations", "describe", "--target", XML, "--many")
    assert status == 2 and "pyxsd: error:" in human_error


def test_trust_grant_must_name_a_collection(workspace, capsys):
    status, _, error = _run(
        capsys,
        "catalog",
        "list",
        "--installed-catalogs",
        "--trust-extension",
        "demo:missing@1=t16_extension_fixture.bindings:shapes",
        "--json",
    )
    assert status == 3
    assert "demo:missing@1" in json.loads(error)["error"]["message"]


def test_occurrence_descriptions_and_policy_surfaces(workspace, capsys):
    _, _, drawing, native = workspace
    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing/rect",
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, error
    described = json.loads(text)
    assert described["target"] == XML
    assert described["operations"][0]["collection"] == "demo:shapes@1"
    assert any(item["operation_id"] == OP for item in described["operations"])

    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        str(native),
        "--target",
        JSON,
        "--installed-catalogs",
        "--pointer",
        "/items/0",
        *_trust("data"),
        "--json",
    )
    assert status == 0, error
    assert any(item["operation_id"] == NATIVE_OP for item in json.loads(text)["operations"])

    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["operations"] == []

    status, _, error = _run(
        capsys,
        "operations",
        "describe",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--pointer",
        "/drawing",
        "--json",
    )
    assert status == 2 and "use --select" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "operations",
        "describe",
        str(native),
        "--target",
        JSON,
        "--installed-catalogs",
        "--select",
        "/items",
        "--json",
    )
    assert status == 2 and "use --pointer" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "operations",
        "describe",
        str(drawing),
        "--target",
        "catalog:demo/schema/unsupported@1",
        "--installed-catalogs",
        "--json",
    )
    assert status == 3 and "schematron" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "operations",
        "describe",
        str(drawing),
        "--target",
        "catalog:demo/format/pdf@1",
        "--installed-catalogs",
        "--json",
    )
    assert status == 3 and "native" in json.loads(error)["error"]["message"]


def test_call_argument_errors_and_receiver_failures(workspace, capsys):
    _, _, drawing, native = workspace
    common = (
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing/rect[1]",
        *_trust("shapes"),
        "--json",
    )
    status, _, error = _run(
        capsys, *common, "--operation", "demo:shapes@1#operation:direct:missing"
    )
    assert status == 2 and "not advertised" in json.loads(error)["error"]["message"]
    status, _, error = _run(capsys, *common, "--operation", OP, "--arg", "broken")
    assert status == 2 and "NAME=VALUE" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        *common,
        "--operation",
        OP,
        "--arg",
        "factor=1",
        "--arg",
        "factor=2",
    )
    assert status == 2 and "more than once" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        *common,
        "--operation",
        OP,
        "--arg",
        "unknown=1",
    )
    assert status == 2 and "not advertised" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        *common,
        "--operation",
        "demo:shapes@1#operation:direct:nothing",
        "--arg",
        "nothing=oops",
    )
    assert status == 2 and "must be null" in json.loads(error)["error"]["message"]
    status, text, error = _run(
        capsys,
        *common,
        "--operation",
        "demo:shapes@1#operation:direct:nothing",
        "--arg",
        "nothing=null",
    )
    assert status == 0, (error, text)
    assert json.loads(text)["items"][0]["value"] == 2
    status, text, error = _run(
        capsys,
        *common,
        "--operation",
        "demo:shapes@1#operation:direct:approximate",
        "--arg",
        "scale=1.5",
    )
    assert status == 0, (error, text)
    assert json.loads(text)["items"][0]["value"] == 3.0
    status, _, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing/rect",
        *_trust("shapes"),
        "--operation",
        OP,
        "--arg",
        "factor=1",
        "--json",
    )
    assert status == 2 and "exactly one" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        *common,
        "--operation",
        OP,
        "--arg",
        "factor=1",
        "--extension-validation",
        "off",
        "--include-rule",
        "x",
        "--json",
    )
    assert status == 2 and "extension policy" in json.loads(error)["error"]["message"]

    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(native),
        "--target",
        JSON,
        "--installed-catalogs",
        "--pointer",
        "/items/0",
        *_trust("data"),
        "--operation",
        "demo:data@1#operation:view:items",
        "--arg",
        'values=["a", "b"]',
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["items"][0]["value"] == ["a", "b"]
    status, _, error = _run(
        capsys,
        "operations",
        "call",
        str(native),
        "--target",
        JSON,
        "--installed-catalogs",
        "--pointer",
        "/items/0",
        *_trust("data"),
        "--operation",
        "demo:data@1#operation:view:items",
        "--arg",
        "values=not-json",
        "--json",
    )
    assert status == 2 and "JSON value" in json.loads(error)["error"]["message"]

    status, text, error = _run(
        capsys,
        *common,
        "--operation",
        "demo:shapes@1#operation:direct:fails",
    )
    assert status == 1
    failed = json.loads(text)["items"][0]
    assert failed["value"] is None and failed["error"]["code"] == "operation-raised"
    assert "failed inside the receiver" in failed["error"]["message"]
    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--select",
        "/drawing/rect",
        *_trust("shapes"),
        "--operation",
        "demo:shapes@1#operation:direct:fails",
        "--many",
    )
    assert status == 1
    assert "error operation-raised" in text and "rect[2]" in text


def test_native_schema_and_other_format_validation(workspace, capsys):
    _, _, _, native = workspace
    status, text, error = _run(
        capsys,
        "validate",
        str(native),
        "--target",
        NATIVE_SCHEMA,
        "--installed-catalogs",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    valid = json.loads(text)
    assert valid["base_valid"] is True and valid["effective_valid"] is True
    assert valid["base_report"]["issues"] == []
    status, text, error = _run(
        capsys,
        "validate",
        str(native),
        "--target",
        NATIVE_SCHEMA,
        "--installed-catalogs",
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["base_valid"] is True

    invalid = native.with_name("invalid.json")
    status, text, error = _run(
        capsys,
        "validate",
        str(invalid),
        "--target",
        NATIVE_SCHEMA,
        "--installed-catalogs",
        "--strict",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 1, error
    verdict = json.loads(text)
    assert verdict["base_valid"] is False
    assert verdict["base_report"]["total_issues"] == 1
    status, text, error = _run(
        capsys,
        "validate",
        str(native),
        "--target",
        "catalog:demo/format/data@1",
        "--installed-catalogs",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["base_valid"] is None

    yaml = native.with_name("data.yaml")
    for target, path in (
        ("catalog:demo/format/yaml@1", yaml),
        ("catalog:demo/format/toml@1", native.with_name("data.toml")),
    ):
        status, text, error = _run(
            capsys,
            "validate",
            str(path),
            "--target",
            target,
            "--installed-catalogs",
            "--operations",
            "off",
            "--extension-validation",
            "off",
        )
        assert status == 0, error
        assert "base_valid: not_applicable" in text
        assert "rules_valid: not_applicable" in text
    for target, path in (
        ("catalog:demo/format/yaml@1", yaml),
        ("catalog:demo/format/toml@1", native.with_name("data.toml")),
    ):
        status, text, error = _run(
            capsys,
            "validate",
            str(path),
            "--target",
            target,
            "--installed-catalogs",
            "--json",
        )
        assert status == 0, error
        assert json.loads(text)["base_valid"] is None

    status, text, error = _run(
        capsys,
        "validate",
        str(yaml),
        "--target",
        "catalog:demo/format/yaml@1",
        "--installed-catalogs",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["base_valid"] is None
    assert json.loads(text)["rules_valid"] is None

    status, text, error = _run(
        capsys,
        "validate",
        str(native.with_name("drawing.xml")),
        "--target",
        RNG,
        "--installed-catalogs",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["base_valid"] is True


def test_rules_reports_incomplete_and_many_findings(workspace, capsys):
    _, _, drawing, native = workspace
    many = drawing.with_name("many.xml")
    status, text, error = _run(
        capsys,
        "validate",
        str(many),
        "--target",
        XML,
        "--installed-catalogs",
        "--extension-validation",
        "report",
        "--strict",
        *_trust("shapes"),
    )
    assert status == 0, (error, text)
    assert "base_valid: true" in text and "effective_valid: true" in text
    assert "findings total; output truncated" in text

    status, text, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--extension-validation",
        "enforce",
        *_trust("shapes"),
        "--strict",
        "--json",
    )
    assert status == 1, error
    assert json.loads(text)["effective_valid"] is False
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--extension-validation",
        "enforce",
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, error

    status, text, error = _run(
        capsys,
        "validate",
        str(native),
        "--target",
        JSON,
        "--installed-catalogs",
        "--include-rule",
        "needs-typed",
        "--extension-validation",
        "enforce",
        "--strict",
        *_trust("data"),
        "--json",
    )
    assert status == 3
    incomplete = json.loads(text)
    assert incomplete["required_incomplete"] is True
    assert incomplete["effective_valid"] is None
    assert incomplete["rules_valid"] is None


def test_legacy_validation_route_and_stubs(workspace, capsys, tmp_path):
    package, marker, drawing, _ = workspace
    status, text, error = _run(
        capsys,
        "-i",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--extension-validation",
        "report",
        "--strict",
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, error
    result = json.loads(text)
    assert result["base_valid"] is True and result["effective_valid"] is True
    assert marker.exists()
    status, _, error = _run(
        capsys,
        "-i",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--strict",
        "--extension-validation",
        "enforce",
        *_trust("shapes"),
    )
    assert status == 1 and error == ""

    malformed = drawing.with_name("invalid.xml")
    malformed.write_bytes(b'<drawing><rect width="oops"/></drawing>')
    status, text, error = _run(
        capsys,
        "-i",
        str(malformed),
        "--target",
        XML,
        "--installed-catalogs",
        "--strict",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 1, error
    assert json.loads(text)["base_valid"] is False

    status, _, error = _run(
        capsys, "-i", str(drawing), "--target", XML, "-s", str(package / "shapes.xsd"), "--json"
    )
    assert status == 2 and "--target" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "-i",
        str(drawing),
        "--target",
        XML,
        "-t",
        "PrintData()",
        "--json",
    )
    assert status == 2 and "transforms" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "-i",
        str(drawing),
        "--target",
        XML,
        "-k",
        "--json",
    )
    assert status == 2 and "parsed" in json.loads(error)["error"]["message"]
    status, _, error = _run(capsys, "-i", str(drawing), "--operations", "off", "--json")
    assert status == 2 and "--target" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "-i",
        str(drawing),
        "--extension-validation",
        "off",
        "--include-rule",
        "x",
    )
    assert status == 2 and "--target" in error
    status, _, error = _run(
        capsys,
        "-i",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--extension-validation",
        "off",
        "--include-rule",
        "x",
        "--json",
    )
    assert status == 2 and "extension policy" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "--target",
        XML,
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "-i/--inputXml" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        XML,
        "--installed-catalogs",
        "--extension-validation",
        "off",
        "--include-rule",
        "x",
        "--json",
    )
    assert status == 2 and "extension policy" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "--target",
        "catalog:demo/schema/missing@1",
        "-i",
        str(drawing),
        "--installed-catalogs",
        "--json",
    )
    assert status == 3 and json.loads(error)["error"]["exit_code"] == 3

    out = tmp_path / "catalog.pyi"
    status, text, error = _run(
        capsys,
        "--emit-stubs",
        str(out),
        "--target",
        XML,
        "--installed-catalogs",
        *_trust("shapes"),
    )
    assert status == 0, error
    stub = out.read_text(encoding="utf-8")
    assert "class Rectangle" in stub and "scaled" in stub

    status, text, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        XML,
        "--installed-catalogs",
        "--stubs-compact",
        *_trust("shapes"),
    )
    assert status == 0, error
    assert "class Rectangle" in text and "scaled" in text

    status, _, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        RNG,
        "--installed-catalogs",
        "--schema-language",
        "relax-ng",
    )
    assert status == 2 and "schema-language" in error
    status, text, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        RNG,
        "--installed-catalogs",
    )
    assert status == 0, error
    assert "drawing" in text
    status, _, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        NATIVE_SCHEMA,
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "does not generate type stubs" in json.loads(error)["error"]["message"]
    status, _, error = _run(capsys, "--emit-stubs", "--installed-catalogs", "--json")
    assert status == 2 and "requires a catalog schema" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        XML,
        "-s",
        str(package / "shapes.xsd"),
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "cannot be combined" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        "catalog:demo/schema/unsupported@1",
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "does not generate type stubs" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        JSON,
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "schema record" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "--emit-stubs",
        str(tmp_path / "no" / "out.pyi"),
        "--target",
        XML,
        "--installed-catalogs",
        *_trust("shapes"),
        "--json",
    )
    assert status == 3 and "No such file" in json.loads(error)["error"]["message"]


def test_legacy_cli_forwarding_budget_and_conflicts(capsys):
    from pyxsd.cli import main as legacy_main

    with pytest.raises(SystemExit) as forwarded:
        legacy_main(["operations", "describe", "--json"])
    assert forwarded.value.code == 2
    for value in ("0", "-2", "abc"):
        with pytest.raises(SystemExit) as invalid:
            legacy_main(["--max-source-bytes", value])
        assert invalid.value.code == 2
    status, _, error = _run(
        capsys,
        "--max-source-bytes",
        "3",
    )
    assert status == 2 and "--target" in error
    status, _, error = _run(
        capsys,
        "-i",
        "doc.xml",
        "--catalog-override",
        XML,
        "--json",
    )
    assert status == 2 and "--catalog-override requires --catalog" in error


def test_json_projection_fallback_is_safe():
    from pyxsd.operations_cli import _json_value

    assert _json_value(1.25) == 1.25

    class Marker:
        def __str__(self):
            return "marker"

    assert _json_value(Marker()) == "marker"


def test_validate_policy_conflicts_and_plain_route(workspace, capsys):
    _, _, drawing, _ = workspace
    for machine in (False, True):
        args = (
            "validate",
            str(drawing),
            "--target",
            XML,
            "--installed-catalogs",
            "--extension-validation",
            "off",
            "--include-rule",
            "x",
        )
        if machine:
            args += ("--json",)
        status, _, error = _run(capsys, *args)
        assert status == 2 and "extension policy" in error
        assert ("error" in json.loads(error)) if machine else ("pyxsd: error:" in error)


def test_pipeline_extension_policy_options(workspace, capsys):
    _, _, drawing, _ = workspace
    status, text, error = _run(
        capsys,
        "pipeline",
        "routes",
        str(drawing),
        "--to",
        "format/drawing@1",
        "--format",
        "format/drawing@1",
        "--profile",
        "profile/check@1",
        "--installed-catalogs",
        "--collection",
        "demo:shapes@1",
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, error
    assert "available" in json.loads(text)

    status, _, error = _run(
        capsys,
        "pipeline",
        "routes",
        str(drawing),
        "--to",
        "format/drawing@1",
        "--format",
        "format/drawing@1",
        "--profile",
        "profile/check@1",
        "--installed-catalogs",
        "--collection",
        "demo:shapes@1",
        "--json",
    )
    assert status == 0, error

    status, _, error = _run(
        capsys,
        "pipeline",
        "compile",
        str(drawing),
        "--profile",
        "profile/check@1",
        "--installed-catalogs",
        "--collection",
        "demo:shapes@1",
        "--json",
    )
    assert status == 3 and "blocked" in json.loads(error)["error"]["message"]
    status, text, error = _run(
        capsys,
        "pipeline",
        "compile",
        str(drawing),
        "--profile",
        "profile/check@1",
        "--installed-catalogs",
        "--collection",
        "demo:shapes@1",
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, error
    assert "identity" in json.loads(text)

    status, _, error = _run(
        capsys,
        "pipeline",
        "compile",
        str(drawing),
        "--profile",
        "profile/check@1",
        "--installed-catalogs",
        "--extension-validation",
        "off",
        "--include-rule",
        "x",
        "--json",
    )
    assert status == 2 and "extension policy" in json.loads(error)["error"]["message"]

    status, _, error = _run(
        capsys,
        "pipeline",
        "compile",
        str(drawing),
        "--nvdl",
        "missing.nvdl",
        "--operations",
        "off",
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "--nvdl" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "pipeline",
        "compile",
        str(drawing),
        "--association",
        "--operations",
        "off",
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "--profile" in json.loads(error)["error"]["message"]
    status, _, error = _run(
        capsys,
        "pipeline",
        "run",
        str(drawing),
        "--transform",
        "transform/x@1",
        "--to",
        "format/drawing@1",
        "--output",
        "out=null",
        "--operations",
        "off",
        "--installed-catalogs",
        "--json",
    )
    assert status == 2 and "--transform" in json.loads(error)["error"]["message"]


def test_incomplete_required_rules_fail_without_strict(workspace, capsys):
    _, _, _, native = workspace
    for machine in (False, True):
        args = [
            "validate",
            str(native),
            "--target",
            JSON,
            "--installed-catalogs",
            "--include-rule",
            "needs-typed",
            "--extension-validation",
            "enforce",
            *_trust("data"),
        ]
        if machine:
            args.append("--json")
        status, text, error = _run(capsys, *args)
        assert status == 3, (error, text)
        if machine:
            payload = json.loads(text)
            assert payload["required_incomplete"] is True
            assert payload["operational_gate_failure"] is True
        else:
            assert "effective_valid: not_applicable" in text
            assert "status: incomplete" in text


def test_validation_claims_report_ungranted_optional_default(workspace, capsys):
    _, _, drawing, _ = workspace
    status, text, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--json",
    )
    assert status == 0, error
    payload = json.loads(text)
    assert payload["base_valid"] is True
    claim = payload["claims"][0]
    assert claim["collection"] == "demo:shapes@1"
    assert claim["blocked"] is True and claim["authorized"] is False
    assert "host grant" in claim["reason"]
    assert claim["remediation"]
    status, text, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
    )
    assert status == 0, error
    assert "collection: demo:shapes@1 (blocked)" in text
    assert "no matching host grant" in text
    assert "remediation:" in text


def test_describe_selection_errors_are_usage_errors(workspace, capsys):
    _, _, drawing, native = workspace
    for machine in (False, True):
        tail = ["--json"] if machine else []
        status, _, error = _run(
            capsys,
            "operations",
            "describe",
            str(drawing),
            "--target",
            XML,
            "--installed-catalogs",
            "--select",
            "/t:rect",
            *tail,
        )
        assert status == 2
        if machine:
            assert json.loads(error)["error"]["exit_code"] == 2
        else:
            assert "pyxsd: error:" in error
        status, _, error = _run(
            capsys,
            "operations",
            "describe",
            str(native),
            "--target",
            JSON,
            "--installed-catalogs",
            "--pointer",
            "/items/99",
            *tail,
        )
        assert status == 2
        if machine:
            assert json.loads(error)["error"]["exit_code"] == 2
        else:
            assert "pyxsd: error:" in error


def test_base_report_locations_and_human_addresses(workspace, capsys):
    _, _, drawing, native = workspace
    status, text, error = _run(
        capsys,
        "validate",
        str(native.with_name("invalid.json")),
        "--target",
        NATIVE_SCHEMA,
        "--installed-catalogs",
        "--strict",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 1, error
    issue = json.loads(text)["base_report"]["issues"][0]
    assert issue["location"]["pointer"] == "/items"
    assert issue["location"]["native_present"] is True

    malformed = drawing.with_name("invalid.xml")
    malformed.write_bytes(b'<drawing><rect width="oops"/></drawing>')
    status, text, error = _run(
        capsys,
        "validate",
        str(malformed),
        "--target",
        XML,
        "--installed-catalogs",
        "--strict",
        "--operations",
        "off",
        "--extension-validation",
        "off",
    )
    assert status == 1, error
    assert "at path=/drawing/rect" in text
    assert "{'path'" not in text
    status, text, error = _run(
        capsys,
        "validate",
        str(malformed),
        "--target",
        XML,
        "--installed-catalogs",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    issue = json.loads(text)["base_report"]["issues"][0]
    assert issue["location"]["path"][-1] == {"name": "rect", "index": 1}
    assert issue["location"]["native_present"] is True


def test_json_schema_format_assertion_and_relative_ref(workspace, capsys, tmp_path):
    _, _, _, native = workspace
    datetime_file = native.with_name("datetime.json")
    status, text, error = _run(
        capsys,
        "validate",
        str(datetime_file),
        "--target",
        "catalog:demo/schema/data-format@1",
        "--installed-catalogs",
        "--strict",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 1, error
    payload = json.loads(text)
    assert payload["base_valid"] is False
    assert payload["base_report"]["issues"][0]["location"]["pointer"] == "/d"

    for target in (
        "catalog:demo/schema/data-bad-settings@1",
        "catalog:demo/schema/data-wrong-settings@1",
    ):
        status, _, error = _run(
            capsys,
            "validate",
            str(native),
            "--target",
            target,
            "--installed-catalogs",
            "--json",
        )
        assert (
            status == 3
            and "unsupported or mistyped schema option" in json.loads(error)["error"]["message"]
        )

    root = tmp_path / "refcatalog"
    root.mkdir()
    root_schema = b'{"$ref": "defs.json#/$defs/value"}'
    defs_schema = b'{"$defs": {"value": {"type": "integer"}}}'
    (root / "root.json").write_bytes(root_schema)
    (root / "defs.json").write_bytes(defs_schema)
    manifest = root / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "test_operations_cli/1"\nnamespace = "local"\nmanifest_revision = "1"\n\n'
        "[resources.root]\n"
        'revision = "1"\n'
        'path = "root.json"\n'
        f'sha256 = "{sha256(root_schema).hexdigest()}"\n'
        'media_type = "application/schema+json"\n\n'
        "[resources.defs]\n"
        'revision = "1"\n'
        'path = "defs.json"\n'
        f'sha256 = "{sha256(defs_schema).hexdigest()}"\n'
        'media_type = "application/schema+json"\n\n'
        "[schemas.root]\n"
        'revision = "1"\n'
        'language = "json-schema"\n'
        'resource = "resource/root@1"\n',
        encoding="utf-8",
    )
    instance = root / "instance.json"
    instance.write_text("3", encoding="utf-8")
    args = [
        "validate",
        str(instance),
        "--target",
        "catalog:local/schema/root@1",
        "--catalog",
        str(manifest),
        "--strict",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    ]
    status, text, error = _run(capsys, *args)
    assert status == 0, error
    assert json.loads(text)["base_valid"] is True
    instance.write_text('"wrong"', encoding="utf-8")
    status, text, error = _run(capsys, *args)
    assert status == 1, error
    assert json.loads(text)["base_valid"] is False


def test_describe_metadata_exposes_blocked_claims_without_loading(workspace, capsys):
    _, marker, _, _ = workspace
    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        "--target",
        XML,
        "--installed-catalogs",
        "--json",
    )
    assert status == 0, error
    payload = json.loads(text)
    assert any(item["operation_id"] == OP for item in payload["operations"])
    assert payload["claims"][0]["blocked"] is True
    assert "host grant" in payload["claims"][0]["reason"]
    assert not marker.exists()
    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        "--target",
        XML,
        "--installed-catalogs",
        "--include-operation",
        OP,
        "--json",
    )
    assert status == 0, error
    assert any(item["operation_id"] == OP for item in json.loads(text)["operations"])


def test_base_uri_and_stub_engine_settings(workspace, capsys):
    _, _, drawing, _ = workspace
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--base-uri",
        "https://example.test/input/drawing.xml",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--base-uri",
        "https://example.test/input/drawing.xml",
        "--select",
        "/drawing/rect[1]",
        *_trust("shapes"),
        "--operation",
        OP,
        "--arg",
        "factor=2",
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["items"][0]["value"] == "4"
    for target, expected in (
        ("catalog:demo/schema/shapes-v10@1", 0),
        ("catalog:demo/schema/shapes-v09@1", 3),
        ("catalog:demo/schema/bad-settings@1", 3),
        ("catalog:demo/schema/bad-type-settings@1", 3),
        ("catalog:demo/schema/rng-settings@1", 3),
    ):
        status, _, error = _run(
            capsys,
            "--emit-stubs",
            "--target",
            target,
            "--installed-catalogs",
            "--json",
        )
        assert status == expected, (target, error)
        if expected:
            assert json.loads(error)["error"]["exit_code"] == 3
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        "catalog:demo/schema/bad-settings@1",
        "--installed-catalogs",
        "--json",
    )
    assert (
        status == 3
        and "unsupported or mistyped schema option" in json.loads(error)["error"]["message"]
    )


def test_location_address_helpers():
    from pyxsd.operations_cli import _issue_location, _location_address

    assert _location_address(None) == ""
    assert _location_address({"path": []}) == ""
    assert _location_address({"pointer": "/a"}) == "pointer=/a"
    assert (
        _location_address({"path": [{"name": "a", "index": 1}, {"name": "b", "index": 2}]})
        == "path=/a/b[2]"
    )
    assert _issue_location(None).native is None


class _SchemaSourceSpy:
    def __init__(self, inner, event):
        self._inner = inner
        self._event = event

    def compile(self, *args, **kwargs):
        self._event["compile"] = {"args": args, "kwargs": kwargs}
        return self._inner.compile(*args, **kwargs)


def _spy_schema_source(monkeypatch):
    from pyxsd.catalog.registry import Catalog

    events = []
    original = Catalog.schema_source

    def spy(self, ref, **kwargs):
        event = {
            "ref": str(ref),
            "kwargs": dict(kwargs),
        }
        inner = original(self, ref, **kwargs)
        event["binding"] = inner.binding.preset
        events.append(event)
        return _SchemaSourceSpy(inner, event)

    monkeypatch.setattr(Catalog, "schema_source", spy)
    return events


def test_catalog_validation_and_stubs_use_schema_source_policy(
    workspace, capsys, tmp_path, monkeypatch
):
    package, marker, drawing, _ = workspace
    manifest = package / "catalog.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            '[schemas.shapes]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/shapes@1"',
            '[schemas.shapes]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/shapes@1"\nbinding = { preset = "lax" }',
        ),
        encoding="utf-8",
    )
    cache = tmp_path / "schema-cache"
    events = _spy_schema_source(monkeypatch)
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--cache-root",
        str(cache),
        "--extension-validation",
        "report",
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, error
    assert marker.exists()
    validation = events[-1]
    assert validation["ref"] == XML
    assert validation["kwargs"]["cache_root"] is None
    assert validation["kwargs"]["remote_policy"] is None
    host_policy = validation["kwargs"]["resource_policy"]
    assert host_policy.store.cache.root == cache
    assert validation["binding"] == "lax"
    compile_call = validation["compile"]["kwargs"]
    assert compile_call["allow_network"] is False
    assert compile_call["extensions"] is not None
    assert compile_call["extension_policy"] == compile_call["extensions"].extension_policy
    assert compile_call["extension_policy"].extension_validation == "report"

    events.clear()
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        XML,
        "--installed-catalogs",
        "--cache-root",
        str(cache),
        "--allow-network",
        "--allow-origin",
        "https://example.test",
        "--extension-validation",
        "report",
        *_trust("shapes"),
        "--json",
    )
    assert status == 0, error
    network = events[-1]
    assert network["kwargs"]["cache_root"] is None
    assert network["kwargs"]["remote_policy"] is None
    origins = network["kwargs"]["resource_policy"].policy.allowed_origins
    assert ("https", "example.test", 443) in origins
    assert network["compile"]["kwargs"]["allow_network"] is True

    events.clear()
    status, text, error = _run(
        capsys,
        "--emit-stubs",
        "--target",
        XML,
        "--installed-catalogs",
        "--cache-root",
        str(cache),
        *_trust("shapes"),
    )
    assert status == 0, error
    assert "class Rectangle" in text
    stub = events[-1]
    assert stub["ref"] == XML
    assert stub["kwargs"]["cache_root"] is None
    assert stub["kwargs"]["remote_policy"] is None
    assert stub["kwargs"]["resource_policy"].store.cache.root == cache
    assert stub["binding"] == "lax"
    stub_compile = stub["compile"]["kwargs"]
    assert stub_compile["allow_network"] is False
    assert stub_compile["extensions"] is not None
    assert stub_compile["extension_policy"] == stub_compile["extensions"].extension_policy

    for flag, value in (
        ("--mode", "lax"),
        ("--namespaces", "legacy"),
        ("--xsd-version", "1.0"),
    ):
        status, _, error = _run(
            capsys,
            "--emit-stubs",
            "--target",
            XML,
            "--installed-catalogs",
            flag,
            value,
            "--json",
        )
        assert status == 2, (flag, error)
        assert flag in json.loads(error)["error"]["message"]
        assert "declarative schema record" in json.loads(error)["error"]["message"]


def test_catalog_schema_host_policy_forwards_cli_limits_and_origins(
    workspace, capsys, tmp_path, monkeypatch
):
    from tests.test_remote_policy import FakeTransport, Resolver, response

    from pyxsd.catalog import (
        Catalog,
        FileCatalogSource,
        ResourceCache,
        ResourceLimits,
        VerifiedResourceStore,
    )
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.remote import RemoteResourcePolicy

    _, _, drawing, _ = workspace
    origin = "https://schemas.example.org"
    cross_origin = "https://cdn.example.org"
    url = f"{origin}/shapes.xsd"
    manifest = tmp_path / "remote.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "cli/remote"
namespace = "remote"
manifest_revision = "1"

[resources.shapes]
revision = "1"
url = "{url}"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
acquisition = {{ origins = ["{origin}"], max_response_bytes = 1048576 }}
""",
        encoding="utf-8",
    )
    cache = tmp_path / "remote-cache"
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({url: response(url, XSD)})
    store = VerifiedResourceStore(ResourceCache(cache), ResourceLimits())
    seed = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(
            transport=transport,
            resolver=Resolver(),
            allowed_origins=[origin],
        ),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
    )
    catalog.fetch(["catalog:remote/resource/shapes@1"], store, seed)
    assert transport.requests == [url]

    events = _spy_schema_source(monkeypatch)
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        "catalog:remote/schema/shapes@1",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(cache),
        "--max-response-bytes",
        "4096",
        "--max-source-bytes",
        "65536",
        "--max-member-bytes",
        "32768",
        "--allow-origin",
        cross_origin,
        "--json",
    )
    assert status == 0, error
    event = events[-1]
    host = event["kwargs"]["resource_policy"]
    assert host.store.cache.root == cache
    assert host.store.limits.source_bytes == 65536
    assert host.store.limits.member_bytes == 32768
    assert host.policy.limits.response_bytes == 4096
    origins = host.policy.allowed_origins
    assert ("https", "schemas.example.org", 443) in origins
    assert ("https", "cdn.example.org", 443) in origins
    assert event["compile"]["kwargs"]["allow_network"] is False

    events.clear()
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        "catalog:remote/schema/shapes@1",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(cache),
        "--max-response-bytes",
        "2048",
        "--json",
    )
    assert status == 0, error
    host = events[-1]["kwargs"]["resource_policy"]
    assert host.policy.limits.response_bytes == 2048
    assert ("https", "schemas.example.org", 443) in host.policy.allowed_origins


def test_cli_allow_network_remote_schema_fetches_through_host_policy(
    workspace, capsys, tmp_path, monkeypatch
):
    from tests.test_remote_policy import FakeTransport, Resolver, response

    from pyxsd import pipeline_cli as pc
    from pyxsd.remote import RemoteLimits, RemoteResourcePolicy

    _, _, drawing, _ = workspace
    origin = "https://schemas.example.org"
    url = f"{origin}/shapes.xsd"
    manifest = tmp_path / "remote-fetch.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "cli/remote-fetch"
namespace = "remote"
manifest_revision = "1"

[resources.shapes]
revision = "1"
url = "{url}"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
acquisition = {{ origins = ["{origin}"], max_response_bytes = 1048576 }}
""",
        encoding="utf-8",
    )
    cache = tmp_path / "fetch-cache"
    assert not cache.exists()
    transport = FakeTransport({url: response(url, XSD)})

    def make_policy(allow_network, *, response_bytes=None, allowed_origins=()):
        assert allow_network is True
        limits = (
            RemoteLimits()
            if response_bytes is None
            else RemoteLimits(response_bytes=response_bytes)
        )
        return RemoteResourcePolicy(
            allow_local_remote=allow_network,
            allowed_origins=allowed_origins,
            limits=limits,
            transport=transport,
            resolver=Resolver(),
        )

    monkeypatch.setattr(pc, "_make_policy", make_policy)
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        "catalog:remote/schema/shapes@1",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(cache),
        "--allow-network",
        "--json",
    )
    assert status == 0, error
    assert transport.requests == [url]
    assert (cache / "objects" / "sha256" / sha256(XSD).hexdigest()).is_file()


def test_cli_allow_network_remote_schema_enforces_declared_response_limit(
    workspace, capsys, tmp_path, monkeypatch
):
    from tests.test_remote_policy import FakeTransport, Resolver, response

    from pyxsd import pipeline_cli as pc
    from pyxsd.remote import RemoteLimits, RemoteResourcePolicy

    _, _, drawing, _ = workspace
    origin = "https://schemas.example.org"
    url = f"{origin}/shapes.xsd"
    manifest = tmp_path / "remote-limit.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "cli/remote-limit"
namespace = "remote"
manifest_revision = "1"

[resources.shapes]
revision = "1"
url = "{url}"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "resource/shapes@1"
acquisition = {{ origins = ["{origin}"], max_response_bytes = 10 }}
""",
        encoding="utf-8",
    )
    cache = tmp_path / "limit-cache"
    transport = FakeTransport({url: response(url, XSD)})

    def make_policy(allow_network, *, response_bytes=None, allowed_origins=()):
        assert allow_network is True
        limits = (
            RemoteLimits()
            if response_bytes is None
            else RemoteLimits(response_bytes=response_bytes)
        )
        return RemoteResourcePolicy(
            allow_local_remote=allow_network,
            allowed_origins=allowed_origins,
            limits=limits,
            transport=transport,
            resolver=Resolver(),
        )

    monkeypatch.setattr(pc, "_make_policy", make_policy)
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        "catalog:remote/schema/shapes@1",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(cache),
        "--allow-network",
        "--json",
    )
    assert status == 3
    assert "response_bytes=10" in json.loads(error)["error"]["message"]
    assert transport.requests == [url]
    assert not (cache / "objects" / "sha256" / sha256(XSD).hexdigest()).exists()


@pytest.mark.parametrize("alias_ref", ["resource/shapes", "catalog:remote/resource/shapes"])
def test_cli_schema_host_policy_resolves_aliased_entry_resource(
    workspace, capsys, tmp_path, monkeypatch, alias_ref
):
    from tests.test_remote_policy import FakeTransport, Resolver, response

    from pyxsd.catalog import (
        Catalog,
        FileCatalogSource,
        ResourceCache,
        ResourceLimits,
        VerifiedResourceStore,
    )
    from pyxsd.catalog.policy import CatalogResourcePolicy
    from pyxsd.catalog.settings import FetchMode
    from pyxsd.remote import RemoteResourcePolicy

    _, _, drawing, _ = workspace
    origin = "https://schemas.example.org"
    url = f"{origin}/shapes.xsd"
    manifest = tmp_path / f"alias-{len(alias_ref)}.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "cli/alias"
namespace = "remote"
manifest_revision = "1"

[resources.shapes]
revision = "1"
url = "{url}"
sha256 = "{sha256(XSD).hexdigest()}"
media_type = "application/xml"

[aliases]
"resource/shapes" = "resource/shapes@1"

[schemas.shapes]
revision = "1"
language = "xsd"
resource = "{alias_ref}"
acquisition = {{ origins = ["{origin}"], max_response_bytes = 1048576 }}
""",
        encoding="utf-8",
    )
    cache = tmp_path / f"alias-cache-{len(alias_ref)}"
    catalog = Catalog.load([FileCatalogSource(manifest)])
    transport = FakeTransport({url: response(url, XSD)})
    store = VerifiedResourceStore(ResourceCache(cache), ResourceLimits())
    seed = CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(
            transport=transport,
            resolver=Resolver(),
            allowed_origins=[origin],
        ),
        store=store,
        fetch_mode=FetchMode.ON_DEMAND,
    )
    catalog.fetch(["catalog:remote/resource/shapes@1"], store, seed)
    events = _spy_schema_source(monkeypatch)
    status, _, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        "catalog:remote/schema/shapes@1",
        "--catalog",
        str(manifest),
        "--cache-root",
        str(cache),
        "--json",
    )
    assert status == 0, error
    host = events[-1]["kwargs"]["resource_policy"]
    assert ("https", "schemas.example.org", 443) in host.policy.allowed_origins


def test_json_schema_native_validation_stays_outside_schema_source(workspace, capsys, monkeypatch):
    _, _, _, native = workspace
    events = _spy_schema_source(monkeypatch)
    status, _, error = _run(
        capsys,
        "validate",
        str(native),
        "--target",
        NATIVE_SCHEMA,
        "--installed-catalogs",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    assert events == []


def _binding_catalog(tmp_path, name, bindings):
    from pyxsd.catalog import Catalog, FileCatalogSource

    safe_name = "".join(character if character.isalnum() else "-" for character in name)
    entries = []
    factories = {"xml": lexical, "json": data}
    for index, binding in enumerate(bindings):
        collection_name = f"{binding}-{safe_name}-{index}"
        entries.append(
            collection_entry(
                name=collection_name,
                revision="1",
                target=LEXICAL,
                binding=binding,
                supplier="t16-extension-fixture",
                entry_point=collection_name,
                inventory=tomllib.loads(factories[binding]().describe().to_manifest()),
            )
        )
    manifest = (
        envelope_toml(payload={"collections": entries})
        + """
[formats.lexical]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"
"""
    )
    directory = tmp_path / safe_name
    directory.mkdir()
    path = directory / "catalog.toml"
    path.write_text(manifest, encoding="utf-8")
    catalog = Catalog.discover(sources=[FileCatalogSource(path)], installed=False)
    keys = {
        binding: tuple(
            collection.key
            for collection in catalog.extension_index.collections.values()
            if collection.binding == binding
        )
        for binding in ("xml", "json")
    }
    return catalog, keys


def _format_input(media_type, representation="xdm-document"):
    return SimpleNamespace(id=LEXICAL, media_type=media_type, representation=representation)


def test_xml_format_static_and_document_operations(workspace, capsys):
    _package, marker, drawing, _native = workspace
    common = ("--target", LEXICAL, "--installed-catalogs")
    status, text, error = _run(capsys, "operations", "describe", *common, "--json")
    assert status == 0, error
    assert LEXICAL_VIEW in [op["operation_id"] for op in json.loads(text)["operations"]]
    assert not marker.exists()

    status, _text, _error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        *common,
        "--select",
        "/drawing",
        "--operation",
        LEXICAL_VIEW,
        "--json",
    )
    assert status != 0 and not marker.exists()

    status, text, error = _run(
        capsys,
        "operations",
        "describe",
        str(drawing),
        *common,
        "--select",
        "/drawing",
        *_trust("lexical"),
        "--json",
    )
    assert status == 0, error
    assert LEXICAL_VIEW in [op["operation_id"] for op in json.loads(text)["operations"]]
    assert marker.exists()

    marker.unlink()
    sys.modules.pop(f"{PACKAGE}.bindings", None)
    sys.modules.pop(PACKAGE, None)
    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        *common,
        "--select",
        "/drawing",
        "--operation",
        LEXICAL_VIEW,
        *_trust("lexical"),
        "--json",
    )
    assert status == 0, error
    item = json.loads(text)["items"][0]
    assert item["value"] == 2
    assert item["location"]["path"][0]["name"] == "drawing"

    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        *common,
        "--select",
        "/drawing/rect[2]",
        "--operation",
        LEXICAL_OP,
        "--arg",
        "factor=2.00",
        *_trust("lexical"),
        "--json",
    )
    assert status == 0, (error, text)
    batch = json.loads(text)
    assert batch["items"][0]["error"] is None
    assert [entry["value"] for entry in batch["items"]] == ["8.00"]
    assert batch["items"][0]["location"]["path"][-1] == {"name": "rect", "index": 2}

    status, text, error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        *common,
        "--select",
        "/drawing/rect",
        "--many",
        "--operation",
        LEXICAL_OP,
        "--arg",
        "factor=2.00",
        *_trust("lexical"),
        "--json",
    )
    assert status == 0, error
    items = json.loads(text)["items"]
    assert [entry["value"] for entry in items] == ["4.00", "8.00"]
    assert [entry["location"]["path"][-1]["index"] for entry in items] == [1, 2]
    assert all(entry["location"]["path"][0]["name"] == "drawing" for entry in items)


def test_xml_format_validation_has_no_base_schema_report(workspace, capsys, monkeypatch):
    from pyxsd.catalog.registry import Catalog

    _package, _marker, drawing, _native = workspace

    def unexpected_schema_source(self, ref, **kwargs):
        raise AssertionError(f"unexpected grammar acquisition: {ref}")

    monkeypatch.setattr(Catalog, "schema_source", unexpected_schema_source)
    status, text, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        LEXICAL,
        "--installed-catalogs",
        "--extension-validation",
        "report",
        *_trust("lexical"),
        "--json",
    )
    assert status == 0, error
    payload = json.loads(text)
    assert payload["base_valid"] is None and payload["base_report"] is None
    assert payload["rules_valid"] is False and "too-wide" in text


def test_xml_format_binding_media_normalization(tmp_path):
    from pyxsd import ExtensionPolicy
    from pyxsd.operations_cli import _binding_for

    catalog, _ = _binding_catalog(tmp_path, "media", ("xml",))
    for media in (
        "IMAGE/SVG+XML; charset=utf-8",
        "application/xml",
        "text/xml; charset=utf-8",
        " application/vnd.example+XML ; profile=demo",
    ):
        assert (
            _binding_for(_format_input(media), catalog=catalog, policy=ExtensionPolicy()) == "xml"
        )


def test_xml_format_binding_from_unique_declaration(tmp_path):
    from pyxsd import ExtensionPolicy
    from pyxsd.operations_cli import _binding_for

    catalog, _ = _binding_catalog(tmp_path, "unique", ("xml",))
    assert _binding_for(_format_input(None), catalog=catalog, policy=ExtensionPolicy()) == "xml"


@pytest.mark.parametrize(
    ("media", "representation", "bindings", "fragment"),
    [
        (None, "xdm-document", ("xml", "json"), "multiple extension bindings"),
        ("application/json", "xdm-document", ("xml",), "conflict"),
        ("application/xml", "xdm-document", ("json",), "conflict"),
        ("application/xml", "xdm-map", ("xml",), "representation"),
        ("", "xdm-document", ("xml",), "no supported"),
        ("application/octet-stream", "binary", ("xml",), "no supported"),
        (None, "binary", ("xml",), "representation"),
        (None, "xdm-document", (), "no supported"),
    ],
)
def test_xml_format_binding_ambiguity_and_conflicts(
    tmp_path, media, representation, bindings, fragment
):
    from pyxsd import ExtensionPolicy
    from pyxsd.catalog.errors import CatalogDefinitionError
    from pyxsd.operations_cli import _binding_for

    catalog, keys = _binding_catalog(tmp_path, f"case-{media}-{fragment}", bindings)
    with pytest.raises(CatalogDefinitionError) as raised:
        _binding_for(
            _format_input(media, representation),
            catalog=catalog,
            policy=ExtensionPolicy(),
        )
    assert str(LEXICAL) in str(raised.value) and fragment in str(raised.value)

    if bindings == ("xml", "json"):
        assert (
            _binding_for(
                _format_input("IMAGE/TEST+XML; charset=utf-8"),
                catalog=catalog,
                policy=ExtensionPolicy(),
            )
            == "xml"
        )
        policy = ExtensionPolicy(collections=keys["json"])
        with pytest.raises(CatalogDefinitionError, match="incompatible"):
            _binding_for(_format_input("application/xml"), catalog=catalog, policy=policy)


def test_xml_format_native_media_alias_stays_native(tmp_path):
    from pyxsd import ExtensionPolicy
    from pyxsd.operations_cli import _binding_for

    catalog, _ = _binding_catalog(tmp_path, "native", ("json", "xml"))
    assert (
        _binding_for(
            _format_input("APPLICATION/PROBLEM+JSON; charset=utf-8", "xdm-map"),
            catalog=catalog,
            policy=ExtensionPolicy(),
        )
        == "json"
    )
    undeclared, _ = _binding_catalog(tmp_path, "undeclared", ())
    assert (
        _binding_for(
            _format_input("application/xml"),
            catalog=undeclared,
            policy=ExtensionPolicy(),
        )
        == "xml"
    )


def test_xml_format_loader_rejects_unknown_internal_binding(monkeypatch, tmp_path):
    from pyxsd import ExtensionPolicy, operations_cli
    from pyxsd.catalog.errors import CatalogDefinitionError
    from pyxsd.operations_cli import _load_native_document

    monkeypatch.setattr(operations_cli, "_binding_for", lambda *args, **kwargs: "unknown")
    monkeypatch.setattr(operations_cli, "_extensions_for", lambda *args, **kwargs: (None, "off"))
    path = tmp_path / "input.xml"
    path.write_bytes(b"<drawing/>")
    with pytest.raises(CatalogDefinitionError, match="unsupported reader"):
        _load_native_document(
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(id=LEXICAL),
            ExtensionPolicy(),
            str(path),
        )


def test_xml_format_malformed_input_does_not_fall_back(workspace, capsys):
    _package, _marker, drawing, _native = workspace
    malformed = drawing.with_name("malformed-lexical.xml")
    malformed.write_bytes(b"<drawing>\n")
    for arguments in (
        (
            "operations",
            "describe",
            str(malformed),
            "--target",
            LEXICAL,
            "--installed-catalogs",
            "--select",
            "/drawing",
            *_trust("lexical"),
            "--json",
        ),
        (
            "operations",
            "call",
            str(malformed),
            "--target",
            LEXICAL,
            "--installed-catalogs",
            "--select",
            "/drawing",
            "--operation",
            LEXICAL_VIEW,
            *_trust("lexical"),
            "--json",
        ),
        (
            "validate",
            str(malformed),
            "--target",
            LEXICAL,
            "--installed-catalogs",
            *_trust("lexical"),
            "--json",
        ),
    ):
        status, text, error = _run(capsys, *arguments)
        assert status == 3 and text == ""
        assert "native inspection binding" not in error and "too-wide" not in error
        assert json.loads(error)["error"]["exit_code"] == 3


def test_xml_format_selection_and_policy_errors(workspace, capsys):
    _package, _marker, drawing, _native = workspace
    common = ("--target", LEXICAL, "--installed-catalogs", *_trust("lexical"), "--json")
    status, _, error = _run(
        capsys,
        "operations",
        "describe",
        str(drawing),
        *common,
        "--pointer",
        "/drawing",
    )
    assert status == 2 and "use --select" in json.loads(error)["error"]["message"]

    for selection in ("/missing", "{urn:other}drawing"):
        status, _, _error = _run(
            capsys,
            "operations",
            "call",
            str(drawing),
            *common,
            "--select",
            selection,
            "--operation",
            LEXICAL_VIEW,
        )
        assert status == 2

    namespaced = drawing.with_name("other-namespace.xml")
    namespaced.write_bytes(b'<drawing xmlns="urn:other"><rect width="2"/></drawing>')
    status, _, _error = _run(
        capsys,
        "operations",
        "call",
        str(namespaced),
        *common,
        "--select",
        "/drawing",
        "--operation",
        LEXICAL_VIEW,
    )
    assert status == 2

    status, text, error = _run(
        capsys,
        "validate",
        str(drawing),
        "--target",
        LEXICAL,
        "--installed-catalogs",
        "--operations",
        "off",
        "--extension-validation",
        "off",
        "--json",
    )
    assert status == 0, error
    assert json.loads(text)["base_valid"] is None
    assert json.loads(text)["rules_valid"] is None

    status, _, _error = _run(
        capsys,
        "operations",
        "call",
        str(drawing),
        "--target",
        LEXICAL,
        "--installed-catalogs",
        "--select",
        "/drawing",
        "--operation",
        LEXICAL_VIEW,
        "--operations",
        "off",
        "--json",
    )
    assert status == 2
