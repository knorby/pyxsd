"""Data-only catalog extension collections, inventory TOML, and inspection."""

from __future__ import annotations

import builtins
import hashlib
import importlib
import importlib.metadata
import json
import socket
import sys
import tomllib
from dataclasses import replace
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import NotRequired, TypedDict

import pytest

import pyxsd.catalog as catalog_mod
from pyxsd import Extensions, LexicalValue, operation
from pyxsd._extension_selection import ExtensionSelector
from pyxsd.catalog import (
    Catalog,
    CatalogCompatibilityError,
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    FileCatalogSource,
    ManifestOffer,
    ManifestReader,
)
from pyxsd.extension_policy import ExtensionPolicy
from pyxsd.extension_validation import validation_rule
from pyxsd.operations import ExtensionInventory, OperationParameter, OperationSpec, OperationType
from pyxsd.schemaless.toml_values import encode_toml

FIXTURES = Path(__file__).parent / "fixtures"
NS = "pyxsd.bindings.v1"
BASE_PTR = "/extensions/pyxsd.bindings.v1"
INV_PTR = f"{BASE_PTR}/collections/0/inventory"
DIGEST = "a" * 64


class PointRecord(TypedDict):
    x: float
    label: str | None


class BoxRecord(TypedDict):
    point: PointRecord
    tags: list[str]
    optional: NotRequired[int]


def build_inventory_builder(collection: str = "demo:svg", revision: str = "1") -> Extensions:
    ext = Extensions(collection=collection, revision=revision)

    @ext.for_type("Rect")
    class DirectMixin:
        @operation
        def area(
            self,
            scale: float = 1.0,
            label: str | None = None,
            point: PointRecord | None = None,
            count: int = 2,
        ) -> float:
            """Compute enclosed area.

            Extra documentation line.

            :example: area(scale=2.0)
            :example: area(label="outer")
            """
            return scale

        @operation
        def describe_box(self, items: list[str], pair: tuple[int, str] | None = None) -> BoxRecord:
            """Return a typed record result."""
            return {"point": {"x": 1.0, "label": None}, "tags": list(items)}

        @operation
        def exact(self, amount: Decimal = Decimal("12.50")) -> Decimal:
            """Return an exact decimal."""
            return amount

        @operation
        def raw(self, value: LexicalValue | None = None) -> LexicalValue:
            """Return lexical data."""
            return value

        @property
        def width(self) -> float:
            """Property width descriptor, never evaluated by describe."""
            raise AssertionError("descriptor must not run")

        plain_attr = 3

        @validation_rule("negative-dimensions", requires="lexical")
        def negative_dimensions(self):
            return ()

        @validation_rule("shape-rule")
        def shape_rule(self):
            return ()

    @ext.for_type("Circle")
    class CircleMixin:
        @operation
        def area(self, radius: str = "1") -> str:
            """Circle area with the same local name on another selector."""
            return radius

    @ext.for_occurrence("/svg/rect")
    class ViewMixin:
        @operation
        def area(self, scale: int = 3) -> int:
            """View area on a view receiver."""
            return scale

    @validation_rule("circular-use")
    def circular_use(doc):
        return ()

    ext.for_document(circular_use)
    return ext


def base_records(namespace: str = "demo", extra: str = "") -> str:
    return envelope_toml(namespace=namespace, extra=extra) + "\n" + BASE_TABLES


def envelope_toml(
    namespace: str = "demo",
    extra: str = "",
    *,
    payload: dict | None = None,
    aliases: dict[str, str] | None = None,
    vendor: dict | None = None,
) -> str:
    root: dict = {
        "catalog_version": 1,
        "manifest_id": f"{namespace}/manifest",
        "namespace": namespace,
        "manifest_revision": "1",
    }
    if extra.strip():
        # Only root-level assignment lines are supported here (e.g. required_extensions).
        root.update(tomllib.loads(extra))
    if aliases is not None:
        root["aliases"] = aliases
    if payload is not None:
        root["extensions"] = {NS: payload}
    if vendor is not None:
        extensions = dict(root.get("extensions", {}))
        extensions.update(vendor)
        root["extensions"] = extensions
    return encode_toml(root)


BASE_TABLES = f'''[resources.r]
revision = "1"
path = "schema.xsd"
sha256 = "{DIGEST}"
media_type = "text/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/r@1"

[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/r@1"

[schemas.rng-schema]
revision = "1"
language = "rng"
resource = "resource/r@1"

[schemas.rnc-schema]
revision = "1"
language = "rnc"
resource = "resource/r@1"

[schemas.json-schema]
revision = "1"
language = "json-schema"
resource = "resource/r@1"

[schemas.schematron-schema]
revision = "1"
language = "schematron"
resource = "resource/r@1"

[formats.data]
revision = "1"
representation = "xdm-map"

[profiles.p]
revision = "1"
source_format = "format/data@1"
actions = [
  {{ id = "check", kind = "validate", schema = "schema/s@1" }},
  {{ id = "other-check", kind = "validate", schema = "schema/other@1" }},
  {{ id = "bind-doc", kind = "bind", from = "check", name = "doc" }},
  {{ id = "grp", kind = "group", actions = [{{ id = "inner", kind = "validate", schema = "schema/other@1" }}] }},
  {{ id = "gate", kind = "gate", require = ["check"] }},
]
bindings = ["doc"]

[formulas.f]
revision = "1"
input = "format/data@1"
output = "format/data@1"

[transforms.t]
revision = "1"
input = "format/data@1"
output = "format/data@1"
provider = "provider/p@1"
capability = "convert"

[providers.p]
revision = "1"
kind = "python"
distribution = "demo"
entry_point = "demo:p"
capabilities = ["convert"]
requirements = [{{ kind = "python", distribution = "demo" }}]

[implementations.i]
revision = "1"
formula = "formula/f@1"
steps = ["transform/t@1"]

[requirements.req1]
revision = "1"
layer = "python"
kind = "extra"
requires = {{ distribution = "demo", extra = "x" }}
setup = {{ summary = "Install extra" }}

[requirements.req2]
revision = "1"
layer = "python"
kind = "extra"
requires = {{ distribution = "demo", extra = "y" }}
setup = {{ summary = "Install other extra" }}
'''


class Source:
    def __init__(self, files: dict[str, bytes | str], overrides=()):
        self._files = {
            name: data.encode("utf-8") if isinstance(data, str) else data
            for name, data in files.items()
        }
        self._overrides = tuple(overrides)

    @property
    def overrides(self):
        return self._overrides

    def manifests(self):
        return [ManifestOffer(data=data, source_id=name) for name, data in self._files.items()]


def manifest_text(
    payload: dict | None,
    *,
    namespace: str = "demo",
    extra: str = "",
    aliases: dict[str, str] | None = None,
) -> str:
    return (
        envelope_toml(namespace=namespace, extra=extra, payload=payload, aliases=aliases)
        + "\n"
        + BASE_TABLES
    )


def load_with_ns(
    tmp_path: Path,
    payload: dict | None,
    *,
    extra: str = "",
    aliases: dict[str, str] | None = None,
    other_files: dict[str, str] | None = None,
    overrides=(),
    supported_extensions=None,
):
    files: dict[str, bytes | str] = {
        "one.toml": manifest_text(payload, extra=extra, aliases=aliases)
    }
    if other_files:
        files.update(other_files)
    kwargs = {} if supported_extensions is None else {"supported_extensions": supported_extensions}
    return Catalog.load([Source(files, overrides=overrides)], **kwargs)


def collection_entry(**overrides) -> dict:
    entry = {
        "name": "svg",
        "revision": "1",
        "target": "schema/s@1",
        "binding": "xsd",
        "supplier": "demo-dist",
        "implementation_revision": "1.2",
        "inventory": {"operations": []},
    }
    entry.update(overrides)
    return entry


def test_discovery_ids_follow_selected_collection_order_and_match_runtime(tmp_path):
    from pyxsd import Schema
    from pyxsd.operation_service import call_operation, describe_operations

    def registry(name, element, number):
        ext = Extensions(collection=f"demo:{name}", revision="1")

        @ext.for_occurrence(f"/svg/{element}")
        class Shape:
            @operation
            def area(self) -> int:
                return number

        return ext

    alpha = registry("a", "rect", 99)
    first = registry("z", "rect", 12)
    second = registry("b", "circle", 7)
    entries = [
        collection_entry(name=name, inventory=tomllib.loads(ext.describe().to_manifest()))
        for name, ext in (("a", alpha), ("b", second), ("z", first))
    ]
    catalog = load_with_ns(tmp_path, {"collections": entries})
    operation_ids = (
        "demo:z@1#operation:view:area",
        "demo:b@1#operation:view:area",
    )
    policy = ExtensionPolicy(
        operations="selected", collections=("demo:z@1", "demo:b@1"), operation_ids=operation_ids
    )
    inventory = describe_operations(
        catalog.methods_for("catalog:demo/schema/s@1", extension_policy=policy)
    )
    assert tuple(op.operation_id for op in inventory.operations) == operation_ids
    claims = {claim.collection: claim for claim in inventory.claims}
    assert not claims["demo:a@1"].selected
    assert [
        claims[inventory.selector_collections[op.registration]].collection
        for op in inventory.operations
    ] == ["demo:z@1", "demo:b@1"]
    for operation_spec in inventory.operations:
        assert claims[inventory.selector_collections[operation_spec.registration]].selected

    trusted = Extensions()
    trusted.include(first)
    trusted.include(second)
    doc = Schema.compile(
        StringIO("""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
          <xs:element name="svg"><xs:complexType><xs:sequence>
            <xs:element name="rect"><xs:complexType/></xs:element>
            <xs:element name="circle"><xs:complexType/></xs:element>
          </xs:sequence></xs:complexType></xs:element>
        </xs:schema>"""),
        extensions=trusted,
        extension_policy=policy,
    ).parse(StringIO("<svg><rect/><circle/></svg>"))
    for spec, expected in zip(inventory.operations, (12, 7), strict=True):
        result = call_operation(doc, spec.operation_id, {}, selection=spec.selector.arguments[0])
        assert result.items[0].value == expected


def fail_manifest(tmp_path: Path, payload: dict, pointer: str, match: str | None = None) -> None:
    text = manifest_text(payload)
    with pytest.raises(CatalogDefinitionError) as caught:
        ManifestReader.read(text.encode("utf-8"), source_id="bad.toml")
    assert caught.value.pointer == pointer, caught.value.message
    if match is not None:
        assert match in caught.value.message


def fail_catalog(tmp_path: Path, payload: dict, pointer: str, match: str | None = None) -> None:
    text = manifest_text(payload)
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([Source({"bad.toml": text})])
    assert caught.value.pointer == pointer, caught.value.message
    if match is not None:
        assert match in caught.value.message


# ---------------------------------------------------------------------------
# Round-trip and deterministic TOML fragment


def test_inventory_round_trip_with_defaults_nulls_examples_rules_and_typed_results(tmp_path):
    generated = build_inventory_builder().describe()
    area_specs = [op for op in generated.operations if op.name == "area"]
    assert len(area_specs) == 3
    assert {op.selector.receiver for op in area_specs} == {"direct", "view"}
    assert set(generated.prerequisites) == {"lexical", "typed"}
    assert len(generated.rules) == 3

    fragment = generated.to_manifest()
    assert isinstance(fragment, str)
    decoded = tomllib.loads(fragment)
    assert decoded

    payload = {
        "collections": [
            collection_entry(
                name="svg",
                revision="1",
                inventory=decoded,
                entry_point="svg",
                requirements=["requirement/req2@1", "requirement/req1@1"],
            )
        ],
        "defaults": [{"target": "schema/s@1", "keys": ["demo:svg@1"]}],
    }
    catalog = load_with_ns(tmp_path, payload)
    inspected = catalog.methods_for("catalog:demo/schema/s@1")
    assert inspected == generated
    assert inspected.to_manifest() == fragment
    assert [rule.qualified_id for rule in inspected.rules] == [
        f"demo:svg@1#{rule.local_id}" for rule in generated.rules
    ]

    assert not isinstance(inspected, Extensions)
    assert len(inspected.claims) == 1
    claim = inspected.claims[0]
    assert claim.collection == "demo:svg@1"
    assert claim.default is True and claim.selected is True
    assert claim.status == "selected"
    assert claim.operations_enabled and claim.validation_enabled
    assert claim.reason
    assert tuple(str(req) for req in claim.requirements) == (
        "catalog:demo/requirement/req2@1",
        "catalog:demo/requirement/req1@1",
    )
    assert claim.source_id == "one.toml"
    assert claim.target == CatalogId.parse("catalog:demo/schema/s@1")
    assert claim.binding == "xsd"
    assert claim.supplier == "demo-dist"
    assert claim.implementation_revision == "1.2"


def test_default_json_with_nested_nulls_and_type_keys_round_trips(tmp_path):
    selector = ExtensionSelector("for_type", ("T", None), False, "direct")
    tricky_default = {
        "type": "null",
        "inner": [None, {"k": None}],
        "nested": {"type": "value", "extra": 1},
    }
    spec = OperationSpec(
        name="d",
        declaration="m.d",
        registration=0,
        selector=selector,
        documentation="",
        examples=(),
        parameters=(
            OperationParameter("cfg", OperationType("record"), json_dumps(tricky_default)),
            OperationParameter(
                "lst",
                OperationType("list", items=(OperationType("lexical"),)),
                json_dumps([None, "a"]),
            ),
        ),
        result=OperationType("null"),
    )
    inv = ExtensionInventory((), (spec,), (selector,))
    frag = inv.to_manifest()
    decoded = tomllib.loads(frag)
    payload = {"collections": [collection_entry(inventory=decoded)]}
    cat = load_with_ns(tmp_path, payload)
    out = cat.methods_for("catalog:demo/schema/s@1")
    assert json.loads(out.operations[0].parameters[0].default_json) == tricky_default
    assert out.operations[0].parameters[1].default_json == json_dumps([None, "a"])
    assert out.to_manifest() == frag


def json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def test_nonfinite_default_json_rejected_by_to_manifest():
    generated = build_inventory_builder().describe()
    bad = replace(
        generated.operations[0],
        parameters=(replace(generated.operations[0].parameters[0], default_json="NaN"),),
    )
    inv = ExtensionInventory((), (bad,), generated.selectors)
    with pytest.raises(ValueError):
        inv.to_manifest()
    bad_inf = replace(
        generated.operations[0],
        parameters=(replace(generated.operations[0].parameters[0], default_json="Infinity"),),
    )
    with pytest.raises(ValueError):
        ExtensionInventory((), (bad_inf,), generated.selectors).to_manifest()


def test_to_manifest_round_trips_required_selector_flag(tmp_path):
    selector = ExtensionSelector("for_type", ("RequiredT",), True, "view")
    spec = OperationSpec(
        name="r",
        declaration="m.r",
        registration=0,
        selector=selector,
        documentation="",
        examples=(),
        parameters=(),
        result=OperationType("bool"),
    )
    inv = ExtensionInventory((), (spec,), (selector,))
    payload = {"collections": [collection_entry(inventory=tomllib.loads(inv.to_manifest()))]}
    cat = load_with_ns(tmp_path, payload)
    out = cat.methods_for("catalog:demo/schema/s@1")
    assert out == inv
    assert out.selectors[0].required is True


def test_policy_collections_normalize_to_duplicate_rejected(tmp_path):
    fail_catalog(
        tmp_path,
        {
            "collections": [collection_entry(name="c1")],
            "selections": [
                {
                    "owner": "profile/p@1",
                    "action": "check",
                    "policy": {"collections": ["c1@1", "demo:c1@1"]},
                }
            ],
        },
        f"{BASE_PTR}/selections/0/policy/collections",
        "duplicate",
    )


def test_to_manifest_deterministic_and_empty_fragment():
    ext = build_inventory_builder()
    first = ext.describe().to_manifest()
    assert first == ext.describe().to_manifest()
    assert first.endswith("\n")
    blank = ExtensionInventory((), (), ())
    assert blank.to_manifest() == ""
    assert tomllib.loads(blank.to_manifest()) == {}


def test_to_manifest_stable_across_hash_seeds():
    import os
    import subprocess

    code = (
        "from tests.catalog.test_extension_inventory import build_inventory_builder;"
        "print(build_inventory_builder().describe().to_manifest())"
    )
    outputs = []
    for seed in ("0", "12345"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        run = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(run.stdout)
    assert outputs[0] == outputs[1]


def test_inventory_fragment_composed_in_standard_toml_table_syntax(tmp_path):
    generated = build_inventory_builder("pyxsd.official:svg", "1").describe()
    fragment = generated.to_manifest()
    text = (
        base_records(namespace="pyxsd.official")
        + '\n[extensions."pyxsd.bindings.v1"]\n'
        + '[[extensions."pyxsd.bindings.v1".collections]]\n'
        + 'name = "svg"\nrevision = "1"\ntarget = "schema/s@1"\nbinding = "xsd"\n'
        + 'supplier = "pyxsd-catalog"\nimplementation_revision = "0.1.0"\n'
        + '\n[extensions."pyxsd.bindings.v1".collections.inventory]\n'
        + fragment
    )
    (tmp_path / "svg.toml").write_text(text, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(tmp_path)])
    result = catalog.methods_for("catalog:pyxsd.official/schema/s@1")
    assert result == generated
    assert result.to_manifest() == fragment


def test_handwritten_toml_null_default_and_tagged_null_arguments(tmp_path):
    raw = (
        base_records()
        + f'''
[extensions."{NS}"]
[[extensions."{NS}".collections]]
name = "svg"
revision = "1"
target = "schema/s@1"
binding = "xsd"
supplier = "d"
implementation_revision = "1"
[extensions."{NS}".collections.inventory]
selectors = [{{ kind = "for_namespace", arguments = [{{ type = "null" }}], receiver = "view", required = true }}]
[[extensions."{NS}".collections.inventory.operations]]
name = "f"
declaration = "m.f"
registration = 0
result = {{ kind = "int", nullable = false }}
[[extensions."{NS}".collections.inventory.operations]]
name = "g"
declaration = "m.g"
registration = 0
result = {{ kind = "int" }}
parameters = [
  {{ name = "req", contract = {{ kind = "str" }} }},
  {{ name = "nul", contract = {{ kind = "str", nullable = true }}, default = {{ type = "null" }} }},
  {{ name = "val", contract = {{ kind = "int" }}, default = 5 }},
]
'''
    )
    (tmp_path / "m.toml").write_text(raw, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(tmp_path)])
    inv = catalog.methods_for("catalog:demo/schema/s@1")
    assert len(inv.selectors) == 1
    sel = inv.selectors[0]
    assert sel.kind == "for_namespace"
    assert sel.arguments == (None,)
    assert sel.receiver == "view"
    assert sel.required is True
    params = inv.operations[1].parameters
    assert params[0].default_json is None and params[0].required
    assert params[1].default_json == "null" and not params[1].required
    assert params[2].default_json == "5"
    assert inv.operations[0].result.nullable is False


# ---------------------------------------------------------------------------
# Namespace-once parsing, optional namespaces, required_extensions, v1/v2 behavior


def test_namespace_parsed_once_per_manifest_not_per_record(monkeypatch):
    calls = []
    from pyxsd.catalog import manifest as manifest_module

    real = manifest_module.parse_bindings_namespace

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(manifest_module, "parse_bindings_namespace", counting)
    payload = {
        "collections": [
            collection_entry(name="a"),
            collection_entry(name="b"),
            collection_entry(name="c"),
        ]
    }
    manifest = ManifestReader.read(
        manifest_text(payload).encode("utf-8"),
        source_id="once.toml",
    )
    assert len(manifest.records) > 5
    assert len(calls) == 1
    assert manifest.extension_bindings is not None
    for record in manifest.records.values():
        assert NS in record.extension_data


def test_unaware_reader_rejects_required_namespace_and_ignores_optional_namespace(tmp_path):
    payload = {"collections": [collection_entry()]}
    text = manifest_text(payload, extra=f'required_extensions = ["{NS}"]\n')
    raw = text.encode("utf-8")
    manifest = ManifestReader.read(raw, source_id="req.toml")
    assert manifest.required_extensions == (NS,)
    assert manifest.extension_bindings is not None

    with pytest.raises(CatalogCompatibilityError) as caught:
        ManifestReader.read(raw, source_id="req.toml", supported_extensions=())
    assert NS in str(caught.value)
    assert "/required_extensions/0" in str(caught.value)
    with pytest.raises(CatalogCompatibilityError, match=r"pyxsd\.bindings\.v1"):
        Catalog.load([Source({"req.toml": raw})], supported_extensions=())

    weird = {
        "collections": [{"totally_unknown": {"nested": [1, 2]}}],
        "vendor_custom": {"flag": True},
    }
    vendor_data = {"keep": [1, {"deep": "yes"}], "unicode": "café"}
    optional_text = (
        envelope_toml(payload=weird, vendor={"vendor.other": vendor_data}) + "\n" + BASE_TABLES
    )
    old_view = ManifestReader.read(
        optional_text.encode("utf-8"), source_id="opt.toml", supported_extensions=()
    )
    assert old_view.extension_bindings is None
    vendor_ns = old_view.extension_data["vendor.other"]
    assert vendor_ns["unicode"] == "café"
    assert vendor_ns["keep"][0] == 1
    assert vendor_ns["keep"][1]["deep"] == "yes"
    assert NS in old_view.extension_data
    assert "vendor_custom" in old_view.extension_data[NS]

    old_catalog = Catalog.load([Source({"opt.toml": optional_text})], supported_extensions=())
    assert dict(old_catalog.extension_index.collections) == {}
    old_methods = old_catalog.methods_for("catalog:demo/schema/s@1")
    assert old_methods.operations == () and old_methods.claims == ()

    with pytest.raises(CatalogDefinitionError) as bad:
        ManifestReader.read(optional_text.encode("utf-8"), source_id="opt.toml")
    assert bad.value.pointer == f"{BASE_PTR}/vendor_custom"

    valid_opt = manifest_text(payload).encode("utf-8")
    cat = Catalog.load([Source({"v.toml": valid_opt})], supported_extensions=())
    assert cat.extension_index.collections == {}
    assert NS in cat.get("catalog:demo/schema/s@1").extension_data


def test_required_namespace_without_table_and_reader_without_namespace_requirement():
    manifest = ManifestReader.read(
        base_records(extra=f'required_extensions = ["{NS}"]\n').encode("utf-8"),
        source_id="bare-req.toml",
    )
    assert manifest.extension_bindings is None


def test_old_v1_v2_fixtures_unchanged():
    complete = (FIXTURES / "complete.toml").read_bytes()
    m1 = ManifestReader.read(
        complete, source_id="complete.toml", supported_extensions=["vendor.required"]
    )
    m2 = ManifestReader.read(
        complete, source_id="complete.toml", supported_extensions=["vendor.required"]
    )
    assert m1.extension_data == m2.extension_data and m1.extension_bindings is None
    assert m1.extension_data["vendor.optional"]

    formulas_dir = FIXTURES / "formulas"
    c1 = Catalog.load([FileCatalogSource(formulas_dir)])
    c2 = Catalog.load([FileCatalogSource(formulas_dir)])
    assert tuple(map(str, c1.records)) == tuple(map(str, c2.records))
    assert c1.extension_index.collections == {}


# ---------------------------------------------------------------------------
# Inspection never imports or calls factories, transports, or provider probes


def test_inspection_never_imports(monkeypatch, tmp_path):
    generated = build_inventory_builder().describe()
    payload = {
        "collections": [
            collection_entry(
                inventory=tomllib.loads(generated.to_manifest()),
                supplier="sentinel-extension-dist",
                entry_point="sentinel_factory",
            )
        ],
        "defaults": [{"target": "schema/s@1", "keys": ["demo:svg@1"]}],
        "selections": [
            {
                "owner": "profile/p@1",
                "action": "check",
                "policy": {
                    "collections": ["demo:svg@1"],
                    "operations": "selected",
                    "operation_ids": ["area"],
                },
            }
        ],
    }
    path = tmp_path / "extensions.toml"
    path.write_text(manifest_text(payload), encoding="utf-8")

    counters = {
        "factory": 0,
        "transport": 0,
        "probe": 0,
        "supplier_import": 0,
        "entry_load": 0,
    }

    def sentinel_factory(*args, **kwargs):
        counters["factory"] += 1
        raise AssertionError("extension factory must not be called")

    class SentinelTransport:
        def __getattr__(self, name):
            def call(*args, **kwargs):
                counters["transport"] += 1
                raise AssertionError(f"transport.{name} must not be called")

            return call

    transport = SentinelTransport()
    from pyxsd.providers.registry import ProviderRegistry

    def sentinel_probe(*args, **kwargs):
        counters["probe"] += 1
        raise AssertionError("provider probe must not run")

    monkeypatch.setattr(ProviderRegistry, "probe", sentinel_probe)
    monkeypatch.setattr(ProviderRegistry, "_probe", sentinel_probe)

    def no_network(*args, **kwargs):
        # Route any ambient network/transport attempt into the sentinel instance.
        transport.connect()

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "socket", no_network)

    class SentinelEntryPoint:
        name = "sentinel_factory"
        group = "pyxsd.bindings"
        value = "sentinel_extension_supplier:factory"
        dist = type("_Dist", (), {"name": "sentinel-extension-dist", "version": "0"})()

        def load(self):
            # The factory callable is genuinely reachable from a loaded entry point.
            counters["entry_load"] += 1
            return sentinel_factory

    bindings_ep = SentinelEntryPoint()
    queried_groups: list[str | None] = []

    def fake_entry_points(*, group=None):
        queried_groups.append(group)
        if group in (None, "pyxsd.bindings"):
            return [bindings_ep]
        return []

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)

    real_import_module = importlib.import_module

    def guarded_import_module(name, package=None):
        if name.split(".")[0] in ("sentinel_extension_supplier", "pyxsd_catalog_sentinel"):
            counters["supplier_import"] += 1
            raise AssertionError(f"supplier module imported via import_module: {name}")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", guarded_import_module)

    real_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        root = name.split(".")[0]
        if root in ("sentinel_extension_supplier", "pyxsd_catalog_sentinel"):
            counters["supplier_import"] += 1
            raise AssertionError(f"supplier module imported: {name}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded_import)

    # Run installed discovery (installed=True) with a group-scoped catalog enumerator
    # backed by importlib.metadata.entry_points, which also holds the sentinel
    # pyxsd.bindings entry point.
    catalog = Catalog.discover(
        [FileCatalogSource(path)],
        installed=True,
        entry_points=lambda: importlib.metadata.entry_points(group="pyxsd.catalog"),
    )
    assert queried_groups == ["pyxsd.catalog"]

    for target in ("catalog:demo/schema/s@1", "catalog:demo/schema/other@1"):
        catalog.get(target)
        catalog.resolve(target)
        catalog.methods_for(target)
        catalog.methods_for(
            target,
            extension_policy=ExtensionPolicy(operations="selected", operation_ids=["area"]),
        )
        catalog.methods_for(target, extension_policy=ExtensionPolicy("off", "off"))
        catalog.methods_for(target, extension_policy="off")
    assert catalog.methods_for("catalog:demo/schema/s@1").operations
    catalog.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(collections=("demo:svg@1",), operations="selected"),
    )

    assert "pyxsd.bindings" not in queried_groups
    assert counters == {
        "factory": 0,
        "transport": 0,
        "probe": 0,
        "supplier_import": 0,
        "entry_load": 0,
    }
    assert "sentinel_extension_supplier" not in sys.modules


# ---------------------------------------------------------------------------
# methods_for behavior, policy filtering, member disambiguation


def test_methods_for_claims_availability_and_policy_controls(tmp_path):
    generated = build_inventory_builder("demo:svg", "1").describe()
    inv_dict = tomllib.loads(generated.to_manifest())
    c1 = collection_entry(name="svg", inventory=inv_dict)
    c2 = collection_entry(name="extra", inventory=inv_dict)
    payload = {
        "collections": [c2, c1],
        "defaults": [{"target": "schema/s@1", "keys": ["demo:svg@1"]}],
    }
    cat = load_with_ns(tmp_path, payload)
    default_view = cat.methods_for("catalog:demo/schema/s@1")
    assert {c.collection for c in default_view.claims} == {"demo:extra@1", "demo:svg@1"}
    default_claims = {c.collection: c for c in default_view.claims}
    assert default_claims["demo:svg@1"].selected is True
    assert default_claims["demo:extra@1"].selected is False
    assert default_claims["demo:extra@1"].status == "unselected"
    assert all(op.registration < len(default_view.selectors) for op in default_view.operations)
    assert all(member.registration < len(default_view.selectors) for member in default_view.members)
    assert default_view == generated

    explicit = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(collections=("demo:extra@1",)),
    )
    by_name = {c.collection: c for c in explicit.claims}
    assert by_name["demo:extra@1"].selected and not by_name["demo:extra@1"].default
    assert by_name["demo:svg@1"].selected is False
    assert explicit.operations

    explicit_miss = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(collections=("demo:missing@1",)),
    )
    assert explicit_miss.operations == () and all(not c.selected for c in explicit_miss.claims)

    no_ops = cat.methods_for(
        "catalog:demo/schema/s@1", extension_policy=ExtensionPolicy(operations="off")
    )
    assert no_ops.operations == () and no_ops.rules != ()
    assert no_ops.claims and all(not c.operations_enabled for c in no_ops.claims)
    no_rules = cat.methods_for(
        "catalog:demo/schema/s@1", extension_policy=ExtensionPolicy(extension_validation="off")
    )
    assert no_rules.rules == () and no_rules.prerequisites == () and no_rules.operations != ()
    off = cat.methods_for("catalog:demo/schema/s@1", extension_policy="off")
    assert off.operations == () and off.rules == () and off.members != ()
    # Selected policy: only operation_ids survive.
    selected = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(operations="selected", operation_ids=("area",)),
    )
    assert {op.name for op in selected.operations} == {"area"}
    # Auto with operation_ids and exclude on a bare name.
    auto_inc = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(
            operations="auto", operation_ids=("describe_box",), exclude=("area",)
        ),
    )
    names = {op.name for op in auto_inc.operations}
    assert "describe_box" in names and "area" not in names

    excl_cat = cat.methods_for(
        "catalog:demo/schema/s@1", extension_policy=ExtensionPolicy(exclude=("demo:svg@1",))
    )
    claim_map = {c.collection: c for c in excl_cat.claims}
    assert claim_map["demo:svg@1"].status == "excluded" and not claim_map["demo:svg@1"].selected
    assert excl_cat.operations == () and excl_cat.rules == ()

    other = cat.methods_for("catalog:demo/schema/other@1")
    assert other.operations == () and other.claims == ()


def test_methods_for_member_disambiguation_by_kind_and_receiver(tmp_path):
    ext = Extensions(collection="demo:svg", revision="1")

    @ext.for_type("A")
    class DirectOp:
        @operation
        def area(self) -> int:
            return 1

    @ext.for_occurrence("/svg/a")
    class ViewOp:
        @operation
        def area(self) -> int:
            return 2

    @ext.for_type("A")
    class DirectRule:
        @validation_rule("area")
        def check_rule(self):
            return ()

    @ext.for_occurrence("/svg/a")
    class ViewRule:
        @validation_rule("area-view")
        def view_rule(self):
            return ()

    @validation_rule("area-doc")
    def doc_rule(doc):
        return ()

    ext.for_document(doc_rule)

    generated = ext.describe()
    c = collection_entry(inventory=tomllib.loads(generated.to_manifest()))
    cat = load_with_ns(
        tmp_path,
        {"collections": [c], "defaults": [{"target": "schema/s@1", "keys": ["demo:svg@1"]}]},
    )

    base = cat.methods_for("catalog:demo/schema/s@1")
    assert len(base.operations) == 2 and len(base.rules) == 3

    v1 = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(exclude=("operation:view:area",)),
    )
    assert len(v1.operations) == 1 and v1.operations[0].selector.receiver == "direct"
    assert len(v1.rules) == 3

    v2 = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(exclude=("demo:svg@1#rule:direct:area",)),
    )
    assert len(v2.rules) == 2

    v3 = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(exclude=("demo:svg@1#rule:document:area-doc",)),
    )
    assert sum(1 for r in v3.rules if r.local_id == "area-doc") == 0
    assert len(v3.rules) == 2

    v4 = cat.methods_for(
        "catalog:demo/schema/s@1", extension_policy=ExtensionPolicy(exclude=("demo:svg@1#area",))
    )
    assert v4.operations == ()
    assert {r.local_id for r in v4.rules} == {"area-doc", "area-view"}

    v5 = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(
            operations="selected",
            operation_ids=("demo:svg@1#operation:view:area",),
            exclude=("method:view:nonexistent",),
        ),
    )
    assert len(v5.operations) == 1 and v5.operations[0].selector.receiver == "view"

    # Non-operation member excluded by kind and receiver.
    ext2 = Extensions(collection="demo:svg", revision="1")

    @ext2.for_type("A")
    class WithProp:
        @property
        def size(self) -> int:
            return 4

        @operation
        def area(self) -> int:
            return 1

    cat2 = load_with_ns(
        tmp_path,
        {
            "collections": [
                collection_entry(inventory=tomllib.loads(ext2.describe().to_manifest()))
            ],
            "defaults": [{"target": "schema/s@1", "keys": ["demo:svg@1"]}],
        },
    )
    assert any(m.name == "size" for m in cat2.methods_for("catalog:demo/schema/s@1").members)
    v6 = cat2.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(exclude=("property:direct:size",)),
    )
    assert all(m.name != "size" for m in v6.members)


def test_methods_for_ref_forms_and_errors(tmp_path):
    cat = load_with_ns(
        tmp_path,
        {"collections": [collection_entry()]},
        aliases={"schema/legacy": "schema/s@1"},
    )
    a = cat.methods_for("catalog:demo/schema/s@1")
    b = cat.methods_for(CatalogId.parse("catalog:demo/schema/s@1"))
    c = cat.methods_for("catalog:demo/schema/legacy")
    assert a == b == c and len(a.claims) == 1

    from pyxsd.catalog import CatalogRef

    assert cat.methods_for(CatalogRef.parse("catalog:demo/schema/s@1")) == a
    with pytest.raises(CatalogIdentityError):
        cat.methods_for("schema/s@1")
    with pytest.raises(KeyError):
        cat.methods_for("catalog:demo/schema/missing@1")
    with pytest.raises(TypeError):
        cat.methods_for(123)
    with pytest.raises(CatalogDefinitionError, match="schema or format"):
        cat.methods_for("catalog:demo/profile/p@1")
    with pytest.raises(TypeError, match="extension_policy"):
        cat.methods_for("catalog:demo/schema/s@1", extension_policy=123)
    with pytest.raises(TypeError, match="extension_policy"):
        cat.methods_for("catalog:demo/schema/s@1", extension_policy="bad")


# ---------------------------------------------------------------------------
# Target kinds, language/binding compatibility, selector compatibility


def test_collection_target_kind_and_language_matrix(tmp_path):
    for binding in ("json", "toml", "yaml", "xml"):
        cat = load_with_ns(
            tmp_path, {"collections": [collection_entry(target="format/data@1", binding=binding)]}
        )
        assert cat.extension_index.collections["demo:svg@1"].target == CatalogId.parse(
            "catalog:demo/format/data@1"
        )
    for bad_binding in ("xsd", "rng"):
        with pytest.raises(CatalogDefinitionError) as caught:
            load_with_ns(
                tmp_path,
                {"collections": [collection_entry(target="format/data@1", binding=bad_binding)]},
            )
        assert caught.value.pointer == f"{BASE_PTR}/collections/0/binding"

    schema_matrix = {
        "s": (("xsd", "xml"), ("rng", "json", "toml", "yaml")),
        "rng-schema": (("rng", "xml"), ("xsd", "json", "toml")),
        "rnc-schema": (("rng",), ("json",)),
        "json-schema": (("json",), ("xsd", "rng", "toml", "yaml")),
        "schematron-schema": ((), ("xsd", "rng", "xml", "json", "toml", "yaml")),
    }
    for name, (good, bad) in schema_matrix.items():
        for binding in good:
            cat = load_with_ns(
                tmp_path,
                {
                    "collections": [
                        collection_entry(
                            name=f"c-{binding}-{name}",
                            target=f"schema/{name}@1",
                            binding=binding,
                        )
                    ]
                },
            )
            assert len(cat.extension_index.collections) == 1
        for binding in bad:
            with pytest.raises(CatalogDefinitionError) as caught:
                load_with_ns(
                    tmp_path,
                    {
                        "collections": [
                            collection_entry(
                                name=f"c-bad-{binding}", target=f"schema/{name}@1", binding=binding
                            )
                        ]
                    },
                )
            assert caught.value.pointer == f"{BASE_PTR}/collections/0/binding"

    with pytest.raises(CatalogDefinitionError) as caught:
        load_with_ns(tmp_path, {"collections": [collection_entry(binding="bogus-binding")]})
    assert caught.value.pointer == f"{BASE_PTR}/collections/0/binding"

    for bad_target in ("resource/r@1", "profile/p@1", "requirement/req1@1"):
        with pytest.raises(CatalogDefinitionError) as caught:
            load_with_ns(tmp_path, {"collections": [collection_entry(target=bad_target)]})
        assert caught.value.pointer == f"{BASE_PTR}/collections/0/target"


def test_collection_selector_binding_compatibility(tmp_path):
    ext = Extensions(collection="demo:svg", revision="1")

    @ext.for_element("{urn:x}e")
    class RngOnly:
        @operation
        def hello(self) -> str:
            return "x"

    inv = tomllib.loads(ext.describe().to_manifest())
    with pytest.raises(CatalogDefinitionError) as caught:
        load_with_ns(tmp_path, {"collections": [collection_entry(binding="xsd", inventory=inv)]})
    assert caught.value.pointer.endswith("/inventory/selectors/0/kind")
    # Note: binding="xml" with schema target s (xsd language) is allowed and for_element supports xml.
    cat = load_with_ns(tmp_path, {"collections": [collection_entry(binding="xml", inventory=inv)]})
    assert len(cat.methods_for("catalog:demo/schema/s@1").operations) == 1


# ---------------------------------------------------------------------------
# Relative references, requirements, ownership, effective overrides


def test_relative_and_alias_references_and_requirements_order(tmp_path):
    payload = {
        "collections": [
            collection_entry(
                name="svg",
                target="schema/legacy",
                requirements=["requirement/req2@1", "requirement/req1", "requirement/req1@1"],
            )
        ],
        "defaults": [{"target": "schema/legacy", "keys": ["svg@1"]}],
    }
    cat = load_with_ns(
        tmp_path,
        payload,
        aliases={"schema/legacy": "schema/s@1", "requirement/req1": "requirement/req1@1"},
    )
    col = cat.extension_index.collections["demo:svg@1"]
    assert str(col.target) == "catalog:demo/schema/s@1"
    assert [str(r) for r in col.requirements] == [
        "catalog:demo/requirement/req2@1",
        "catalog:demo/requirement/req1@1",
        "catalog:demo/requirement/req1@1",
    ]
    assert cat.extension_index.defaults[0].keys == ("demo:svg@1",)

    for req_ref in ("requirement/missing@1", "schema/s@1", "requirement/noalias"):
        with pytest.raises(CatalogDefinitionError) as caught:
            load_with_ns(tmp_path, {"collections": [collection_entry(requirements=[req_ref])]})
        assert caught.value.pointer == f"{BASE_PTR}/collections/0/requirements/0"

    with pytest.raises(CatalogDefinitionError) as caught:
        load_with_ns(tmp_path, {"collections": [collection_entry(target="schema/no-alias")]})
    assert caught.value.pointer == f"{BASE_PTR}/collections/0/target"

    with pytest.raises(CatalogDefinitionError) as caught:
        load_with_ns(tmp_path, {"collections": [collection_entry(target="not a ref")]})
    assert caught.value.pointer == f"{BASE_PTR}/collections/0/target"
    with pytest.raises(CatalogDefinitionError) as caught:
        load_with_ns(tmp_path, {"collections": [collection_entry(requirements=["bad ref"])]})
    assert caught.value.pointer == f"{BASE_PTR}/collections/0/requirements/0"

    # Configured settings alias pointing to a missing record fails cleanly at pointer.
    from pyxsd.catalog import CatalogSettings

    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load(
            [
                Source(
                    {
                        "c.toml": manifest_text(
                            {"collections": [collection_entry(target="schema/cfg")]}
                        )
                    }
                )
            ],
            settings=CatalogSettings(
                aliases={"catalog:demo/schema/cfg": "catalog:demo/schema/absent@1"}
            ),
        )
    assert caught.value.pointer == f"{BASE_PTR}/collections/0/target"


def test_cross_namespace_collection_allowed_but_default_ownership_enforced(tmp_path):
    third_ns = "vendor.third"
    third_payload = {
        "collections": [collection_entry(target="catalog:demo/schema/s@1", binding="xsd")]
    }
    cat = load_with_ns(
        tmp_path,
        {},
        other_files={
            "third.toml": manifest_text(third_payload, namespace=third_ns),
        },
    )
    col = cat.extension_index.collections[f"{third_ns}:svg@1"]
    assert col.target == CatalogId.parse("catalog:demo/schema/s@1")
    # Cross-file same-namespace reference (does not itself define schema/s@1) is allowed too.
    same_ns_ref_only = {"defaults": [{"target": "schema/s@1", "keys": ["demo:okcol@1"]}]}
    header_only = (
        'catalog_version = 1\nmanifest_id = "demo/two"\n'
        'namespace = "demo"\nmanifest_revision = "9"\n'
        + encode_toml({"extensions": {NS: same_ns_ref_only}})
    )
    ok_cross_file = load_with_ns(
        tmp_path,
        {"collections": [collection_entry(name="okcol")]},
        other_files={"two.toml": header_only},
    )
    assert len(ok_cross_file.extension_index.defaults) == 1

    third_bad_default = {
        "collections": [collection_entry(target="catalog:demo/schema/s@1")],
        "defaults": [{"target": "catalog:demo/schema/s@1", "keys": [f"{third_ns}:svg@1"]}],
    }
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load(
            [
                Source({"one.toml": manifest_text({"collections": [collection_entry()]})}),
                Source({"third.toml": manifest_text(third_bad_default, namespace=third_ns)}),
            ]
        )
    assert caught.value.pointer == f"{BASE_PTR}/defaults/0/target"

    third_bad_owner = {
        "selections": [{"owner": "catalog:demo/profile/p@1", "action": "check", "policy": {}}]
    }
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load(
            [
                Source({"one.toml": manifest_text({})}),
                Source({"third.toml": manifest_text(third_bad_owner, namespace=third_ns)}),
            ]
        )
    assert caught.value.pointer == f"{BASE_PTR}/selections/0/owner"


def test_effective_overrides_on_targets_and_selection_owners(tmp_path):
    # Source B overrides schema/s@1 and profile/p@1 in namespace demo.
    def override_manifest_text():
        header = envelope_toml(
            payload={
                "defaults": [{"target": "schema/s@1", "keys": []}],
                "selections": [{"owner": "profile/p@1", "action": "check", "policy": {}}],
            }
        )
        tables = (
            '[schemas.s]\nrevision = "1"\nlanguage = "xsd"\nresource = "resource/r@1"\n'
            '[profiles.p]\nrevision = "1"\nsource_format = "format/data@1"\n'
            'actions = [{ id = "check", kind = "validate", schema = "schema/s@1" }]\n'
        )
        return header + "\n" + tables

    overrides = ("catalog:demo/schema/s@1", "catalog:demo/profile/p@1")

    # Original manifest declares defaults/selections on records shadowed by override.
    losing_payload = {
        "defaults": [{"target": "schema/s@1", "keys": []}],
        "selections": [{"owner": "profile/p@1", "action": "check", "policy": {}}],
    }
    losing_text = manifest_text(losing_payload)
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load(
            [
                Source({"a.toml": losing_text}),
                Source({"b.toml": override_manifest_text()}, overrides=overrides),
            ]
        )
    assert caught.value.pointer in (
        f"{BASE_PTR}/defaults/0/target",
        f"{BASE_PTR}/selections/0/owner",
    )

    # Test defaults and owner override rejections separately for exact assertions.
    only_default_loser = manifest_text({"defaults": [{"target": "schema/s@1", "keys": []}]})
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load(
            [
                Source({"a.toml": only_default_loser}),
                Source({"b.toml": override_manifest_text()}, overrides=overrides),
            ]
        )
    assert caught.value.pointer == f"{BASE_PTR}/defaults/0/target"

    only_owner_loser = manifest_text(
        {"selections": [{"owner": "profile/p@1", "action": "check", "policy": {}}]}
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load(
            [
                Source({"a.toml": only_owner_loser}),
                Source({"b.toml": override_manifest_text()}, overrides=overrides),
            ]
        )
    assert caught.value.pointer == f"{BASE_PTR}/selections/0/owner"

    # Winning override source declares valid defaults and selections.
    winner_cat = Catalog.load(
        [
            Source({"a.toml": manifest_text({"collections": [collection_entry()]})}),
            Source({"b.toml": override_manifest_text()}, overrides=overrides),
        ]
    )
    assert len(winner_cat.extension_index.defaults) == 1
    assert len(winner_cat.extension_index.selections) == 1
    assert str(winner_cat.get("catalog:demo/schema/s@1").provenance.source_id) == "b.toml"

    # Collection targeting an overridden record resolves against finished selected records.
    col_target_override = Catalog.load(
        [
            Source({"a.toml": manifest_text({"collections": [collection_entry()]})}),
            Source({"b.toml": override_manifest_text()}, overrides=overrides),
        ]
    )
    col = next(iter(col_target_override.extension_index.collections.values()))
    assert col.target == CatalogId.parse("catalog:demo/schema/s@1")


# ---------------------------------------------------------------------------
# Defaults: precedence order, duplicate keys, ambiguous targets, bad references


def test_defaults_preserve_precedence_order_and_never_sort_keys(tmp_path):
    e_a = Extensions(collection="demo:c2", revision="1")

    @e_a.for_type("B")
    class B:
        @operation
        def op_b(self) -> int:
            return 1

    e_b = Extensions(collection="demo:c1", revision="1")

    @e_b.for_type("A")
    class A:
        @operation
        def op_a(self) -> int:
            return 1

    payload = {
        "collections": [
            collection_entry(name="c2", inventory=tomllib.loads(e_a.describe().to_manifest())),
            collection_entry(name="c1", inventory=tomllib.loads(e_b.describe().to_manifest())),
        ],
        "defaults": [{"target": "schema/s@1", "keys": ["demo:c2@1", "demo:c1@1"]}],
    }
    cat = load_with_ns(tmp_path, payload)
    assert cat.extension_index.defaults_for("catalog:demo/schema/s@1") == (
        "demo:c2@1",
        "demo:c1@1",
    )
    assert cat.extension_index.defaults_for(CatalogId.parse("catalog:demo/schema/s@1")) == (
        "demo:c2@1",
        "demo:c1@1",
    )
    assert cat.extension_index.defaults_for("catalog:demo/schema/other@1") == ()
    view = cat.methods_for("catalog:demo/schema/s@1")
    assert [op.name for op in view.operations] == ["op_b", "op_a"]

    # Collection target mismatch on a keys element points at the exact keys index.
    two_defaults = {
        "collections": [collection_entry(name="c1")],
        "defaults": [
            {"target": "schema/other@1", "keys": ["demo:c1@1"]},
            {"target": "schema/s@1", "keys": ["demo:c1@1"]},
        ],
    }
    with pytest.raises(CatalogDefinitionError) as caught:
        load_with_ns(tmp_path, two_defaults)
    assert caught.value.pointer == f"{BASE_PTR}/defaults/0/keys/0"

    # Distinct valid collections for two targets -> defaults sorted by target ID.
    two_ok = {
        "collections": [
            collection_entry(name="c1", target="schema/s@1"),
            collection_entry(name="c2", target="schema/other@1"),
        ],
        "defaults": [
            {"target": "schema/other@1", "keys": ["demo:c2@1"]},
            {"target": "schema/s@1", "keys": ["demo:c1@1"]},
        ],
    }
    cat2 = load_with_ns(tmp_path, two_ok)
    assert [str(d.target) for d in cat2.extension_index.defaults] == [
        "catalog:demo/schema/other@1",
        "catalog:demo/schema/s@1",
    ]


def test_defaults_errors_and_ambiguity(tmp_path):
    base_col = [collection_entry(name="c1"), collection_entry(name="c2")]
    # Duplicate key in one keys list -> exact index 1.
    fail_catalog(
        tmp_path,
        {
            "collections": base_col,
            "defaults": [{"target": "schema/s@1", "keys": ["c1@1", "demo:c1@1"]}],
        },
        f"{BASE_PTR}/defaults/0/keys/1",
    )
    # Unknown collection key.
    fail_catalog(
        tmp_path,
        {"defaults": [{"target": "schema/s@1", "keys": ["demo:missing@1"]}]},
        f"{BASE_PTR}/defaults/0/keys/0",
    )
    # Malformed collection key strings.
    for bad_key in ("no-at", "a@b@c", "ns:bad name@1", ":svg@1", "ns:@1", "ns:bad@bad@1"):
        fail_catalog(
            tmp_path,
            {"defaults": [{"target": "schema/s@1", "keys": [bad_key]}]},
            f"{BASE_PTR}/defaults/0/keys/0",
        )
    # Ambiguous defaults twice in same manifest -> second entry target pointer.
    fail_catalog(
        tmp_path,
        {
            "defaults": [
                {"target": "schema/s@1", "keys": []},
                {"target": "schema/s@1", "keys": []},
            ]
        },
        f"{BASE_PTR}/defaults/1/target",
        "ambiguous",
    )
    # Ambiguous defaults across two manifests of same namespace (separate files).
    t1 = manifest_text({"defaults": [{"target": "schema/s@1", "keys": []}]})
    t2_only = (
        'catalog_version = 1\nmanifest_id = "demo/two"\n'
        'namespace = "demo"\nmanifest_revision = "2"\n'
        + encode_toml({"extensions": {NS: {"defaults": [{"target": "schema/s@1", "keys": []}]}}})
    )
    with pytest.raises(CatalogDefinitionError) as caught:
        Catalog.load([Source({"m1.toml": t1, "m2.toml": t2_only})])
    assert caught.value.pointer == f"{BASE_PTR}/defaults/0/target"
    assert "ambiguous" in caught.value.message

    # Target kind wrong on defaults.
    with pytest.raises(CatalogDefinitionError) as caught:
        load_with_ns(tmp_path, {"defaults": [{"target": "resource/r@1", "keys": []}]})
    assert caught.value.pointer == f"{BASE_PTR}/defaults/0/target"


# ---------------------------------------------------------------------------
# Duplicate collection identities


def test_duplicate_collection_identities_deterministic(tmp_path):
    fail_catalog(
        tmp_path,
        {"collections": [collection_entry(name="dup"), collection_entry(name="dup")]},
        f"{BASE_PTR}/collections/1/name",
        "duplicate",
    )
    # Same namespace across two files: error must be deterministic independent of source order.
    m_a = manifest_text({"collections": [collection_entry(name="dup")]})
    m_b = envelope_toml(payload={"collections": [collection_entry(name="dup")]})
    pointers = []
    for files in (
        {"a.toml": m_a, "b.toml": m_b},
        {"b.toml": m_b, "a.toml": m_a},
    ):
        with pytest.raises(CatalogDefinitionError) as caught:
            Catalog.load([Source(files)])
        assert caught.value.pointer == f"{BASE_PTR}/collections/0/name"
        assert "a.toml" in caught.value.message and "b.toml" in caught.value.message
        pointers.append(caught.value.message)
    assert pointers[0] == pointers[1]


# ---------------------------------------------------------------------------
# Selections: owner kinds, actions/bindings, policy TOML, target pair checks


def test_selections_valid_variants_and_policy_round_trip(tmp_path):
    payload = {
        "collections": [
            collection_entry(name="c1"),
            collection_entry(name="c2", target="schema/other@1"),
        ],
        "selections": [
            {
                "owner": "profile/p@1",
                "action": "check",
                "policy": {
                    "operations": "selected",
                    "extension_validation": "enforce",
                    "collections": ["c1@1"],
                    "operation_ids": ["area"],
                    "rule_ids": ["negative-dimensions"],
                    "exclude": ["other-name"],
                },
            },
            {"owner": "profile/p", "binding": "doc", "policy": {"collections": ["demo:c1@1"]}},
            {"owner": "profile/p@1", "action": "inner", "policy": {}},
            {"owner": "implementation/i@1", "action": "step", "policy": {}},
        ],
    }
    cat = load_with_ns(tmp_path, payload, aliases={"profile/p": "profile/p@1"})
    sels = cat.extension_index.selections
    assert len(sels) == 4
    # Deterministic order by owner string, then action, then binding.
    keys = [(str(s.owner), s.action or "", s.binding or "") for s in sels]
    assert keys == sorted(keys)
    check_sel = next(s for s in sels if s.action == "check" and s.owner.name == "p")
    assert check_sel.policy.operations == "selected"
    assert check_sel.policy.extension_validation == "enforce"
    assert check_sel.policy.collections == ("demo:c1@1",)  # relative key normalized, order kept
    assert check_sel.policy.operation_ids == ("area",)
    assert check_sel.policy.rule_ids == ("negative-dimensions",)
    assert check_sel.policy.exclude == ("other-name",)

    defaults_sel = next(s for s in sels if s.action == "inner")
    assert defaults_sel.policy.collections == "defaults"
    assert defaults_sel.policy.operations == "auto"
    assert defaults_sel.policy.extension_validation == "report"

    assert len(cat.extension_index.selections_for("catalog:demo/profile/p@1")) == 3
    assert (
        len(cat.extension_index.selections_for(CatalogId.parse("catalog:demo/implementation/i@1")))
        == 1
    )
    assert cat.extension_index.selections_for("catalog:demo/profile/none@1") == ()

    # Binding matches bind action ID ("bind-doc") as well as name ("doc").
    cat2 = load_with_ns(
        tmp_path,
        {
            "selections": [
                {"owner": "profile/p@1", "binding": "bind-doc", "policy": {}},
                {"owner": "profile/p@1", "action": "bind-doc", "policy": {}},
            ]
        },
    )
    assert len(cat2.extension_index.selections) == 2


def test_selections_errors(tmp_path):
    base_cols = [collection_entry(name="c1")]
    fail_catalog(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "policy": {}}]},
        f"{BASE_PTR}/selections/0/action",
    )
    fail_catalog(
        tmp_path,
        {
            "selections": [
                {"owner": "profile/p@1", "action": "check", "binding": "doc", "policy": {}}
            ]
        },
        f"{BASE_PTR}/selections/0/action",
    )
    for key, val in (("action", ""), ("binding", " "), ("action", 5)):
        entry = {"owner": "profile/p@1", "policy": {}, key: val}
        fail_catalog(tmp_path, {"selections": [entry]}, f"{BASE_PTR}/selections/0/{key}")

    for bad_owner in ("schema/s@1", "profile/missing@1", "bad ref"):
        fail_catalog(
            tmp_path,
            {"selections": [{"owner": bad_owner, "action": "check", "policy": {}}]},
            f"{BASE_PTR}/selections/0/owner",
        )
    # Unversioned owner without alias fails.
    fail_catalog(
        tmp_path,
        {"selections": [{"owner": "profile/p", "action": "check", "policy": {}}]},
        f"{BASE_PTR}/selections/0/owner",
    )

    fail_catalog(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "action": "nope", "policy": {}}]},
        f"{BASE_PTR}/selections/0/action",
    )
    fail_catalog(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "action": "gate", "policy": {}}]},
        f"{BASE_PTR}/selections/0/action",
    )
    fail_catalog(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "binding": "missing-binding", "policy": {}}]},
        f"{BASE_PTR}/selections/0/binding",
    )

    # Policy collections errors: malformed key, unknown collection, target mismatch with action schema.
    for keys, target_part in (
        (["bad-key"], "0"),
        (["demo:missing@1"], "0"),
    ):
        fail_catalog(
            tmp_path,
            {
                "collections": base_cols,
                "selections": [
                    {
                        "owner": "profile/p@1",
                        "action": "check",
                        "policy": {"collections": keys},
                    }
                ],
            },
            f"{BASE_PTR}/selections/0/policy/collections/{target_part}",
        )
    fail_catalog(
        tmp_path,
        {
            "collections": [
                collection_entry(name="c1"),
                collection_entry(name="c2", target="schema/other@1"),
            ],
            "selections": [
                {
                    "owner": "profile/p@1",
                    "action": "check",
                    "policy": {"collections": ["demo:c2@1"]},
                }
            ],
        },
        f"{BASE_PTR}/selections/0/policy/collections/0",
        "target",
    )
    # Implementation owner policy collections are resolved against index too.
    fail_catalog(
        tmp_path,
        {
            "selections": [
                {
                    "owner": "implementation/i@1",
                    "action": "step",
                    "policy": {"collections": ["demo:missing@1"]},
                }
            ],
        },
        f"{BASE_PTR}/selections/0/policy/collections/0",
    )

    # Duplicate selection identities (action and binding forms).
    fail_catalog(
        tmp_path,
        {
            "selections": [
                {"owner": "profile/p@1", "action": "check", "policy": {}},
                {"owner": "profile/p@1", "action": "check", "policy": {}},
            ]
        },
        f"{BASE_PTR}/selections/1/action",
    )
    fail_catalog(
        tmp_path,
        {
            "selections": [
                {"owner": "profile/p@1", "binding": "doc", "policy": {}},
                {"owner": "profile/p@1", "binding": "doc", "policy": {}},
            ]
        },
        f"{BASE_PTR}/selections/1/binding",
    )


def test_selections_on_problematic_profile_actions(tmp_path):
    # Profile with bind whose `from` is missing or non-validate, and validate whose schema is missing.
    profile_extra = """
[profiles.badbind]
revision = "1"
source_format = "format/data@1"
actions = [
  { id = "b1", kind = "bind", from = "missing", name = "b1" },
  { id = "b2", kind = "bind", from = "gate1", name = "b2" },
  { id = "gate1", kind = "gate", require = [] },
  { id = "v-missing", kind = "validate", schema = "schema/nothere@1" },
]
bindings = ["b1", "b2"]
"""

    def load_sel(entry):
        text = manifest_text({"selections": [entry]}) + profile_extra
        with pytest.raises(CatalogDefinitionError) as caught:
            Catalog.load([Source({"s.toml": text})])
        return caught.value.pointer

    assert load_sel({"owner": "profile/badbind@1", "action": "b1", "policy": {}}) == (
        f"{BASE_PTR}/selections/0/action"
    )
    assert load_sel({"owner": "profile/badbind@1", "binding": "b2", "policy": {}}) == (
        f"{BASE_PTR}/selections/0/binding"
    )
    assert load_sel({"owner": "profile/badbind@1", "action": "v-missing", "policy": {}}) == (
        f"{BASE_PTR}/selections/0/action"
    )


def test_policy_table_contract_and_errors(tmp_path):
    prefix = f"{BASE_PTR}/selections/0/policy"
    fail_manifest(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "action": "check"}]},
        f"{BASE_PTR}/selections/0/policy",
    )
    fail_manifest(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "action": "check", "policy": 1}]},
        f"{BASE_PTR}/selections/0/policy",
    )
    fail_manifest(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "action": "check", "policy": {"bogus": 1}}]},
        f"{prefix}/bogus",
    )
    for field, bad_val, ptr in (
        ("operations", "sometimes", f"{prefix}/operations"),
        ("operations", 1, f"{prefix}/operations"),
        ("extension_validation", "strict", f"{prefix}/extension_validation"),
        ("extension_validation", True, f"{prefix}/extension_validation"),
        ("collections", "all", f"{prefix}/collections"),
        ("collections", [1], f"{prefix}/collections/0"),
        ("operation_ids", "area", f"{prefix}/operation_ids"),
        ("rule_ids", [""], f"{prefix}/rule_ids/0"),
        ("exclude", [5], f"{prefix}/exclude/0"),
    ):
        fail_manifest(
            tmp_path,
            {
                "selections": [
                    {
                        "owner": "profile/p@1",
                        "action": "check",
                        "policy": {field: bad_val},
                    }
                ]
            },
            ptr,
        )

    # ExtensionPolicy constructor semantic errors -> policy table pointer.
    for pol in (
        {"operations": "off", "operation_ids": ["a"]},
        {"extension_validation": "off", "rule_ids": ["r"]},
        {"operation_ids": ["a", "a"]},
        {"operation_ids": ["a"], "exclude": ["a"]},
        {"collections": ["demo:svg@1", "demo:svg@1"]},
        {"exclude": ["a b"]},
    ):
        fail_manifest(
            tmp_path,
            {
                "selections": [
                    {
                        "owner": "profile/p@1",
                        "action": "check",
                        "policy": pol,
                    }
                ]
            },
            prefix,
        )


# ---------------------------------------------------------------------------
# Malformed descriptors, unsupported fields, exact pointers


@pytest.mark.parametrize(
    "payload",
    [
        {"bogus": 1},
        {"collections": {}},
        {"defaults": {}},
        {"selections": {}},
        {"collections": [1]},
        {"defaults": [1]},
        {"selections": [1]},
    ],
)
def test_namespace_table_structural_errors(tmp_path, payload):
    text = manifest_text(payload)
    with pytest.raises(CatalogDefinitionError) as caught:
        ManifestReader.read(text.encode("utf-8"), source_id="s.toml")
    assert caught.value.pointer is not None
    assert caught.value.pointer.startswith(BASE_PTR)


def test_root_namespace_not_table_pointer():
    text = base_records() + f'\n[extensions]\n"{NS}" = 1\n'
    with pytest.raises(CatalogDefinitionError) as caught:
        ManifestReader.read(text.encode("utf-8"), source_id="s.toml")
    assert caught.value.pointer == BASE_PTR


@pytest.mark.parametrize(
    "field",
    ["name", "revision", "target", "binding", "supplier", "implementation_revision", "inventory"],
)
def test_collection_missing_required_fields(tmp_path, field):
    entry = collection_entry()
    del entry[field]
    fail_manifest(
        tmp_path,
        {"collections": [entry]},
        f"{BASE_PTR}/collections/0/{field}",
    )


@pytest.mark.parametrize(
    "field,value,sub",
    [
        ("name", "bad name", "name"),
        ("name", 5, "name"),
        ("revision", "@bad", "revision"),
        ("target", 5, "target"),
        ("binding", 5, "binding"),
        ("supplier", "", "supplier"),
        ("supplier", 2, "supplier"),
        ("implementation_revision", " ", "implementation_revision"),
        ("inventory", "not-table", "inventory"),
        ("entry_point", "", "entry_point"),
        ("entry_point", 3, "entry_point"),
        ("requirements", "req", "requirements"),
        ("requirements", [1], "requirements/0"),
        ("requirements", [""], "requirements/0"),
        ("extra_field", 1, "extra_field"),
    ],
)
def test_collection_field_type_and_unknown_errors(tmp_path, field, value, sub):
    fail_manifest(
        tmp_path,
        {"collections": [collection_entry(**{field: value})]},
        f"{BASE_PTR}/collections/0/{sub}",
    )


@pytest.mark.parametrize(
    "field,value,sub",
    [
        ("target", 5, "target"),
        ("keys", "a", "keys"),
        ("keys", [1], "keys/0"),
        ("keys", [""], "keys/0"),
        ("bogus", 1, "bogus"),
    ],
)
def test_defaults_field_errors(tmp_path, field, value, sub):
    entry = {"target": "schema/s@1", "keys": [], field: value}
    fail_manifest(tmp_path, {"defaults": [entry]}, f"{BASE_PTR}/defaults/0/{sub}")


def test_defaults_missing_fields_and_bad_target_refs(tmp_path):
    fail_manifest(tmp_path, {"defaults": [{"keys": []}]}, f"{BASE_PTR}/defaults/0/target")
    fail_manifest(tmp_path, {"defaults": [{"target": "schema/s@1"}]}, f"{BASE_PTR}/defaults/0/keys")
    for target in ("schema/missing@1", "profile/p@1"):
        with pytest.raises(CatalogDefinitionError) as caught:
            load_with_ns(tmp_path, {"defaults": [{"target": target, "keys": []}]})
        assert caught.value.pointer == f"{BASE_PTR}/defaults/0/target"


def test_selections_owner_missing_and_policy_missing_and_unknown_key(tmp_path):
    fail_manifest(
        tmp_path,
        {"selections": [{"action": "check", "policy": {}}]},
        f"{BASE_PTR}/selections/0/owner",
    )
    fail_manifest(
        tmp_path,
        {"selections": [{"owner": "profile/p@1", "bogus": 1}]},
        f"{BASE_PTR}/selections/0/bogus",
    )


@pytest.mark.parametrize(
    "inv_key,bad_value,sub_ptr",
    [
        ("bogus", 1, "bogus"),
        ("selectors", "x", "selectors"),
        ("members", "x", "members"),
        ("operations", "x", "operations"),
        ("rules", "x", "rules"),
        ("prerequisites", "x", "prerequisites"),
        ("prerequisites", ["other"], "prerequisites/0"),
    ],
)
def test_inventory_section_errors(tmp_path, inv_key, bad_value, sub_ptr):
    fail_manifest(
        tmp_path,
        {"collections": [collection_entry(inventory={inv_key: bad_value})]},
        f"{INV_PTR}/{sub_ptr}",
    )


@pytest.mark.parametrize(
    "selector,sub_ptr",
    [
        ("not-table", ""),
        ({"kind": "for_type", "extra": 1}, "extra"),
        ({}, "kind"),
        ({"kind": 5}, "kind"),
        ({"kind": "unknown_selector"}, "kind"),
        ({"kind": "for_type", "receiver": "other"}, "receiver"),
        ({"kind": "for_type", "receiver": 1}, "receiver"),
        ({"kind": "for_type", "required": 1}, "required"),
        ({"kind": "for_type", "arguments": "no"}, "arguments"),
        ({"kind": "for_type", "arguments": [[1]]}, "arguments/0"),
        ({"kind": "for_type", "arguments": [{"type": "other"}]}, "arguments/0"),
        ({"kind": "for_type", "arguments": [{"type": "null", "x": 1}]}, "arguments/0"),
        ({"kind": "for_type", "arguments": [{"x": 1}]}, "arguments/0"),
    ],
)
def test_selector_descriptor_errors(tmp_path, selector, sub_ptr):
    inventory = {"selectors": [selector]}
    ptr = f"{INV_PTR}/selectors/0" + (f"/{sub_ptr}" if sub_ptr else "")
    fail_manifest(tmp_path, {"collections": [collection_entry(inventory=inventory)]}, ptr)


@pytest.mark.parametrize(
    "member,sub_ptr",
    [
        ("not-table", ""),
        ({"name": "a", "kind": "method", "declaration": "m.a", "registration": 0, "x": 1}, "x"),
        ({}, "name"),
        ({"name": ""}, "name"),
        ({"name": "a", "kind": "field"}, "kind"),
        ({"name": "a", "kind": 1}, "kind"),
        ({"name": "a", "kind": "method"}, "declaration"),
        ({"name": "a", "kind": "method", "declaration": 1}, "declaration"),
        ({"name": "a", "kind": "method", "declaration": "m.a"}, "registration"),
        (
            {"name": "a", "kind": "method", "declaration": "m.a", "registration": True},
            "registration",
        ),
        ({"name": "a", "kind": "method", "declaration": "m.a", "registration": -1}, "registration"),
        ({"name": "a", "kind": "method", "declaration": "m.a", "registration": 2}, "registration"),
    ],
)
def test_member_descriptor_errors(tmp_path, member, sub_ptr):
    inv = {"selectors": [{"kind": "for_type"}], "members": [member]}
    ptr = f"{INV_PTR}/members/0" + (f"/{sub_ptr}" if sub_ptr else "")
    fail_manifest(tmp_path, {"collections": [collection_entry(inventory=inv)]}, ptr)


@pytest.mark.parametrize(
    "op,sub_ptr",
    [
        ("not-table", ""),
        ({}, "name"),
        ({"name": "o"}, "declaration"),
        ({"name": "o", "declaration": 1}, "declaration"),
        ({"name": "o", "declaration": "m.o"}, "registration"),
        ({"name": "o", "declaration": "m.o", "registration": 0}, "result"),
        (
            {"name": "o", "declaration": "m.o", "registration": 99, "result": {"kind": "int"}},
            "registration",
        ),
        (
            {
                "name": "o",
                "declaration": "m.o",
                "registration": 0,
                "result": {"kind": "int"},
                "documentation": 1,
            },
            "documentation",
        ),
        (
            {
                "name": "o",
                "declaration": "m.o",
                "registration": 0,
                "result": {"kind": "int"},
                "examples": "e",
            },
            "examples",
        ),
        (
            {
                "name": "o",
                "declaration": "m.o",
                "registration": 0,
                "result": {"kind": "int"},
                "examples": [1],
            },
            "examples/0",
        ),
        (
            {
                "name": "o",
                "declaration": "m.o",
                "registration": 0,
                "result": {"kind": "int"},
                "parameters": {},
            },
            "parameters",
        ),
    ],
)
def test_operation_descriptor_errors(tmp_path, op, sub_ptr):
    inv = {"selectors": [{"kind": "for_type"}], "operations": [op]}
    ptr = f"{INV_PTR}/operations/0" + (f"/{sub_ptr}" if sub_ptr else "")
    fail_manifest(tmp_path, {"collections": [collection_entry(inventory=inv)]}, ptr)


def test_parameter_descriptor_errors_and_duplicates(tmp_path):
    base_op = {
        "name": "o",
        "declaration": "m.o",
        "registration": 0,
        "result": {"kind": "int"},
    }
    sel = [{"kind": "for_type"}]
    fail_manifest(
        tmp_path,
        {
            "collections": [
                collection_entry(
                    inventory={
                        "selectors": sel,
                        "operations": [{**base_op, "parameters": ["bad"]}],
                    }
                )
            ]
        },
        f"{INV_PTR}/operations/0/parameters/0",
    )
    for params, sub in (
        ([{}], "0/name"),
        ([{"name": "x"}], "0/contract"),
        ([{"name": 1, "contract": {"kind": "int"}}], "0/name"),
        ([{"name": "x", "contract": {"kind": "int"}, "extra": 1}], "0/extra"),
    ):
        fail_manifest(
            tmp_path,
            {
                "collections": [
                    collection_entry(
                        inventory={
                            "selectors": sel,
                            "operations": [{**base_op, "parameters": params}],
                        }
                    )
                ]
            },
            f"{INV_PTR}/operations/0/parameters/{sub}",
        )
    # Native TOML dates and non-finite floats cannot become JSON defaults.
    for bad_default in (date(2024, 1, 1), float("inf"), float("nan")):
        params = [{"name": "p", "contract": {"kind": "str"}, "default": bad_default}]
        fail_manifest(
            tmp_path,
            {
                "collections": [
                    collection_entry(
                        inventory={
                            "selectors": sel,
                            "operations": [{**base_op, "parameters": params}],
                        }
                    )
                ]
            },
            f"{INV_PTR}/operations/0/parameters/0/default",
        )

    # Duplicate parameter names rejected at second parameter name.
    params = [
        {"name": "x", "contract": {"kind": "int"}},
        {"name": "x", "contract": {"kind": "str"}},
    ]
    fail_manifest(
        tmp_path,
        {
            "collections": [
                collection_entry(
                    inventory={
                        "selectors": sel,
                        "operations": [{**base_op, "parameters": params}],
                    }
                )
            ]
        },
        f"{INV_PTR}/operations/0/parameters/1/name",
    )


@pytest.mark.parametrize(
    "typ,sub_ptr",
    [
        ("not-table", ""),
        ({"kind": "int", "bogus": 1}, "bogus"),
        ({}, "kind"),
        ({"kind": 1}, "kind"),
        ({"kind": "unknown-type"}, "kind"),
        ({"kind": "int", "nullable": 1}, "nullable"),
        ({"kind": "list", "items": "x"}, "items"),
        ({"kind": "list", "items": [{"kind": "int"}, {"kind": "str"}]}, "items"),
        ({"kind": "list", "items": []}, "items"),
        ({"kind": "int", "items": [{"kind": "int"}]}, "items"),
        ({"kind": "record", "fields": {}}, "fields"),
        ({"kind": "int", "fields": [{"name": "a", "type": {"kind": "int"}}]}, "fields"),
        ({"kind": "record", "fields": ["x"]}, "fields/0"),
        ({"kind": "record", "fields": [{}]}, "fields/0/name"),
        ({"kind": "record", "fields": [{"name": 1}]}, "fields/0/name"),
        ({"kind": "record", "fields": [{"name": "a"}]}, "fields/0/type"),
        (
            {"kind": "record", "fields": [{"name": "a", "type": {"kind": "int"}, "required": 1}]},
            "fields/0/required",
        ),
        (
            {"kind": "record", "fields": [{"name": "a", "type": {"kind": "int"}, "bogus": 1}]},
            "fields/0/bogus",
        ),
    ],
)
def test_operation_type_descriptor_errors(tmp_path, typ, sub_ptr):
    inv = {
        "selectors": [{"kind": "for_type"}],
        "operations": [
            {
                "name": "o",
                "declaration": "m.o",
                "registration": 0,
                "result": typ,
            }
        ],
    }
    ptr = f"{INV_PTR}/operations/0/result" + (f"/{sub_ptr}" if sub_ptr else "")
    fail_manifest(tmp_path, {"collections": [collection_entry(inventory=inv)]}, ptr)


@pytest.mark.parametrize(
    "rule,sub_ptr",
    [
        ("not-table", ""),
        ({}, "local_id"),
        ({"local_id": "a b"}, "local_id"),
        ({"local_id": "a@b"}, "local_id"),
        ({"local_id": "a#b"}, "local_id"),
        ({"local_id": "x"}, "collection"),
        ({"local_id": "x", "collection": 1}, "collection"),
        ({"local_id": "x", "collection": "a@b"}, "collection"),
        ({"local_id": "x", "collection": "c"}, "revision"),
        ({"local_id": "x", "collection": "c", "revision": "r#1"}, "revision"),
        ({"local_id": "x", "collection": "c", "revision": "r", "requires": "other"}, "requires"),
        ({"local_id": "x", "collection": "c", "revision": "r", "requires": 1}, "requires"),
        ({"local_id": "x", "collection": "c", "revision": "r", "selector": 1}, "selector"),
        ({"local_id": "x", "collection": "c", "revision": "r", "bogus": 1}, "bogus"),
    ],
)
def test_rule_descriptor_errors(tmp_path, rule, sub_ptr):
    inv = {"rules": [rule]}
    ptr = f"{INV_PTR}/rules/0" + (f"/{sub_ptr}" if sub_ptr else "")
    fail_manifest(tmp_path, {"collections": [collection_entry(inventory=inv)]}, ptr)


# ---------------------------------------------------------------------------
# Facade, value semantics, index helpers


def test_public_facade_exports_and_immutability(tmp_path):
    from dataclasses import FrozenInstanceError

    names = (
        "ExtensionCollection",
        "CollectionDefault",
        "CollectionSelection",
        "ExtensionClaim",
        "ExtensionIndex",
    )
    for name in names:
        assert name in catalog_mod.__all__
        assert getattr(catalog_mod, name) is getattr(
            importlib.import_module("pyxsd.catalog.extensions"), name
        )

    cat = load_with_ns(
        tmp_path,
        {
            "collections": [collection_entry()],
            "defaults": [{"target": "schema/s@1", "keys": ["demo:svg@1"]}],
            "selections": [{"owner": "profile/p@1", "action": "check", "policy": {}}],
        },
    )
    col = cat.extension_index.collections["demo:svg@1"]
    assert col.key == "demo:svg@1" and col.origin == "demo:svg"
    assert (
        col.inventory_sha256
        == hashlib.sha256(col.inventory.to_manifest().encode("utf-8")).hexdigest()
    )
    with pytest.raises(FrozenInstanceError):
        col.supplier = "other"
    with pytest.raises(TypeError):
        cat.extension_index.collections["x"] = col  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        cat.extension_index = cat.extension_index
    assert cat.extension_index.defaults_for("catalog:demo/schema/s@1") == ("demo:svg@1",)
    assert len(cat.extension_index.selections_for("catalog:demo/profile/p@1")) == 1


# ---------------------------------------------------------------------------
# Review round 1 regressions: explicit empty defaults, policy precedence, rule identity


def _small_op_inventory(op_name: str) -> dict:
    return {
        "selectors": [{"kind": "for_type", "arguments": [op_name]}],
        "operations": [
            {
                "name": op_name,
                "declaration": f"m.{op_name}",
                "registration": 0,
                "result": {"kind": "int"},
            }
        ],
    }


def test_explicit_empty_defaults_keys_selects_nothing(tmp_path):
    collections = [
        collection_entry(name="c1", inventory=_small_op_inventory("op_1")),
        collection_entry(name="c2", inventory=_small_op_inventory("op_2")),
        collection_entry(name="c3", inventory=_small_op_inventory("op_3")),
    ]
    empty_default = load_with_ns(
        tmp_path,
        {
            "collections": collections,
            "defaults": [{"target": "schema/s@1", "keys": []}],
        },
    )
    assert empty_default.extension_index.has_defaults("catalog:demo/schema/s@1") is True
    assert empty_default.extension_index.defaults_for("catalog:demo/schema/s@1") == ()
    view = empty_default.methods_for("catalog:demo/schema/s@1")
    assert view.operations == ()
    assert view.rules == ()
    assert view.members == ()
    assert {c.collection for c in view.claims} == {"demo:c1@1", "demo:c2@1", "demo:c3@1"}
    assert all(c.selected is False and c.status == "unselected" for c in view.claims)

    # Absent defaults entry still selects all candidates by default.
    no_default_entry = load_with_ns(tmp_path, {"collections": collections})
    assert no_default_entry.extension_index.has_defaults("catalog:demo/schema/s@1") is False
    open_view = no_default_entry.methods_for("catalog:demo/schema/s@1")
    assert {op.name for op in open_view.operations} == {"op_1", "op_2", "op_3"}
    assert all(c.selected is True for c in open_view.claims)


def test_methods_for_explicit_policy_collections_precedence_order(tmp_path):
    collections = [
        collection_entry(name="c1", inventory=_small_op_inventory("op_c1")),
        collection_entry(name="c3", inventory=_small_op_inventory("op_c3")),
        collection_entry(
            name="c_other", target="schema/other@1", inventory=_small_op_inventory("op_x")
        ),
    ]
    cat = load_with_ns(
        tmp_path,
        {
            "collections": collections,
            "defaults": [{"target": "schema/s@1", "keys": ["demo:c3@1", "demo:c1@1"]}],
        },
    )
    # Default view keeps declared defaults order (c3 then c1).
    default_view = cat.methods_for("catalog:demo/schema/s@1")
    assert [op.name for op in default_view.operations] == ["op_c3", "op_c1"]

    # Explicit policy.collections order wins, differing from both defaults and alphabetical order.
    explicit = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(collections=("demo:c1@1", "demo:c_other@1", "demo:c3@1")),
    )
    assert [op.name for op in explicit.operations] == ["op_c1", "op_c3"]
    assert [s.arguments[0] for s in explicit.selectors] == ["op_c1", "op_c3"]


def test_collection_inventory_rules_normalized_at_index_build(tmp_path):
    raw_rules = [
        {
            "local_id": "r1",
            "collection": "other",
            "revision": "9",
            "requires": "lexical",
        },
        {
            "local_id": "r2",
            "collection": "python",
            "revision": "unversioned",
        },
    ]
    cat = load_with_ns(
        tmp_path,
        {"collections": [collection_entry(name="c", inventory={"rules": raw_rules})]},
    )
    col = cat.extension_index.collections["demo:c@1"]
    assert [r.qualified_id for r in col.inventory.rules] == ["demo:c@1#r1", "demo:c@1#r2"]
    for r in col.inventory.rules:
        assert r.collection == "demo:c" and r.revision == "1"
    expected_digest = hashlib.sha256(col.inventory.to_manifest().encode("utf-8")).hexdigest()
    assert col.inventory_sha256 == expected_digest
    # methods_for agrees with stored collection inventory rules (no projection-only rewrite).
    view = cat.methods_for("catalog:demo/schema/s@1")
    assert view.rules == col.inventory.rules
    stored_toml = col.inventory.to_manifest()
    assert "other" not in stored_toml and 'collection = "demo:c"' in stored_toml


def test_duplicate_rule_local_id_and_rule_selector_binding_checked(tmp_path):
    # Equal selector (both document-level None) with same local_id is a duplicate.
    dup_rules = [
        {"local_id": "dup", "collection": "c", "revision": "1"},
        {"local_id": "dup", "collection": "other", "revision": "9"},
    ]
    fail_manifest(
        tmp_path,
        {"collections": [collection_entry(name="c", inventory={"rules": dup_rules})]},
        f"{INV_PTR}/rules/1/local_id",
        "duplicate",
    )
    fail_catalog(
        tmp_path,
        {"collections": [collection_entry(name="c", inventory={"rules": dup_rules})]},
        f"{INV_PTR}/rules/1/local_id",
        "duplicate",
    )

    # Inline rule selector incompatible with collection binding (for_element supports rng/xml, not xsd).
    bad_selector_rule = [
        {
            "local_id": "r",
            "collection": "c",
            "revision": "1",
            "selector": {"kind": "for_element", "arguments": ["{urn:x}e"]},
        }
    ]
    fail_catalog(
        tmp_path,
        {
            "collections": [
                collection_entry(name="c", binding="xsd", inventory={"rules": bad_selector_rule})
            ]
        },
        f"{INV_PTR}/rules/0/selector/kind",
    )
    # Same rule selector allowed on rng collection (schema/rng-schema is rng language; target s is xsd so use rng target).
    ok_cat = load_with_ns(
        tmp_path,
        {
            "collections": [
                collection_entry(
                    name="c",
                    target="schema/rng-schema@1",
                    binding="rng",
                    inventory={"rules": bad_selector_rule},
                )
            ]
        },
    )
    assert len(ok_cat.extension_index.collections["demo:c@1"].inventory.rules) == 1


def test_record_operation_type_duplicate_field_names_rejected(tmp_path):
    record_type = {
        "kind": "record",
        "fields": [
            {"name": "x", "type": {"kind": "int"}},
            {"name": "x", "type": {"kind": "str"}, "required": False},
        ],
    }
    inv = {
        "operations": [
            {"name": "f", "declaration": "m.f", "registration": 0, "result": record_type}
        ],
        "selectors": [{"kind": "for_type"}],
    }
    fail_manifest(
        tmp_path,
        {"collections": [collection_entry(inventory=inv)]},
        f"{INV_PTR}/operations/0/result/fields/1/name",
        "duplicate",
    )


def test_duplicate_rule_selector_identity_checked(tmp_path):
    same_selector = {"kind": "for_type", "arguments": ["RectType"]}
    dup_element_rules = [
        {"local_id": "dup", "collection": "c", "revision": "1", "selector": same_selector},
        {"local_id": "dup", "collection": "c", "revision": "1", "selector": dict(same_selector)},
    ]
    fail_manifest(
        tmp_path,
        {"collections": [collection_entry(name="c", inventory={"rules": dup_element_rules})]},
        f"{INV_PTR}/rules/1/local_id",
        "duplicate",
    )
    fail_catalog(
        tmp_path,
        {"collections": [collection_entry(name="c", inventory={"rules": dup_element_rules})]},
        f"{INV_PTR}/rules/1/local_id",
        "duplicate",
    )

    # Same local_id with distinct selectors is one rule across several targets.
    multi_selector_rules = [
        {**rule, "selector": {**rule["selector"], "arguments": [target]}}
        for rule, target in zip(dup_element_rules, ("RectType", "CircleType"), strict=True)
    ]
    multi_selector_rules.append(
        {
            "local_id": "dup",
            "collection": "c",
            "revision": "1",
            "selector": {"kind": "for_occurrence", "arguments": ["/rect"], "receiver": "view"},
        }
    )
    cat = load_with_ns(
        tmp_path,
        {"collections": [collection_entry(name="c", inventory={"rules": multi_selector_rules})]},
    )
    col = cat.extension_index.collections["demo:c@1"]
    assert len(col.inventory.rules) == 3
    assert len({rule.local_id for rule in col.inventory.rules}) == 1
    assert ManifestReader.read(
        manifest_text(
            {
                "collections": [
                    collection_entry(name="c", inventory=tomllib.loads(col.inventory.to_manifest()))
                ]
            }
        ).encode("utf-8"),
        source_id="roundtrip.toml",
    )
    # methods_for policy exclusions apply per variant receiver while bare names exclude all.
    direct_only = cat.methods_for(
        "catalog:demo/schema/s@1",
        extension_policy=ExtensionPolicy(exclude=("rule:view:dup",)),
    )
    assert len(direct_only.rules) == 2
    assert all(rule.selector.receiver == "direct" for rule in direct_only.rules)
    all_excluded = cat.methods_for(
        "catalog:demo/schema/s@1", extension_policy=ExtensionPolicy(exclude=("dup",))
    )
    assert all_excluded.rules == ()
    assert direct_only.prerequisites == ("typed",)


def test_multi_selector_rule_describe_manifest_round_trip(tmp_path):
    @validation_rule("negative-dimensions", requires="lexical")
    def negative(self):
        return ()

    class RectRule:
        __slots__ = ()
        _check = negative

    class CircleRule:
        __slots__ = ()
        _check = negative

    class EllipseRule:
        __slots__ = ()
        _check = negative

    ext = Extensions(collection="demo:svg", revision="1")
    ext.for_type("RectType", mixin=RectRule)
    ext.for_type("CircleType", mixin=CircleRule)
    ext.for_type("EllipseType", mixin=EllipseRule)
    inventory = ext.describe()
    assert len(inventory.rules) == 3
    assert {rule.local_id for rule in inventory.rules} == {"negative-dimensions"}
    assert len({rule.selector for rule in inventory.rules}) == 3

    fragment = inventory.to_manifest()
    assert len(tomllib.loads(fragment)["rules"]) == 3
    cat = load_with_ns(
        tmp_path,
        {
            "collections": [collection_entry(name="svg", inventory=tomllib.loads(fragment))],
            "defaults": [{"target": "schema/s@1", "keys": ["demo:svg@1"]}],
        },
    )
    col = cat.extension_index.collections["demo:svg@1"]
    assert col.inventory.to_manifest() == fragment
    view = cat.methods_for("catalog:demo/schema/s@1")
    assert view.rules == col.inventory.rules
    assert tomllib.loads(view.to_manifest())["rules"] == tomllib.loads(fragment)["rules"]
