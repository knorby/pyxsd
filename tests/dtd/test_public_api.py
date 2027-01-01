"""The package root is the supported import path for standalone DTDs."""

import inspect
from io import StringIO
from pathlib import Path

from pyxsd import dtd


def test_public_imports_and_reference():
    expected = {
        "AttributeDeclaration",
        "ContentModel",
        "DTDAttributeValue",
        "DTDDeclaration",
        "DTDDependency",
        "DTDDocument",
        "DTDError",
        "DTDIncompleteError",
        "DTDInputError",
        "DTDLimitError",
        "DTDLimits",
        "DTDReference",
        "DTDSchema",
        "DTDSource",
        "DTDSyntaxError",
        "DeclarationSet",
        "DoctypeInfo",
        "ElementDeclaration",
        "EntityDeclaration",
        "NotationDeclaration",
        "validate",
        "validate_candidate",
    }
    assert set(dtd.__all__) == expected
    for name in expected - {"DTDDeclaration"}:
        assert inspect.getdoc(getattr(dtd, name)), name
    assert ":raises " in inspect.getdoc(dtd.validate)
    assert ":raises " in inspect.getdoc(dtd.DTDSchema.compile)
    assert '"pyxsd.dtd",' in (Path(__file__).parents[2] / "docs/conf.py").read_text()


def test_document_and_candidate_from_public_api():
    schema = dtd.DTDSchema.compile(StringIO("<!ELEMENT doc EMPTY>"))
    result = dtd.validate(StringIO("<!DOCTYPE doc [<!ELEMENT doc EMPTY>]><doc/>"))
    assert isinstance(result, dtd.DTDDocument)
    assert isinstance(result.declarations.elements["doc"], dtd.ElementDeclaration)
    assert not dtd.validate_candidate(schema, result.to_xdm()).has_errors
    assert result.to_string() == "<doc/>"
