from dataclasses import FrozenInstanceError

import pytest

from pyxsd.dtd.model import (
    AttributeDeclaration,
    ContentModel,
    DeclarationSet,
    DoctypeInfo,
    DTDDependency,
    DTDReference,
    DTDSource,
    ElementDeclaration,
    EntityDeclaration,
    NotationDeclaration,
)
from pyxsd.locations import IssueLocation


def test_declarations_preserve_lexical_identity_and_first_declaration():
    source = DTDSource("file:///grammar.dtd", "external", IssueLocation("grammar.dtd", ()))
    first = ElementDeclaration("p:root", ContentModel("empty"), source)
    duplicate = ElementDeclaration("p:root", ContentModel("any"), source)
    other = ElementDeclaration("q:root", ContentModel("mixed"), source)
    required = AttributeDeclaration("p:root", "id", "ID", "required", source)
    optional = AttributeDeclaration("p:root", "id", "CDATA", "implied", source)
    general = EntityDeclaration("asset", "general", "internal", source, value="text")
    parameter = EntityDeclaration("asset", "parameter", "internal", source, value="grammar")
    notation = NotationDeclaration("media", source, system_id="media")
    events = (first, duplicate, other, required, optional, general, parameter, notation)

    declarations = DeclarationSet(events)

    assert declarations.events == events
    assert list(declarations.elements.items()) == [("p:root", first), ("q:root", other)]
    assert list(declarations.attributes.items()) == [(("p:root", "id"), required)]
    assert list(declarations.entities.items()) == [
        (("general", "asset"), general),
        (("parameter", "asset"), parameter),
    ]
    assert list(declarations.notations.items()) == [("media", notation)]
    assert not hasattr(declarations, "root")
    assert not hasattr(declarations, "start")
    with pytest.raises(TypeError):
        declarations.elements["p:root"] = duplicate
    with pytest.raises(FrozenInstanceError):
        first.name = "different"


def test_dependency_edges_keep_separate_authored_references_to_same_resource():
    first = DTDReference("parameter", "part.dtd", base_uri="file:///grammar.dtd")
    second = DTDReference("parameter", "./part.dtd", base_uri="file:///grammar.dtd")
    edges = (
        DTDDependency(first, "file:///part.dtd", "part.dtd", "schema", "a" * 64),
        DTDDependency(second, "file:///part.dtd", "part.dtd", "schema", "a" * 64),
    )
    assert DeclarationSet((), edges).dependencies == edges
    assert edges[0].reference.system_id == "part.dtd"
    assert edges[1].reference.system_id == "./part.dtd"
    assert edges[0].canonical_uri == edges[1].canonical_uri


def test_content_particles_keep_name_order_and_occurrences():
    optional = ContentModel("name", occurrence="optional", name="p:a")
    repeated = ContentModel("name", occurrence="one-or-more", name="p:b")
    sequence = ContentModel("sequence", children=(optional, repeated))
    choice = ContentModel("choice", occurrence="zero-or-more", children=(sequence, optional))
    assert choice.children[0].children == (optional, repeated)
    assert choice.children[0].occurrence == "one"
    assert choice.children[1].name == "p:a"


@pytest.mark.parametrize(
    ("type_name", "default_kind", "values", "default"),
    [
        ("CDATA", "implied", (), None),
        ("ID", "required", (), None),
        ("IDREF", "implied", (), None),
        ("IDREFS", "implied", (), None),
        ("ENTITY", "implied", (), None),
        ("ENTITIES", "implied", (), None),
        ("NMTOKEN", "fixed", (), "a"),
        ("NMTOKENS", "default", (), "a b"),
        ("ENUMERATION", "default", ("a", "b"), "b"),
        ("NOTATION", "fixed", ("media",), "media"),
    ],
)
def test_attribute_retains_grammar_type_and_default(type_name, default_kind, values, default):
    source = DTDSource("file:///instance.xml", "internal")
    declaration = AttributeDeclaration(
        "p:root", "p:attr", type_name, default_kind, source, values, default
    )
    assert (declaration.type, declaration.default_kind) == (type_name, default_kind)
    assert declaration.values == values
    assert declaration.default == default
    assert declaration.source.subset == "internal"


def test_doctype_and_entities_preserve_authored_identifiers():
    source = DTDSource("file:///instance.xml", "internal")
    doctype = DoctypeInfo("p:root", "vocabulary.dtd", "-//Example//DTD Vocabulary//EN", True)
    parsed = EntityDeclaration("part", "general", "external-parsed", source, system_id="part.xml")
    unparsed = EntityDeclaration(
        "asset", "general", "unparsed", source, system_id="asset.bin", notation="media"
    )
    assert doctype.name == "p:root"
    assert doctype.system_id == "vocabulary.dtd"
    assert doctype.public_id == "-//Example//DTD Vocabulary//EN"
    assert doctype.has_internal_subset
    assert parsed.system_id == "part.xml"
    assert parsed.notation is None
    assert unparsed.notation == "media"
