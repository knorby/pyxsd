"""Public signatures for the XSLT result API."""

from inspect import Parameter, signature

from pyxsd.xslt import CompiledStylesheet, TransformationResult


def test_to_document_public_signature() -> None:
    method = signature(TransformationResult.to_document)
    assert tuple(method.parameters) == ("self", "schema", "uri")
    assert method.parameters["schema"] == Parameter(
        "schema", Parameter.POSITIONAL_OR_KEYWORD, annotation="Schema | RelaxNGSchema | None"
    )
    assert method.parameters["uri"] == Parameter(
        "uri", Parameter.KEYWORD_ONLY, default=None, annotation="str | None"
    )
    assert method.return_annotation == "Document"


def test_as_transform_public_target_parameter() -> None:
    method = signature(CompiledStylesheet.as_transform)
    assert method.parameters["target_schema"] == Parameter(
        "target_schema", Parameter.KEYWORD_ONLY, annotation="Schema | RelaxNGSchema | None"
    )
