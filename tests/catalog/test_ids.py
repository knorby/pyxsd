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
    ]


def test_canonical_id_round_trip():
    spelling = "catalog:pyxsd.official/schema/UBL-invoice_2@2.3"
    identity = CatalogId.parse(Text(spelling))
    assert (identity.namespace, identity.kind, identity.name, identity.revision) == (
        "pyxsd.official",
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
    ("value", "default_namespace", "revision"),
    [
        ("catalog:x/schema/latest@1", None, "1"),
        ("schema/latest@1", Text("x"), "1"),
        ("schema/latest", "x", None),
    ],
)
def test_refs_preserve_identity_and_spelling(value, default_namespace, revision):
    ref = CatalogRef.parse(Text(value), default_namespace=default_namespace)
    assert (ref.namespace, ref.kind, ref.name, ref.revision) == (
        "x",
        CatalogKind.SCHEMA,
        "latest",
        revision,
    )
    assert str(ref) == value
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
        ("catalog:x/schema/latest", "x", "revision"),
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
    assert str(CatalogRef("x", CatalogKind.SCHEMA, "latest", None)) == "schema/latest"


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


def test_direct_id_requires_revision():
    with pytest.raises(TypeError, match="revision"):
        CatalogId("x", CatalogKind.SCHEMA, "n", None)


def test_cyclic_name_is_not_native_toml():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(TypeError, match="name"):
        CatalogId("x", CatalogKind.SCHEMA, cycle, "1")
