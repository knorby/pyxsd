"""Extension evidence follows the selected workflow and its dependencies."""

import json
import tomllib
from hashlib import sha256

import pytest

from pyxsd import ExtensionPolicy, Extensions, operation, validation_rule
from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    CatalogLock,
    CatalogLockError,
    CatalogResourcePolicy,
    CatalogSettings,
    ExtensionGrant,
    FileCatalogSource,
    ProfileOverlay,
    ResourceCache,
    VerifiedResourceStore,
    resolve_formula,
)
from pyxsd.catalog.bundles import BundleError, build_bundle, import_bundle
from pyxsd.catalog.formulas import formula_closure
from pyxsd.catalog.records import ResourceRecord
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData
from pyxsd.schemaless.toml_values import encode_toml

FORMULA = "catalog:demo/formula/f@1"
PROFILE = "catalog:demo/profile/p@1"
TARGET = "catalog:demo/schema/s@1"
OTHER_TARGET = "catalog:demo/schema/other@1"
KEY = "demo:svg@1"
OTHER_KEY = "demo:other@1"
TRANSFORM = "catalog:demo/transform/t@1"
SECOND_KEY = "demo:alternate@1"
DATA = "catalog:demo/resource/extension-data@1"
REQUIREMENT = "catalog:demo/requirement/extension-data@1"
EXTRA = b"extension reference data"
GRAMMAR = "catalog:demo/resource/r@1"
XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:complexType name="Rect"/>
  <xs:element name="rect" type="Rect"/>
</xs:schema>"""


class Rectangle:
    @operation
    def area(self) -> int:
        """Return fixture area."""
        return 12


class Revised(Rectangle):
    @operation
    def revised(self) -> int:
        """Advertise another operation in the same supplier revision."""
        return 4


def builder(*, key=KEY, mixin=Rectangle):
    origin, revision = key.split("@")
    extensions = Extensions(collection=origin, revision=revision)
    extensions.for_type("Rect", mixin=mixin)

    @validation_rule("shape", requires="lexical")
    def shape(document):
        return ()

    extensions.for_document(shape)
    return extensions


def entry(*, key=KEY, mixin=Rectangle, **kwargs):
    return collection_entry(
        name=key.split(":")[1].split("@")[0],
        supplier="demo-dist",
        entry_point="shapes",
        inventory=tomllib.loads(builder(key=key, mixin=mixin).describe().to_manifest()),
        **kwargs,
    )


def selection(owner, keys, **policy):
    return {"owner": owner, "binding": "doc", "policy": {"collections": list(keys), **policy}}


def action_selection(owner, action, keys, **policy):
    return {"owner": owner, "action": action, "policy": {"collections": list(keys), **policy}}


DIGEST = "a" * 64


def envelope_toml(namespace: str = "demo", *, payload: dict | None = None) -> str:
    root: dict = {
        "catalog_version": 1,
        "manifest_id": f"{namespace}/manifest",
        "namespace": namespace,
        "manifest_revision": "1",
    }
    if payload is not None:
        root["extensions"] = {"pyxsd.bindings.v1": payload}
    return encode_toml(root)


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


BASE = f'''[resources.r]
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

[formats.data]
revision = "1"
representation = "xdm-map"

[formats.result]
revision = "1"
representation = "xdm-document"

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
output = "format/result@1"

[transforms.t]
revision = "1"
input = "format/data@1"
output = "format/result@1"
provider = "provider/p@1"
capability = "convert"

[providers.p]
revision = "1"
kind = "python"
distribution = "demo"
entry_point = "demo:p"
capabilities = ["convert"]
requirements = [{{ kind = "python", distribution = "demo" }}]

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


def manifest_text(payload: dict | None = None, *, namespace: str = "demo") -> str:
    return envelope_toml(namespace=namespace, payload=payload) + "\n" + BASE


def make_catalog(
    tmp_path,
    *,
    selections=(),
    grants=True,
    implementation_revision="1",
    factories=None,
    revised=False,
    remote_grammar=False,
    defaults=(),
    other_collection=False,
    edit=None,
    overrides=(),
    host=None,
    data_content=EXTRA,
):
    collection_entries = [
        entry(
            implementation_revision=implementation_revision,
            mixin=Revised if revised else Rectangle,
        ),
        entry(key=SECOND_KEY, requirements=[REQUIREMENT]),
    ]
    if other_collection:
        collection_entries.append(entry(key=OTHER_KEY, target=OTHER_TARGET))
    factories = factories or {
        KEY: (lambda: builder(mixin=Revised)) if revised else builder,
        SECOND_KEY: lambda: builder(key=SECOND_KEY),
        **({OTHER_KEY: lambda: builder(key=OTHER_KEY)} if other_collection else {}),
    }
    payload = {
        "collections": collection_entries,
        "selections": list(selections),
    }
    if defaults:
        payload["defaults"] = [{"target": TARGET, "keys": list(defaults)}]
    text = manifest_text(payload).replace(DIGEST, sha256(XSD.encode()).hexdigest())
    text = text.replace('representation = "xdm-map"', 'representation = "xdm-document"')
    text = text.replace("[formulas.f]\n", '[formulas.f]\nprofile = "profile/p@1"\n')
    if remote_grammar:
        text = text.replace('path = "schema.xsd"', 'url = "https://example.invalid/schema.xsd"')
    text = text.replace(
        "[formulas.f]\n",
        '[formats.nested-in]\nrevision = "1"\nrepresentation = "xdm-document"\n\n'
        '[formulas.nested]\nrevision = "1"\ninput = "format/data@1"\n'
        'output = "format/data@1"\nresources = { data = "resource/extension-data@1" }\n\n'
        "[formulas.f]\n",
    )
    text += f"""
[resources.extension-data]
revision = "1"
url = "https://example.invalid/extension-data"
sha256 = "{sha256(data_content).hexdigest()}"
media_type = "text/plain"

[requirements.extension-data]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/nested@1" }}
setup = {{ summary = "Fetch the extension reference data." }}

[formats.converted]
revision = "1"
representation = "xdm-document"

[transforms.converted]
revision = "1"
input = "format/data@1"
output = "format/converted@1"
provider = "provider/p@1"
capability = "convert"
"""
    path = tmp_path / "extensions.toml"
    if edit is not None:
        text = edit(text)
    path.write_text(text, encoding="utf-8")
    (tmp_path / "schema.xsd").write_text(XSD, encoding="ascii")
    source = FileCatalogSource(path, overrides=overrides)
    settings = CatalogSettings(extension_policy=host) if host is not None else None
    catalog = Catalog.load([source], settings=settings)
    if not grants:
        return catalog
    return Catalog.load(
        [source],
        settings=settings,
        extension_grants=tuple(
            ExtensionGrant(catalog, key, factory=factory) for key, factory in factories.items()
        ),
    )


def test_policy_only_change_stales_lock(tmp_path):
    catalog = make_catalog(tmp_path)
    report = ExtensionPolicy(collections=(KEY,), extension_validation="report")
    enforce = ExtensionPolicy(collections=(KEY,), extension_validation="enforce")
    excluded = ExtensionPolicy(collections=(KEY,), exclude=(f"{KEY}#operation:direct:area",))
    before = CatalogLock.create(catalog, FORMULA, transforms=(TRANSFORM,), extension_policy=report)
    for policy in (enforce, excluded):
        after = CatalogLock.create(
            catalog, FORMULA, transforms=(TRANSFORM,), extension_policy=policy
        )
        left, right = json.loads(before.to_json()), json.loads(after.to_json())
        assert left.pop("extensions") != right.pop("extensions")
        assert left == right
        with pytest.raises(CatalogLockError, match="extension selection"):
            before.verify(catalog, extension_policy=policy)
        assert before.update(catalog, extension_policy=policy).lock == after
    with pytest.raises(CatalogLockError, match="no matching validation action"):
        before.verify(catalog, extension_policy=ExtensionPolicy(rule_ids=("missing",)))
    plain_formula = CatalogLock.create(catalog, FORMULA, transforms=(TRANSFORM,))
    with pytest.raises(CatalogDefinitionError, match="no matching validation action"):
        plain_formula.verify(catalog, extension_policy=ExtensionPolicy(rule_ids=("missing",)))
    assert before.version == 1
    assert CatalogLock.from_json(before.to_json()) == before
    assert before.verify(catalog, extension_policy=report) == ()
    assert str(tmp_path) not in before.to_json()


@pytest.mark.parametrize("target, route", [(PROFILE, ()), (FORMULA, (TRANSFORM,))])
def test_unextended_lock_bytes_are_unchanged(tmp_path, target, route):
    catalog = make_catalog(tmp_path)
    plain = CatalogLock.create(catalog, target, transforms=route)
    disabled = CatalogLock.create(catalog, target, transforms=route, extension_policy="off")
    assert plain.version == 1
    assert plain.to_json() == disabled.to_json()
    assert plain.verify(catalog, extension_policy="off") == ()


def test_collection_order_and_supplier_replacement_are_normative(tmp_path):
    catalog = make_catalog(tmp_path)
    forward = ExtensionPolicy(collections=(KEY, SECOND_KEY))
    reverse = ExtensionPolicy(collections=(SECOND_KEY, KEY))
    lock = CatalogLock.create(catalog, PROFILE, extension_policy=forward)
    assert lock.version == 1
    assert CatalogLock.from_json(lock.to_json()).verify(catalog, extension_policy=forward) == ()
    with pytest.raises(CatalogLockError, match="extension selection"):
        lock.verify(catalog, extension_policy=reverse)
    new_catalog = make_catalog(tmp_path, implementation_revision="2")
    with pytest.raises(CatalogLockError, match="extension selection"):
        lock.verify(new_catalog, extension_policy=forward)
    changed_inventory = make_catalog(tmp_path, revised=True)
    with pytest.raises(CatalogLockError, match="extension selection"):
        lock.verify(changed_inventory, extension_policy=forward)
    with pytest.raises(CatalogLockError, match="host grant"):
        lock.verify(make_catalog(tmp_path, grants=False), extension_policy=forward)


def test_selected_extension_content_is_in_the_formula_closure(tmp_path):
    catalog = make_catalog(tmp_path)
    formula = resolve_formula(catalog, FORMULA)
    plain_closure = formula_closure(formula, transforms=(TRANSFORM,))
    assert DATA not in {str(record.id) for record in plain_closure.resources}
    explicit = ExtensionPolicy(collections=(SECOND_KEY,))
    explicit_closure = formula_closure(
        formula, catalog=catalog, transforms=(TRANSFORM,), extension_policy=explicit
    )
    assert DATA in {str(record.id) for record in explicit_closure.resources}
    full = json.loads(
        CatalogLock.create(
            catalog, FORMULA, transforms=(TRANSFORM,), extension_policy=explicit
        ).to_json()
    )
    rows = full["extensions"]
    assert [(row["target"], [item["key"] for item in row["collections"]]) for row in rows] == [
        (TARGET, [SECOND_KEY])
    ]
    assert DATA in full["resources"]
    assert (
        DATA
        not in json.loads(
            CatalogLock.create(
                catalog, FORMULA, transforms=(TRANSFORM,), extension_policy="off"
            ).to_json()
        )["resources"]
    )


def test_defaults_are_opted_into_and_required_profile_choices_are_floors(tmp_path):
    catalog = make_catalog(tmp_path, defaults=(KEY,))
    assert CatalogLock.create(catalog, PROFILE).version == 1
    lock = CatalogLock.create(catalog, PROFILE, extension_policy=ExtensionPolicy())
    assert json.loads(lock.to_json())["extensions"][0]["collections"][0]["key"] == KEY
    assert lock.update(catalog, extension_policy="off").lock.version == 1
    with pytest.raises(CatalogLockError, match="extension selection"):
        lock.verify(catalog)
    no_defaults = make_catalog(tmp_path)
    assert CatalogLock.create(no_defaults, PROFILE, extension_policy=ExtensionPolicy()).version == 1
    hosted = make_catalog(tmp_path, host=ExtensionPolicy(collections=(KEY,)))
    hosted_lock = CatalogLock.create(hosted, PROFILE)
    assert hosted_lock.version == 1
    assert hosted_lock.verify(hosted) == ()
    with pytest.raises(CatalogLockError, match="extension selection"):
        hosted_lock.verify(hosted, extension_policy="off")

    catalog = make_catalog(
        tmp_path,
        selections=(action_selection(PROFILE, "check", (KEY,), extension_validation="enforce"),),
    )
    with pytest.raises(CatalogDefinitionError, match="cannot relax"):
        CatalogLock.create(
            catalog,
            FORMULA,
            transforms=(TRANSFORM,),
            extension_policy="off",
        )
    with pytest.raises(CatalogDefinitionError, match="no matching validation action"):
        CatalogLock.create(
            catalog, PROFILE, extension_policy=ExtensionPolicy(rule_ids=("missing",))
        )


def test_strict_extension_evidence_rejects_duplicate_rows_and_collections(tmp_path):
    catalog = make_catalog(tmp_path)
    lock = CatalogLock.create(
        catalog, PROFILE, extension_policy=ExtensionPolicy(collections=(KEY,))
    )
    document = json.loads(lock.to_json())
    document["extensions"].append(json.loads(json.dumps(document["extensions"][0])))
    with pytest.raises(CatalogLockError) as error:
        CatalogLock.from_json(json.dumps(document))
    assert error.value.pointer == "/extensions/1"
    document["extensions"].pop()
    document["extensions"][0]["collections"].append(document["extensions"][0]["collections"][0])
    with pytest.raises(CatalogLockError) as error:
        CatalogLock.from_json(json.dumps(document))
    assert error.value.pointer == "/extensions/0/collections/1/key"


def test_profile_lock_records_overlay_overrides_and_all_required_resources(tmp_path):
    policy = ExtensionPolicy(collections=(SECOND_KEY,))
    catalog = make_catalog(tmp_path, overrides=(TARGET,))
    overlay = ProfileOverlay(PROFILE, (), overlay_id="publication")
    lock = CatalogLock.create(catalog, PROFILE, extension_policy=policy, overlay=overlay)
    document = json.loads(lock.to_json())
    row = document["extensions"][0]
    assert row["overlay_sha256"] == overlay.sha256
    assert set(row["overrides"]) == {TARGET}
    assert (
        CatalogLock.from_json(lock.to_json()).verify(
            catalog, overlay=overlay, extension_policy=policy
        )
        == ()
    )
    with pytest.raises(CatalogLockError, match="no matching validation action"):
        lock.verify(
            catalog, overlay=overlay, extension_policy=ExtensionPolicy(rule_ids=("missing",))
        )
    updated = lock.update(
        catalog, overlay=overlay, extension_policy=ExtensionPolicy(collections=(KEY,))
    ).lock
    assert set(json.loads(updated.to_json())["resources"]) == {GRAMMAR}
    del document["resources"][GRAMMAR]
    missing = CatalogLock.from_json(json.dumps(document))
    with pytest.raises(CatalogLockError, match="does not record all extension resources"):
        missing.verify(catalog, overlay=overlay, extension_policy=policy)
    bare = make_catalog(tmp_path)
    with pytest.raises(CatalogLockError, match="extension selection"):
        lock.verify(bare, overlay=overlay, extension_policy=policy)
    plain = CatalogLock.create(bare, PROFILE)
    with pytest.raises(CatalogDefinitionError, match="no matching validation action"):
        plain.verify(bare, extension_policy=ExtensionPolicy(rule_ids=("unknown",)))


def without_profile(text):
    return text.replace('profile = "profile/p@1"\n', "")


def test_formula_extension_requires_an_applicable_validation_profile(tmp_path):
    catalog = make_catalog(tmp_path, edit=without_profile)
    assert CatalogLock.create(catalog, FORMULA, transforms=(TRANSFORM,)).version == 1
    with pytest.raises(CatalogDefinitionError, match="needs a validation profile"):
        CatalogLock.create(
            catalog,
            FORMULA,
            transforms=(TRANSFORM,),
            extension_policy=ExtensionPolicy(collections=(KEY,)),
        )


def test_disjoint_sibling_action_selections_do_not_conflict(tmp_path):
    catalog = make_catalog(
        tmp_path,
        other_collection=True,
        selections=(
            action_selection(PROFILE, "check", (KEY,)),
            action_selection(PROFILE, "other-check", (OTHER_KEY,)),
        ),
    )
    lock = CatalogLock.create(catalog, FORMULA, transforms=(TRANSFORM,))
    rows = json.loads(lock.to_json())["extensions"]
    assert {row["action"]: row["target"] for row in rows} == {
        "check": TARGET,
        "other-check": OTHER_TARGET,
    }
    one_sided = make_catalog(
        tmp_path,
        other_collection=True,
        selections=(action_selection(PROFILE, "check", (KEY,)),),
    )
    lock = CatalogLock.create(one_sided, FORMULA, transforms=(TRANSFORM,))
    rows = json.loads(lock.to_json())["extensions"]
    assert [row["action"] for row in rows] == ["check"]


def test_host_collection_floor_is_scoped_to_the_action_target(tmp_path):
    catalog = make_catalog(
        tmp_path,
        other_collection=True,
        host=ExtensionPolicy(collections=(KEY,)),
        selections=(action_selection(PROFILE, "other-check", (OTHER_KEY,)),),
    )
    lock = CatalogLock.create(catalog, PROFILE)
    rows = {
        row["action"]: [item["key"] for item in row["collections"]]
        for row in json.loads(lock.to_json())["extensions"]
    }
    assert rows == {"check": [KEY], "other-check": [OTHER_KEY]}
    assert lock.verify(catalog) == ()
    assert catalog.extension_selection(OTHER_TARGET).collections == ()
    selected_host = make_catalog(
        tmp_path,
        other_collection=True,
        host=ExtensionPolicy(
            operations="selected",
            operation_ids=(f"{KEY}#area",),
            collections=(KEY,),
        ),
        selections=(action_selection(PROFILE, "other-check", (OTHER_KEY,)),),
    )
    lock = CatalogLock.create(selected_host, PROFILE)
    rows = {
        row["action"]: (row["operations_mode"], [item["key"] for item in row["collections"]])
        for row in json.loads(lock.to_json())["extensions"]
    }
    assert rows == {"check": ("selected", [KEY]), "other-check": ("selected", [OTHER_KEY])}
    with pytest.raises(CatalogDefinitionError):
        catalog.extension_selection(
            OTHER_TARGET, extension_policy=ExtensionPolicy(collections=(OTHER_KEY,))
        )
    restricted = make_catalog(
        tmp_path,
        other_collection=True,
        host=ExtensionPolicy(
            collections=(KEY,),
            operations="selected",
            operation_ids=(f"{KEY}#area",),
        ),
    )
    with pytest.raises(CatalogDefinitionError):
        restricted.extension_selection(
            OTHER_TARGET,
            extension_policy=ExtensionPolicy(
                operations="selected", operation_ids=(f"{OTHER_KEY}#area",)
            ),
        )
    with pytest.raises(CatalogDefinitionError):
        restricted.extension_selection(
            OTHER_TARGET, extension_policy=ExtensionPolicy(collections=(OTHER_KEY,))
        )


def test_nonmatching_declared_action_preserves_caller_restrictions(tmp_path):
    catalog = make_catalog(
        tmp_path,
        other_collection=True,
        selections=(action_selection(PROFILE, "other-check", (OTHER_KEY,)),),
    )
    caller = ExtensionPolicy(
        collections=(KEY,), operations="selected", operation_ids=(f"{KEY}#area",)
    )
    rows = {
        row["action"]: row
        for row in json.loads(
            CatalogLock.create(catalog, PROFILE, extension_policy=caller).to_json()
        )["extensions"]
    }
    assert rows["check"]["operations_mode"] == "selected"
    assert rows["other-check"]["operations_mode"] == "selected"
    assert rows["other-check"]["operations"] == []
    assert [item["key"] for item in rows["other-check"]["collections"]] == [OTHER_KEY]


def test_exclusions_are_scoped_to_each_action_row(tmp_path):
    selections = (
        action_selection(PROFILE, "check", (KEY,)),
        action_selection(PROFILE, "other-check", (OTHER_KEY,)),
    )
    catalog = make_catalog(tmp_path, other_collection=True, selections=selections)
    base = ExtensionPolicy(collections=(KEY, OTHER_KEY))
    excluded = ExtensionPolicy(collections=(KEY, OTHER_KEY), exclude=(f"{OTHER_KEY}#shape",))
    before_lock = CatalogLock.create(catalog, PROFILE, extension_policy=base)
    before = json.loads(before_lock.to_json())
    after = json.loads(CatalogLock.create(catalog, PROFILE, extension_policy=excluded).to_json())
    left = {row["action"]: row for row in before["extensions"]}
    right = {row["action"]: row for row in after["extensions"]}
    assert left["check"] == right["check"]
    assert left["other-check"]["exclude"] == []
    assert right["other-check"]["exclude"] == [f"{OTHER_KEY}#shape"]
    assert json.loads(before_lock.update(catalog, extension_policy=base).lock.to_json()) == before


def test_profile_locks_keep_supplied_verified_views(tmp_path):
    catalog = make_catalog(tmp_path)
    policy = ExtensionPolicy(collections=(KEY,))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.get(DATA)
    assert isinstance(record, ResourceRecord)
    store.put(record, ResourceData(str(record.url), EXTRA), provenance=record.provenance)
    data_view = store.cached(record, provenance=record.provenance, authorize=lambda *_: True)
    assert data_view is not None
    plain = CatalogLock.create(catalog, PROFILE, resources=[data_view])
    extended = CatalogLock.create(catalog, PROFILE, resources=[data_view], extension_policy=policy)
    assert set(json.loads(plain.to_json())["resources"]) == {DATA}
    assert set(json.loads(extended.to_json())["resources"]) == {DATA, GRAMMAR}
    assert extended.verify(catalog, resources=[data_view], extension_policy=policy) == ()
    updated = extended.update(catalog, extension_policy="off").lock
    assert set(json.loads(updated.to_json())["resources"]) == {DATA}
    supplied = extended.update(catalog, extension_policy="off", resources=[data_view]).lock
    assert set(json.loads(supplied.to_json())["resources"]) == {DATA}
    changed_content = b"changed extension reference data"
    drifted = make_catalog(tmp_path, data_content=changed_content)
    rebuilt = extended.update(drifted, extension_policy="off").lock
    resource = json.loads(rebuilt.to_json())["resources"][DATA]
    assert resource["sha256"] == sha256(changed_content).hexdigest()
    assert rebuilt.verify(drifted) == ()


@pytest.mark.parametrize(
    "path, bad, pointer",
    [
        ((), {}, "/extensions"),
        ((), [], "/extensions"),
        ((0,), {}, "/extensions/0/action"),
        ((0, "target"), PROFILE, "/extensions/0/target"),
        ((0, "action"), "", "/extensions/0/action"),
        ((0, "binding"), "blob", "/extensions/0/binding"),
        ((0, "validation_mode"), "maybe", "/extensions/0/validation_mode"),
        ((0, "exclude"), {}, "/extensions/0/exclude"),
        ((0, "owners"), ["profile"], "/extensions/0/owners/0"),
        (
            (0, "overrides"),
            {TARGET: "not-present"},
            "/extensions/0/overrides/catalog:demo~1schema~1s@1",
        ),
        ((0, "owners"), [PROFILE, PROFILE], "/extensions/0/owners/1"),
        ((0, "collections"), [{}], "/extensions/0/collections/0/entry_point"),
        (
            (0, "collections", 0, "key"),
            "not-a-key",
            "/extensions/0/collections/0/key",
        ),
        (
            (0, "collections", 0, "inventory_sha256"),
            "a",
            "/extensions/0/collections/0/inventory_sha256",
        ),
        ((0, "collections", 0, "manifest"), "foreign", "/extensions/0/collections/0/manifest"),
        (
            (0, "collections", 0, "requirements"),
            [TARGET],
            "/extensions/0/collections/0/requirements/0",
        ),
    ],
)
def test_strict_extension_evidence(tmp_path, path, bad, pointer):
    catalog = make_catalog(tmp_path)
    lock = CatalogLock.create(
        catalog, PROFILE, extension_policy=ExtensionPolicy(collections=(KEY,))
    )
    document = json.loads(lock.to_json())
    owner, key = document, "extensions"
    for part in path:
        owner, key = owner[key], part
    owner[key] = bad
    with pytest.raises(CatalogLockError) as error:
        CatalogLock.from_json(json.dumps(document))
    assert error.value.pointer == pointer


def test_bundle_round_trip_requires_exact_extended_content(tmp_path):
    catalog = make_catalog(tmp_path, remote_grammar=True)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    for identity, contents in ((GRAMMAR, XSD.encode()), (DATA, EXTRA)):
        record = catalog.get(identity)
        assert isinstance(record, ResourceRecord)
        store.put(record, ResourceData(str(record.url), contents), provenance=record.provenance)
    resolved = resolve_formula(catalog, FORMULA)
    plain = tmp_path / "plain.tar.zst"
    extended = tmp_path / "extended.tar.zst"
    policy = ExtensionPolicy(collections=(SECOND_KEY,))
    plain_index = build_bundle(
        resolved, store, plain, catalog=catalog, transforms=(TRANSFORM,), extension_policy="off"
    )
    extended_index = build_bundle(
        resolved,
        store,
        extended,
        catalog=catalog,
        transforms=(TRANSFORM,),
        extension_policy=policy,
    )
    assert {item.resource_id for item in plain_index.resources} == {GRAMMAR}
    assert {item.resource_id for item in extended_index.resources} == {GRAMMAR, DATA}
    lock = CatalogLock.create(catalog, FORMULA, transforms=(TRANSFORM,), extension_policy=policy)
    destination = VerifiedResourceStore(ResourceCache(tmp_path / "imported"))
    resource_policy = CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=destination)
    import_bundle(extended, store=destination, catalog=catalog, lock=lock)
    resolved_lock = lock.resolve(catalog, policy=resource_policy, extension_policy=policy)
    assert {str(item.record_id) for item in resolved_lock.resources} == {GRAMMAR, DATA}
    with pytest.raises(BundleError, match="does not carry locked resource"):
        import_bundle(plain, store=destination, catalog=catalog, lock=lock)


def test_multi_selector_rule_lock_rows_deduplicate_rule_spellings(tmp_path, monkeypatch):
    @validation_rule("multi-rule", requires="lexical")
    def multi_rule(self):
        return ()

    class M1:
        __slots__ = ()
        _check = multi_rule

    class M2:
        __slots__ = ()
        _check = multi_rule

    def multi_builder():
        ext = Extensions(collection=KEY.split("@")[0], revision=KEY.split("@")[1])
        ext.for_type("Rect", mixin=M1)
        ext.for_type("Circle", mixin=M2)
        return ext

    real_entry = entry

    def custom_entry(*, key=KEY, mixin=Rectangle, **kwargs):
        if key == KEY:
            built = multi_builder()
            return collection_entry(
                name="svg",
                supplier="demo-dist",
                entry_point="shapes",
                inventory=tomllib.loads(built.describe().to_manifest()),
                **kwargs,
            )
        return real_entry(key=key, mixin=mixin, **kwargs)

    monkeypatch.setitem(globals(), "entry", custom_entry)
    selection_row = action_selection(PROFILE, "check", [KEY], extension_validation="enforce")
    catalog = make_catalog(
        tmp_path,
        selections=(selection_row,),
        factories={KEY: multi_builder},
    )
    lock = CatalogLock.create(
        catalog,
        FORMULA,
        transforms=(TRANSFORM,),
        extension_policy=ExtensionPolicy(collections=(KEY,), extension_validation="enforce"),
    )
    (row,) = json.loads(lock.to_json())["extensions"]
    assert row["rules"].count("demo:svg@1#rule:direct:multi-rule") == 1
    assert len(row["rules"]) == len(set(row["rules"]))
    lock.verify(catalog)
