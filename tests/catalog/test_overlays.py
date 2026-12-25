"""Explicit profile edits and their canonical TOML evidence."""

import hashlib
import sys
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from pyxsd.catalog import (
    ActionSpec,
    Catalog,
    CatalogConflict,
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    CatalogSettings,
    FileCatalogSource,
    ManifestProvenance,
    ProfileRecord,
)
from pyxsd.catalog.overlays import (
    AddAction,
    ProfileOverlay,
    RemoveAction,
    ReplaceAction,
    ResolvedProfile,
)
from pyxsd.catalog.settings import CatalogLayer, FetchMode
from pyxsd.schemaless import from_toml

BASE = "catalog:demo/profile/invoice@1"


def _step(action_id):
    return ActionSpec(action_id, "validate", {"schema": "schema/invoice@1"})


def _profile(*actions, **kwargs):
    return ProfileRecord(
        "demo", "invoice", "1", source_format="format/doc", actions=actions, **kwargs
    )


def test_named_overlay_rewrites_action_array_explicitly():
    profile = _profile(
        _step("ubl"),
        _step("gate"),
        description="Validate an invoice",
        bindings=("input",),
        outputs=("report",),
        metadata={"priority": 1},
        extension_data={"demo": {"mode": "strict"}},
        provenance=ManifestProvenance(
            "source",
            sha256="0" * 64,
            manifest_revision="r1",
            manifest_id="demo/invoice",
        ),
    )
    replacement = ActionSpec("gate", "gate", {"require": ["rules"]})
    operations = [
        AddAction(_step("rules"), after="ubl"),
        AddAction(_step("domain"), before="rules"),
        ReplaceAction("gate", replacement),
    ]
    overlay = ProfileOverlay(str(profile.id), operations, overlay_id="invoice-strict")
    snapshot = tuple(operations)
    operations.clear()
    resolved = overlay.apply(profile)
    assert [a.id for a in resolved.actions] == ["ubl", "domain", "rules", "gate"]
    assert resolved.base_id == profile.id
    assert resolved.overlay_sha256 == hashlib.sha256(overlay.canonical_bytes()).hexdigest()
    assert overlay.base_id == CatalogId.parse(BASE)
    assert overlay.operations == snapshot
    assert resolved.overlay_id == "invoice-strict"
    assert resolved.actions[-1] == replacement
    assert resolved.actions == resolved.profile.actions
    assert resolved.profile is not profile
    assert resolved.profile.id == profile.id
    assert resolved.profile.source_format == profile.source_format
    assert resolved.profile.description == profile.description
    assert resolved.profile.extension_data == profile.extension_data
    assert resolved.profile.bindings == profile.bindings
    assert resolved.profile.outputs == profile.outputs
    assert resolved.profile.metadata == profile.metadata
    assert resolved.profile.provenance is resolved.provenance is profile.provenance
    assert [a.id for a in profile.actions] == ["ubl", "gate"]


@pytest.mark.parametrize("operations", ["duplicate", "missing-anchor", "invalidated-anchor"])
def test_invalid_overlay_fails(operations):
    profile = _profile(_step("ubl"), _step("rules"))
    edits, expected = {
        "duplicate": (
            (AddAction(_step("rules")),),
            "overlay 'edit' operation 0 (add) adds duplicate action ID 'rules'",
        ),
        "missing-anchor": (
            (AddAction(_step("domain"), before="gone"),),
            "overlay 'edit' operation 0 (add) anchors on unknown action ID 'gone'",
        ),
        "invalidated-anchor": (
            (RemoveAction("rules"), AddAction(_step("domain"), after="rules")),
            "overlay 'edit' operation 1 (add) anchors on unknown action ID 'rules'",
        ),
    }[operations]
    with pytest.raises(CatalogConflict) as caught:
        ProfileOverlay(profile.id, edits, overlay_id="edit").apply(profile)
    assert str(caught.value) == expected
    assert [a.id for a in profile.actions] == ["ubl", "rules"]


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        (lambda: RemoveAction("nested"), "operation 0 (remove) removes unknown action ID 'nested'"),
        (
            lambda: ReplaceAction("nested", _step("nested")),
            "operation 0 (replace) replaces unknown action ID 'nested'",
        ),
    ],
)
def test_only_top_level_targets_can_be_removed_or_replaced(operation, expected):
    group = ActionSpec("group", "group", {"actions": (_step("nested"),)})
    profile = _profile(group)
    with pytest.raises(CatalogConflict) as caught:
        ProfileOverlay(BASE, [operation()], overlay_id="edit").apply(profile)
    assert str(caught.value) == f"overlay 'edit' {expected}"


def test_unanchored_add_appends_and_later_actions_see_that_id():
    profile = _profile(_step("ubl"))
    edits = [AddAction(_step("first")), AddAction(_step("second"), after="first")]
    resolved = ProfileOverlay(BASE, edits, overlay_id="edit").apply(profile)
    assert [a.id for a in resolved.actions] == ["ubl", "first", "second"]
    assert resolved.provenance is None


def test_rebuilt_profile_rejects_duplicate_nested_ids_with_the_definition_cause():
    profile = _profile(_step("ubl"))
    group = ActionSpec("group", "group", {"actions": (_step("ubl"),)})
    with pytest.raises(CatalogConflict) as caught:
        ProfileOverlay(BASE, [AddAction(group)], overlay_id="edit").apply(profile)
    assert (
        str(caught.value)
        == "overlay 'edit' produces an invalid profile: actions contains duplicate action ID 'ubl'"
    )
    assert isinstance(caught.value.__cause__, CatalogDefinitionError)
    assert caught.value.__cause__.path == ("actions", 1, "actions", 0)


def test_apply_requires_a_profile_of_the_targeted_revision():
    overlay = ProfileOverlay(BASE[:-1] + "2", (), overlay_id="edit")
    with pytest.raises(TypeError, match=r"^apply\(\) requires a ProfileRecord$"):
        overlay.apply(BASE)
    with pytest.raises(CatalogConflict) as caught:
        overlay.apply(_profile())
    for text in ("edit", BASE, BASE[:-1] + "2"):
        assert text in str(caught.value)


@pytest.fixture
def manifest_source(tmp_path):
    path = tmp_path / "demo.toml"
    path.write_text(
        """
catalog_version = 1
manifest_id = "overlays/demo"
namespace = "demo"
manifest_revision = "r1"

[formats.doc]
revision = "1"
representation = "xdm-document"

[profiles.invoice]
revision = "1"
source_format = "format/doc@1"
actions = [
  {id = "ubl", kind = "validate", schema = "schema/invoice@1"},
  {id = "rules", kind = "validate", schema = "schema/invoice@1"},
]
""",
        encoding="utf-8",
    )
    return FileCatalogSource(path)


def test_layered_settings_leave_manifest_actions_intact(manifest_source):
    layer = CatalogLayer(
        aliases={"catalog:demo/profile/current": BASE},
        mirrors={"https://origin.invalid": "https://mirror.invalid"},
        provider_paths=("providers",),
        cache_root="cache",
        fetch_mode=FetchMode.ON_DEMAND,
    )
    effective = CatalogSettings.layer(project=layer).settings
    catalog = Catalog.load([manifest_source], settings=effective)
    assert catalog.get(BASE).actions == (_step("ubl"), _step("rules"))


def test_remove_is_explicit_and_leaves_catalog_record_intact(manifest_source):
    catalog = Catalog.load([manifest_source])
    base = catalog.get(BASE)
    resolved = ProfileOverlay(BASE, [RemoveAction("rules")], overlay_id="without-rules").apply(base)
    assert resolved.actions == (_step("ubl"),)
    assert catalog.get(BASE) is base
    assert base.actions == (_step("ubl"), _step("rules"))


def test_canonical_toml_bytes_and_native_round_trip():
    group = ActionSpec("group", "group", {"actions": (_step("child"),)})
    overlay = ProfileOverlay(
        BASE,
        [AddAction(group, before="old"), RemoveAction("old"), ReplaceAction("last", _step("last"))],
        overlay_id="named",
    )
    expected = (
        b'base_profile_id = "catalog:demo/profile/invoice@1"\n'
        b'operations = [{action = {id = "group", kind = "group", values = {actions = '
        b'[{id = "child", kind = "validate", values = {schema = "schema/invoice@1"}}]}}, '
        b'before = "old", kind = "add"}, {action_id = "old", kind = "remove"}, '
        b'{action = {id = "last", kind = "validate", values = {schema = "schema/invoice@1"}}, '
        b'action_id = "last", kind = "replace"}]\n'
    )
    assert overlay.canonical_bytes() == expected
    assert overlay.sha256 == hashlib.sha256(expected).hexdigest()
    assert from_toml(overlay.canonical_bytes()).to_data() == {
        "base_profile_id": BASE,
        "operations": [
            {
                "kind": "add",
                "before": "old",
                "action": {
                    "id": "group",
                    "kind": "group",
                    "values": {
                        "actions": [
                            {
                                "id": "child",
                                "kind": "validate",
                                "values": {"schema": "schema/invoice@1"},
                            }
                        ]
                    },
                },
            },
            {"kind": "remove", "action_id": "old"},
            {
                "kind": "replace",
                "action_id": "last",
                "action": {
                    "id": "last",
                    "kind": "validate",
                    "values": {"schema": "schema/invoice@1"},
                },
            },
        ],
    }


def test_digest_uses_base_revision_and_operation_order_but_not_overlay_name():
    operations = [RemoveAction("first"), AddAction(_step("next"), after="last")]
    original = ProfileOverlay(BASE, operations, overlay_id="original")
    assert original.sha256 == ProfileOverlay(BASE, operations, overlay_id="renamed").sha256
    assert original.sha256 != ProfileOverlay(BASE, operations[::-1], overlay_id="original").sha256
    assert (
        original.sha256 != ProfileOverlay(BASE[:-1] + "2", operations, overlay_id="original").sha256
    )
    assert from_toml(original.canonical_bytes()).to_data()["operations"][1]["after"] == "last"


@pytest.mark.parametrize(
    ("left", "right", "left_bytes", "right_bytes"),
    [
        (
            datetime(2026, 12, 6, tzinfo=UTC),
            datetime(2026, 12, 6),
            b"2026-12-06T00:00:00Z",
            b"2026-12-06T00:00:00",
        ),
        (-0.0, 0.0, b"-0.0", b"0.0"),
    ],
)
def test_canonical_toml_keeps_native_distinctions(left, right, left_bytes, right_bytes):
    def encode(value):
        step = ActionSpec(
            "step",
            "validate",
            {"schema": "schema/invoice@1", "options": {"item": [value, "\u00e9"]}},
        )
        return ProfileOverlay(BASE, [AddAction(step)], overlay_id="edit").canonical_bytes()

    assert encode(left) != encode(right)
    assert b"item = [" + left_bytes + ', "\u00e9"]'.encode() in encode(left)
    assert b"item = [" + right_bytes + ', "\u00e9"]'.encode() in encode(right)


def test_canonical_toml_has_no_overlay_depth_budget():
    action = _step("leaf")
    depth = sys.getrecursionlimit()
    for index in range(depth):
        action = ActionSpec(f"group-{index}", "group", {"actions": (action,)})
    canonical = ProfileOverlay(BASE, [AddAction(action)], overlay_id="deep").canonical_bytes()
    assert canonical.count(b'kind = "group"') == depth
    assert b'id = "leaf", kind = "validate"' in canonical


def test_empty_overlay_and_frozen_value_objects():
    class Text(str):
        def __str__(self):
            return "not the underlying token"

    step = _step("step")
    overlay = ProfileOverlay(CatalogId.parse(BASE), [], overlay_id=Text("edit"))
    profile = _profile(step)
    result = overlay.apply(profile)
    assert (result.overlay_id, result.actions) == ("edit", (step,))
    assert type(overlay.overlay_id) is str
    assert result.profile is not profile
    assert from_toml(overlay.canonical_bytes()).to_data()["operations"] == []
    add = AddAction(step, before=Text("first"))
    remove = RemoveAction(Text("step"))
    replacement = ReplaceAction(Text("step"), step)
    assert (add, remove, replacement) == (
        AddAction(_step("step"), before="first"),
        RemoveAction("step"),
        ReplaceAction("step", _step("step")),
    )
    assert type(add.before) is type(remove.action_id) is type(replacement.action_id) is str
    assert type(AddAction(step, after=Text("last")).after) is str
    for value, field in (
        (add, "before"),
        (remove, "action_id"),
        (replacement, "action"),
        (overlay, "operations"),
        (result, "actions"),
    ):
        assert not hasattr(value, "__dict__")
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, ())
    with pytest.raises(TypeError, match=r"ProfileOverlay\.apply"):
        ResolvedProfile()


@pytest.mark.parametrize(
    ("make", "field", "message"),
    [
        (
            lambda: AddAction(_step("a"), before=1),
            "before",
            "before at position 0 must be a string",
        ),
        (
            lambda: AddAction(_step("a"), after="_bad"),
            "after",
            "invalid after at position 0: '_bad'",
        ),
        (
            lambda: ReplaceAction(1, _step("a")),
            "action_id",
            "action_id at position 0 must be a string",
        ),
        (lambda: RemoveAction("a b"), "action_id", "invalid action_id at position 1: 'a b'"),
        (
            lambda: ProfileOverlay(BASE, (), overlay_id=1),
            "overlay_id",
            "overlay_id at position 0 must be a string",
        ),
        (
            lambda: ProfileOverlay(BASE, (), overlay_id="!"),
            "overlay_id",
            "invalid overlay_id at position 0: '!'",
        ),
    ],
)
def test_overlay_tokens_keep_identity_messages_and_add_field_paths(make, field, message):
    with pytest.raises(CatalogIdentityError) as caught:
        make()
    assert caught.value.path == (field,)
    assert isinstance(caught.value.__cause__, CatalogIdentityError)
    assert caught.value.__cause__.path == ()
    assert str(caught.value) == str(caught.value.__cause__) == message


@pytest.mark.parametrize(
    ("make", "field"),
    [
        (lambda: AddAction(5), "action"),
        (lambda: AddAction("validate"), "action"),
        (lambda: ProfileOverlay(BASE, "x", overlay_id="x"), "operations"),
        (lambda: ProfileOverlay(BASE, [RemoveAction("a"), 5], overlay_id="x"), "operations"),
        (
            lambda: ProfileOverlay(BASE.replace("/profile/", "/format/"), (), overlay_id="x"),
            "base_id",
        ),
        (lambda: ReplaceAction("a", {"id": "a"}), "action"),
        (lambda: AddAction(_step("a"), before="b", after="c"), None),
        (lambda: ReplaceAction("a", _step("b")), None),
    ],
)
def test_native_definition_errors_name_the_operand(make, field):
    with pytest.raises(CatalogDefinitionError) as caught:
        make()
    assert caught.value.path[:1] == (() if field is None else (field,))


def test_invalid_operation_names_the_array_index():
    with pytest.raises(CatalogDefinitionError) as caught:
        ProfileOverlay(BASE, [RemoveAction("a"), {"kind": "remove"}], overlay_id="x")
    assert caught.value.path == ("operations", 1)


def test_overlay_stores_the_same_operation_snapshot_it_validates():
    operation = RemoveAction("rules")

    class ChangingOperations(list):
        def __iter__(self):
            snapshot = self[:]
            self[:] = [None]
            return iter(snapshot)

    overlay = ProfileOverlay(BASE, ChangingOperations([operation]), overlay_id="snapshot")
    assert overlay.operations == (operation,)
    assert overlay.apply(_profile(_step("rules"))).actions == ()


@pytest.mark.parametrize("base_id", ["profile/invoice@1", BASE.split("@")[0], 1])
def test_base_identity_must_be_absolute_and_versioned(base_id):
    with pytest.raises(CatalogIdentityError) as caught:
        ProfileOverlay(base_id, (), overlay_id="x")
    assert caught.value.path == ("base_id",)
    assert isinstance(caught.value.__cause__, CatalogIdentityError)
    assert str(caught.value) == str(caught.value.__cause__)


@pytest.mark.parametrize(
    ("make", "argument"),
    [
        (lambda: ProfileOverlay(1, None, overlay_id="x"), "operations"),
        (lambda: ProfileOverlay(BASE, (), overlay_id=None), "overlay_id"),
        (lambda: ProfileOverlay(object(), (), overlay_id=None), "base_id"),
        (lambda: ProfileOverlay(BASE, [1, object()], overlay_id="x"), "operations"),
        (lambda: AddAction(_step("a"), before=b"id"), "before"),
        (lambda: AddAction(1, before="_bad", after={"bad": None}), "after"),
        (lambda: AddAction(None, before=b"id"), "action"),
        (lambda: ReplaceAction("_bad", object()), "action"),
        (lambda: RemoveAction({"bad"}), "action_id"),
    ],
)
def test_non_native_defects_win_in_argument_order(make, argument):
    with pytest.raises(TypeError, match=argument):
        make()


@pytest.mark.parametrize(
    ("make", "error", "path"),
    [
        (lambda: ProfileOverlay(1, (), overlay_id="x"), CatalogIdentityError, ("base_id",)),
        (
            lambda: ProfileOverlay("relative", "x", overlay_id="!"),
            CatalogIdentityError,
            ("base_id",),
        ),
        (
            lambda: ProfileOverlay(BASE, "x", overlay_id="!"),
            CatalogDefinitionError,
            ("operations",),
        ),
        (lambda: AddAction(1, before="_bad"), CatalogDefinitionError, ("action",)),
        (
            lambda: AddAction(_step("a"), before="_bad", after="ok"),
            CatalogIdentityError,
            ("before",),
        ),
        (lambda: ReplaceAction("_bad", 1), CatalogIdentityError, ("action_id",)),
    ],
)
def test_catalog_defects_follow_field_order_after_argument_pass(make, error, path):
    with pytest.raises(error) as caught:
        make()
    assert caught.value.path == path
