from dataclasses import FrozenInstanceError, replace
from datetime import date
from enum import Enum

import pytest

from pyxsd.catalog import (
    CatalogDefinitionError,
    CatalogId,
    CatalogIdentityError,
    CatalogKind,
    CatalogRef,
)


class Text(str):
    def __str__(self):
        raise AssertionError("use the string value, not a subclass override")


def test_kind_members_and_manifest_table_names():
    assert issubclass(CatalogKind, Enum)
    assert [(kind.name, kind.value, kind.plural) for kind in CatalogKind] == [
        ("RESOURCE", "resource", "resources"),
        ("SCHEMA", "schema", "schemas"),
        ("FORMAT", "format", "formats"),
        ("PROFILE", "profile", "profiles"),
        ("TRANSFORM", "transform", "transforms"),
        ("PROVIDER", "provider", "providers"),
        ("FORMULA", "formula", "formulas"),
        ("REQUIREMENT", "requirement", "requirements"),
    ]


def test_canonical_id_round_trip():
    spelling = "catalog:pyxsd-catalog/schema/UBL-invoice_2@2.3"
    identity = CatalogId.parse(Text(spelling))
    assert (identity.namespace, identity.kind, identity.name, identity.revision) == (
        "pyxsd-catalog",
        CatalogKind.SCHEMA,
        "UBL-invoice_2",
        "2.3",
    )
    assert str(identity) == spelling
    assert CatalogId.parse(str(identity)) == identity
    assert hash(identity) == hash(CatalogId.parse(spelling))
    assert not hasattr(identity, "__dict__")
    with pytest.raises(FrozenInstanceError, match="name"):
        identity.name = "other"


@pytest.mark.parametrize(
    ("value", "part", "position"),
    [
        ("schema/latest", "prefix", 0),
        ("Catalog:x/schema/n@1", "prefix", 0),
        ("catalog:", "namespace", 8),
        ("catalog:x", "kind", 9),
        ("catalog:/schema/n@1", "namespace", 8),
        ("catalog:x:/schema/n@1", "namespace", 9),
        ("catalog:x/unknown/n@1", "kind", 10),
        ("catalog:x/Schema/n@1", "kind", 10),
        ("catalog:x/schema", "name", 16),
        ("catalog:x/schema/@1", "name", 17),
        ("catalog:x/schema/-n@1", "name", 17),
        ("catalog:x/schema/n", "revision", 18),
        ("catalog:x/schema/n@", "revision", 19),
        ("catalog:x/schema/a/b@1", "name", 18),
        ("catalog:x/schema/n@bad rev", "revision", 22),
        ("catalog:x/schema/n@1@2", "revision", 20),
        ("catalog:x/schema/na\u00efve@1", "name", 19),
        ("catalog:x/schema/n@1\n", "revision", 20),
    ],
)
def test_invalid_canonical_id_names_the_part_and_character_position(value, part, position):
    with pytest.raises(CatalogIdentityError, match=rf"{part}.*position {position}\b"):
        CatalogId.parse(value)


@pytest.mark.parametrize(
    ("value", "default_namespace", "revision", "relative"),
    [
        ("catalog:x/schema/latest@1", None, "1", False),
        ("catalog:x/schema/latest", None, None, False),
        ("schema/latest@1", Text("x"), "1", True),
        ("schema/latest", "x", None, True),
    ],
)
def test_refs_preserve_identity_and_spelling(value, default_namespace, revision, relative):
    ref = CatalogRef.parse(Text(value), default_namespace=default_namespace)
    assert (ref.namespace, ref.kind, ref.name, ref.revision) == (
        "x",
        CatalogKind.SCHEMA,
        "latest",
        revision,
    )
    assert str(ref) == value
    assert ref.relative is relative
    assert hash(ref) == hash(CatalogRef.parse(value, default_namespace=default_namespace))
    assert not hasattr(ref, "__dict__")
    with pytest.raises(FrozenInstanceError, match="name"):
        ref.name = "other"
    if revision is None:
        with pytest.raises(CatalogIdentityError, match="revision"):
            ref.to_id()
    else:
        identity = ref.to_id()
        assert identity == CatalogId.parse("catalog:x/schema/latest@1")
        assert ref != identity


@pytest.mark.parametrize(
    ("value", "default_namespace", "part"),
    [
        ("schema/latest", None, "default_namespace"),
        ("schema/latest", "", "default_namespace"),
        ("schema/latest", "x/y", "default_namespace"),
        ("schema/latest", 2, "default_namespace"),
        ("schema", "x", "name"),
        ("/latest", "x", "kind"),
        ("schema/latest@", "x", "revision"),
        ("catalog:x/schema/latest@bad rev", "x", "revision"),
    ],
)
def test_invalid_ref_names_the_part(value, default_namespace, part):
    with pytest.raises(CatalogIdentityError, match=part):
        CatalogRef.parse(value, default_namespace=default_namespace)


def test_relative_reference_rejects_non_native_default_namespace():
    with pytest.raises(TypeError, match="default_namespace"):
        CatalogRef.parse("schema/latest", default_namespace=b"x")


@pytest.mark.parametrize("parse", [CatalogId.parse, CatalogRef.parse])
@pytest.mark.parametrize("value", [42, b"schema/n", None])
def test_parse_requires_text(parse, value):
    with pytest.raises(TypeError, match=r"value.*string"):
        parse(value)


@pytest.mark.parametrize("identity_type", [CatalogId, CatalogRef])
def test_direct_construction_stores_plain_strings(identity_type):
    identity = identity_type(Text("x"), CatalogKind.SCHEMA, Text("latest"), Text("1"))
    assert all(
        type(value) is str for value in (identity.namespace, identity.name, identity.revision)
    )
    assert str(identity) == "catalog:x/schema/latest@1"
    absolute = CatalogRef("x", CatalogKind.SCHEMA, Text("latest"), None)
    assert str(absolute) == "catalog:x/schema/latest"
    assert absolute.relative is False


def test_direct_absolute_unversioned_reference_prints_its_namespace():
    ref = CatalogRef("demo", CatalogKind.SCHEMA, "root", None)
    assert str(ref) == "catalog:demo/schema/root"
    with pytest.raises(CatalogIdentityError, match="revision"):
        ref.to_id()


@pytest.mark.parametrize(
    ("value", "default_namespace", "revision"),
    [("schema/root@1", "demo", "1"), ("schema/root", "demo", None)],
)
def test_replace_keeps_a_parsed_relative_reference_relative(value, default_namespace, revision):
    ref = CatalogRef.parse(value, default_namespace=default_namespace)
    for changed in (replace(ref, name="other"), replace(ref, revision=revision)):
        assert changed.relative is True
        assert str(changed) == "schema/" + changed.name + (
            "" if changed.revision is None else "@" + changed.revision
        )
    absolute = replace(ref, relative=False)
    assert absolute.relative is False
    assert absolute == ref
    assert hash(absolute) == hash(ref)
    assert str(absolute) == f"catalog:demo/schema/{absolute.name}" + (
        "" if revision is None else f"@{revision}"
    )


def test_absolute_unversioned_text_round_trips():
    for text in ("catalog:x/schema/latest", "catalog:x/schema/latest@1"):
        ref = CatalogRef.parse(text)
        assert str(ref) == text
        assert CatalogRef.parse(str(ref)) == ref


def test_relative_flag_is_an_exact_bool():
    ref = CatalogRef.parse("schema/root@1", default_namespace="demo")
    for value in ("yes", 1, None):
        with pytest.raises(TypeError, match="relative"):
            replace(ref, relative=value)


def test_malformed_absolute_reference_reports_the_real_token_and_position():
    with pytest.raises(CatalogIdentityError, match=r"revision.*position 22: 'bad rev'") as caught:
        CatalogRef.parse("catalog:x/schema/n@bad rev")
    assert "bad rev@0" not in caught.value.message
    assert caught.value.path == ()


@pytest.mark.parametrize("identity_type", [CatalogId, CatalogRef])
@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("namespace", "_leading", CatalogIdentityError),
        ("namespace", False, CatalogIdentityError),
        ("name", "", CatalogIdentityError),
        ("name", {"n": 1}, CatalogIdentityError),
        ("revision", "x/y", CatalogIdentityError),
        ("revision", date(2026, 12, 6), CatalogIdentityError),
        ("revision", ["1"], CatalogIdentityError),
        ("revision", 1.0, CatalogIdentityError),
        ("name", {"n": None}, TypeError),
        ("name", [b"n"], TypeError),
        ("name", {1: "n"}, TypeError),
        ("name", b"x", TypeError),
        ("kind", "schema", CatalogDefinitionError),
        ("kind", object(), TypeError),
    ],
)
def test_direct_construction_validates_fields(identity_type, field, value, error):
    identity = identity_type("x", CatalogKind.SCHEMA, "n", "1")
    with pytest.raises(error, match=field):
        replace(identity, **{field: value})


@pytest.mark.parametrize("kind", ["formula", "requirement"])
def test_every_record_kind_parses_in_version_1_identities(kind):
    spelling = f"catalog:demo/{kind}/bar-to-foo@1"
    assert str(CatalogId.parse(spelling)) == spelling
    assert str(CatalogRef.parse(spelling)) == spelling
    relative = CatalogRef.parse(f"{kind}/bar-to-foo@1", default_namespace="demo")
    assert relative.kind is CatalogKind(kind) and relative.relative is True
    assert str(relative) == f"{kind}/bar-to-foo@1"
    assert relative.to_id() == CatalogId.parse(spelling)
    alias = CatalogRef.parse(f"{kind}/bar-to-foo", default_namespace="demo")
    assert alias.revision is None and alias.relative is True


def test_direct_id_requires_revision():
    with pytest.raises(TypeError, match="revision"):
        CatalogId("x", CatalogKind.SCHEMA, "n", None)


@pytest.mark.parametrize("identity_type", [CatalogId, CatalogRef])
def test_direct_construction_checks_every_type_before_token_grammar(identity_type):
    with pytest.raises(TypeError, match="name"):
        identity_type(".", CatalogKind.SCHEMA, b"x", "1")
    with pytest.raises(TypeError, match="revision"):
        identity_type(".", CatalogKind.SCHEMA, "n", b"1")
    with pytest.raises(CatalogDefinitionError, match="kind"):
        identity_type(".", "schema", "n", "1")


@pytest.mark.parametrize("identity_type", [CatalogId, CatalogRef])
@pytest.mark.parametrize("revision", [b"1", bytearray(b"1"), {"1"}, str, object()])
def test_non_native_revision_takes_precedence_over_native_type_errors(identity_type, revision):
    with pytest.raises(TypeError, match="revision"):
        identity_type(1, "schema", "n", revision)


@pytest.mark.parametrize("identity_type", [CatalogId, CatalogRef])
def test_first_non_native_identity_argument_wins(identity_type):
    with pytest.raises(TypeError, match="kind"):
        identity_type(1, object(), "n", b"1")
    with pytest.raises(CatalogIdentityError, match="namespace"):
        identity_type(1, "schema", "n", "1")


def test_non_native_name_takes_precedence_over_invalid_relativity():
    with pytest.raises(TypeError, match="name"):
        CatalogRef(1, CatalogKind.SCHEMA, b"n", "1", relative=None)
    with pytest.raises(TypeError, match="relative"):
        CatalogRef(1, CatalogKind.SCHEMA, "n", "1", relative=None)


def test_reference_type_check_covers_an_unversioned_non_native_name():
    with pytest.raises(TypeError, match="name"):
        CatalogRef(".", CatalogKind.SCHEMA, [b"n"], None)


def test_cyclic_name_is_not_native_toml():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(TypeError, match="name"):
        CatalogId("x", CatalogKind.SCHEMA, cycle, "1")
