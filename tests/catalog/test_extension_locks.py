"""Extension evidence follows the selected workflow and its dependencies."""

import json
import shutil
import tomllib
from hashlib import sha256

import pytest
from tests.catalog.test_extension_inventory import DIGEST, collection_entry, manifest_text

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
    FormulaPreflight,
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

FORMULA = "catalog:demo/formula/f@1"
PROFILE = "catalog:demo/profile/p@1"
TARGET = "catalog:demo/schema/s@1"
OTHER_TARGET = "catalog:demo/schema/other@1"
KEY = "demo:svg@1"
OTHER_KEY = "demo:other@1"
FIRST = "catalog:demo/implementation/i@1"
SECOND = "catalog:demo/implementation/second@1"
CHILD = "catalog:demo/implementation/child@1"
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
    mixed=False,
    external_alternative=False,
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
    text = text.replace(
        'steps = ["transform/t@1"]',
        'steps = ["transform/t@1"]\nmodes = [{transport = "in-process"}]',
    )
    if remote_grammar:
        text = text.replace('path = "schema.xsd"', 'url = "https://example.invalid/schema.xsd"')
    text += f"""
[formulas.nested]
revision = "1"
input = "format/data@1"
output = "format/data@1"

[implementations.child]
revision = "1"
formula = "formula/nested@1"
steps = ["transform/t@1"]
modes = [{{transport = "in-process"}}]

[implementations.second]
revision = "1"
formula = "formula/f@1"
steps = ["implementation/child@1"]

[resources.extension-data]
revision = "1"
url = "https://example.invalid/extension-data"
sha256 = "{sha256(data_content).hexdigest()}"
media_type = "text/plain"

[requirements.extension-data]
revision = "1"
layer = "data"
kind = "resource"
requires = {{ resource = "{DATA}" }}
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
    if mixed:
        text = text.replace(
            'steps = ["implementation/child@1"]',
            'steps = ["implementation/child@1", "implementation/other-child@1"]',
        )
        text += """
[implementations.other-child]
revision = "1"
formula = "formula/nested@1"
steps = ["transform/t@1"]
modes = [{transport = "in-process"}]
"""
    if external_alternative:
        text = text.replace(
            'steps = ["transform/t@1"]\nmodes = [{transport = "in-process"}]\n\n[implementations.second]',
            'steps = ["transform/external@1"]\n'
            'modes = [{transport = "cli", requirements = ["requirement/external@1"]}]\n\n'
            "[implementations.second]",
        )
        text += """
[requirements.external]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "second-executable" }
setup = { summary = "Configure the other transport." }

[providers.external]
revision = "1"
kind = "python"
distribution = "external"
entry_point = "external:convert"
capabilities = ["convert"]
requirements = [{ kind = "python", distribution = "external" }]

[transforms.external]
revision = "1"
input = "format/data@1"
output = "format/data@1"
provider = "provider/external@1"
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
    before = CatalogLock.create(catalog, FORMULA, implementation=FIRST, extension_policy=report)
    for policy in (enforce, excluded):
        after = CatalogLock.create(catalog, FORMULA, implementation=FIRST, extension_policy=policy)
        left, right = json.loads(before.to_json()), json.loads(after.to_json())
        assert left.pop("extensions") != right.pop("extensions")
        assert left == right
        with pytest.raises(CatalogLockError, match="extension selection"):
            before.verify(catalog, extension_policy=policy)
        assert before.update(catalog, extension_policy=policy).lock == after
    with pytest.raises(CatalogLockError, match="no matching validation action"):
        before.verify(catalog, extension_policy=ExtensionPolicy(rule_ids=("missing",)))
    plain_formula = CatalogLock.create(catalog, FORMULA, implementation=FIRST)
    with pytest.raises(CatalogDefinitionError, match="no matching validation action"):
        plain_formula.verify(catalog, extension_policy=ExtensionPolicy(rule_ids=("missing",)))
    assert before.version == 3
    assert CatalogLock.from_json(before.to_json()) == before
    assert before.verify(catalog, extension_policy=report) == ()
    assert str(tmp_path) not in before.to_json()


@pytest.mark.parametrize("target, version", [(PROFILE, 1), (FORMULA, 2)])
def test_unextended_lock_bytes_are_unchanged(tmp_path, target, version):
    catalog = make_catalog(tmp_path)
    plain = CatalogLock.create(catalog, target)
    disabled = CatalogLock.create(catalog, target, extension_policy="off")
    assert plain.version == version
    assert plain.to_json() == disabled.to_json()
    assert plain.verify(catalog, extension_policy="off") == ()


def test_collection_order_and_supplier_replacement_are_normative(tmp_path):
    catalog = make_catalog(tmp_path)
    forward = ExtensionPolicy(collections=(KEY, SECOND_KEY))
    reverse = ExtensionPolicy(collections=(SECOND_KEY, KEY))
    lock = CatalogLock.create(catalog, PROFILE, extension_policy=forward)
    assert lock.version == 3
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


def test_nested_alternatives_provision_only_selected_requirements(tmp_path):
    catalog = make_catalog(
        tmp_path,
        selections=(selection(FIRST, (KEY,)), selection(CHILD, (SECOND_KEY,))),
    )
    formula = resolve_formula(catalog, FORMULA)
    assert DATA not in {str(record.id) for record in formula_closure(formula, FIRST).resources}
    assert DATA in {str(record.id) for record in formula_closure(formula, SECOND).resources}
    explicit = ExtensionPolicy(collections=(SECOND_KEY,))
    plain = make_catalog(tmp_path)
    plain_formula = resolve_formula(plain, FORMULA)
    assert DATA in {
        str(record.id)
        for record in formula_closure(
            plain_formula, SECOND, catalog=plain, extension_policy=explicit
        ).resources
    }
    assert DATA not in {
        str(record.id) for record in formula_closure(plain_formula, FIRST, catalog=plain).resources
    }
    full = json.loads(CatalogLock.create(catalog, FORMULA).to_json())
    rows = full["extensions"]
    assert [
        (row["implementations"], row["target"], [item["key"] for item in row["collections"]])
        for row in rows
    ] == [([FIRST], TARGET, [KEY]), ([SECOND, CHILD], TARGET, [SECOND_KEY])]
    assert DATA in full["resources"]

    report = FormulaPreflight(catalog, VerifiedResourceStore(ResourceCache(tmp_path / "cache")))
    selected = report.check(FORMULA, implementation=SECOND)
    requirement = next(item for item in selected.candidates if item.requirement_id == REQUIREMENT)
    assert requirement.state != "available"
    assert any("fetch" in item.command.lower() for item in requirement.instructions)
    assert REQUIREMENT not in {
        item.requirement_id for item in report.check(FORMULA, implementation=FIRST).candidates
    }
    assert REQUIREMENT in {item.requirement_id for item in report.describe(FORMULA).candidates}
    assert REQUIREMENT in {
        item.requirement_id for item in report.check(FORMULA, transport="in-process").candidates
    }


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
    assert hosted_lock.version == 3
    assert hosted_lock.verify(hosted) == ()
    with pytest.raises(CatalogLockError, match="extension selection"):
        hosted_lock.verify(hosted, extension_policy="off")

    catalog = make_catalog(
        tmp_path,
        selections=(selection(PROFILE, (KEY,), extension_validation="enforce"),),
    )
    with pytest.raises(CatalogDefinitionError, match="cannot relax"):
        CatalogLock.create(catalog, FORMULA, implementation=FIRST, extension_policy="off")
    with pytest.raises(CatalogDefinitionError, match="no matching validation action"):
        CatalogLock.create(
            catalog, PROFILE, extension_policy=ExtensionPolicy(rule_ids=("missing",))
        )


def test_strict_version_3_rejects_duplicate_rows_and_collections(tmp_path):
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


def test_profile_v3_records_overlay_overrides_and_all_required_resources(tmp_path):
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


def test_implementation_extension_requires_an_applicable_validation_profile(tmp_path):
    catalog = make_catalog(tmp_path, selections=(selection(FIRST, (KEY,)),), edit=without_profile)
    with pytest.raises(CatalogDefinitionError, match="needs a profile"):
        CatalogLock.create(catalog, FORMULA, implementation=FIRST)
    catalog = make_catalog(tmp_path, edit=without_profile)
    assert CatalogLock.create(catalog, FORMULA, extension_policy="off").version == 2
    with pytest.raises(CatalogDefinitionError, match="needs a validation profile"):
        CatalogLock.create(catalog, FORMULA, extension_policy=ExtensionPolicy(collections=(KEY,)))

    def empty_profile(text):
        start, tail = text.split("[profiles.p]\n")
        _, end = tail.split("[formulas.f]", 1)
        return (
            start
            + '[profiles.p]\nrevision = "1"\nsource_format = "format/data@1"\nactions = []\n'
            + "[formulas.f]"
            + end
        )

    catalog = make_catalog(tmp_path, selections=(selection(FIRST, (KEY,)),), edit=empty_profile)
    with pytest.raises(CatalogDefinitionError, match="has no validation action"):
        CatalogLock.create(catalog, FORMULA, implementation=FIRST)


@pytest.mark.parametrize("nested_name", ["p", "nested"])
def test_nested_profile_invocations_keep_their_validation_scopes(tmp_path, nested_name):
    def nested_profile(text):
        text = text.replace(
            "[formulas.nested]\n", f'[formulas.nested]\nprofile = "profile/{nested_name}@1"\n'
        )
        actions = text.split("[profiles.p]\n", 1)[1].split("[formulas.f]", 1)[0]
        return text + "\n[profiles.nested]\n" + actions

    catalog = make_catalog(
        tmp_path,
        selections=(selection(PROFILE, (KEY,)), selection("catalog:demo/profile/nested@1", (KEY,))),
        edit=nested_profile,
    )
    lock = CatalogLock.create(catalog, FORMULA, implementation=SECOND)
    rows = json.loads(lock.to_json())["extensions"]
    expected = (
        [[PROFILE, SECOND], [PROFILE, CHILD]]
        if nested_name == "p"
        else [[PROFILE, SECOND], ["catalog:demo/profile/nested@1", CHILD]]
    )
    assert [row["owners"] for row in rows] == expected


def test_shared_validation_rejects_incompatible_nested_choices(tmp_path):
    other = "catalog:demo/implementation/other-child@1"
    catalog = make_catalog(
        tmp_path,
        mixed=True,
        selections=(selection(CHILD, (KEY,)), selection(other, (SECOND_KEY,))),
    )
    with pytest.raises(CatalogDefinitionError, match="incompatible extension selections"):
        CatalogLock.create(catalog, FORMULA, implementation=SECOND)
    catalog = make_catalog(
        tmp_path, mixed=True, selections=(selection(CHILD, (KEY,)), selection(other, (KEY,)))
    )
    lock = CatalogLock.create(catalog, FORMULA, implementation=SECOND)
    assert [row["implementations"] for row in json.loads(lock.to_json())["extensions"]] == [
        [SECOND, CHILD],
        [SECOND, other],
    ]


def test_disjoint_sibling_action_selections_do_not_conflict(tmp_path):
    other = "catalog:demo/implementation/other-child@1"
    catalog = make_catalog(
        tmp_path,
        mixed=True,
        other_collection=True,
        selections=(
            selection(CHILD, (KEY,)),
            action_selection(other, "other-check", (OTHER_KEY,)),
        ),
    )
    lock = CatalogLock.create(catalog, FORMULA, implementation=SECOND)
    rows = json.loads(lock.to_json())["extensions"]
    assert [(row["action"], row["target"]) for row in rows] == [
        ("check", TARGET),
        ("other-check", OTHER_TARGET),
    ]
    one_sided = make_catalog(
        tmp_path,
        mixed=True,
        other_collection=True,
        selections=(selection(CHILD, (KEY,)),),
    )
    lock = CatalogLock.create(one_sided, FORMULA, implementation=SECOND)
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


def test_profile_choice_gates_implementation_choice(tmp_path):
    catalog = make_catalog(
        tmp_path,
        selections=(selection(PROFILE, (KEY,)), selection(FIRST, (SECOND_KEY,))),
    )
    with pytest.raises(CatalogDefinitionError, match="exceed"):
        CatalogLock.create(catalog, FORMULA, implementation=FIRST)
    allowed = make_catalog(
        tmp_path, selections=(selection(PROFILE, (KEY,)), selection(FIRST, (KEY,)))
    )
    row = json.loads(CatalogLock.create(allowed, FORMULA, implementation=FIRST).to_json())[
        "extensions"
    ][0]
    assert row["owners"] == [PROFILE, FIRST]
    assert [item["key"] for item in row["collections"]] == [KEY]


def test_offline_preflight_skips_executable_and_provider_for_unselected_transport(
    tmp_path, monkeypatch
):
    from pyxsd.providers import ProviderRegistry

    def unselected(*args, **kwargs):
        pytest.fail("checked an unselected executable or provider")

    catalog = make_catalog(
        tmp_path, selections=(selection(CHILD, (SECOND_KEY,)),), external_alternative=True
    )
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: ())
    registry.register(catalog.get("catalog:demo/provider/external@1"), unselected)
    monkeypatch.setattr(shutil, "which", unselected)
    report = FormulaPreflight(
        catalog, VerifiedResourceStore(ResourceCache(tmp_path / "cache")), providers=registry
    ).check(FORMULA, transport="in-process")
    assert [item.implementation_id for item in report.modes] == [FIRST]
    assert [item.provider_id for item in report.providers] == ["catalog:demo/provider/p@1"]
    assert REQUIREMENT not in {item.requirement_id for item in report.candidates}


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
def test_strict_version_3_evidence(tmp_path, path, bad, pointer):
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
    catalog = make_catalog(
        tmp_path, remote_grammar=True, selections=(selection(CHILD, (SECOND_KEY,)),)
    )
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    for identity, contents in ((GRAMMAR, XSD.encode()), (DATA, EXTRA)):
        record = catalog.get(identity)
        assert isinstance(record, ResourceRecord)
        store.put(record, ResourceData(str(record.url), contents), provenance=record.provenance)
    resolved = resolve_formula(catalog, FORMULA)
    plain = tmp_path / "plain.tar.zst"
    extended = tmp_path / "extended.tar.zst"
    plain_index = build_bundle(resolved, store, plain, catalog=catalog, implementation=FIRST)
    extended_index = build_bundle(resolved, store, extended, catalog=catalog, implementation=SECOND)
    assert {item.resource_id for item in plain_index.resources} == {GRAMMAR}
    assert {item.resource_id for item in extended_index.resources} == {GRAMMAR, DATA}
    lock = CatalogLock.create(catalog, FORMULA, implementation=SECOND)
    destination = VerifiedResourceStore(ResourceCache(tmp_path / "imported"))
    policy = CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=destination)
    import_bundle(extended, store=destination, catalog=catalog, lock=lock)
    assert {str(item.record_id) for item in lock.resolve(catalog, policy=policy).resources} == {
        GRAMMAR,
        DATA,
    }
    trimmed = tmp_path / "trimmed.tar.zst"
    build_bundle(
        resolved, store, trimmed, catalog=catalog, implementation=SECOND, extension_policy="off"
    )
    with pytest.raises(BundleError, match="does not carry locked resource"):
        import_bundle(trimmed, store=destination, catalog=catalog, lock=lock)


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
        implementation=FIRST,
        extension_policy=ExtensionPolicy(collections=(KEY,), extension_validation="enforce"),
    )
    (row,) = json.loads(lock.to_json())["extensions"]
    assert row["rules"].count("demo:svg@1#rule:direct:multi-rule") == 1
    assert len(row["rules"]) == len(set(row["rules"]))
    lock.verify(catalog)
