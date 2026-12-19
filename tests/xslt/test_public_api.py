"""Public signatures for the XSLT result API."""

from inspect import Parameter, signature

import pyxsd.xslt as xslt
from pyxsd import Document
from pyxsd.schemaless import JsonDocument
from pyxsd.xslt import (
    CompiledStylesheet,
    SerializationParameters,
    TransformationResult,
    XsltSerializationError,
    encode_xdm,
    serialize_xdm,
)

PUBLIC_EXPORTS = {
    "CompiledStylesheet",
    "ExecutionLimits",
    "ExtensionInstruction",
    "ExtensionSignature",
    "InspectionDiagnostic",
    "Message",
    "OutputPolicy",
    "PythonRuleContext",
    "PythonRules",
    "ResultEntry",
    "ResultShapeError",
    "SerializationParameters",
    "StylesheetInspection",
    "TransformationResult",
    "XsltDynamicError",
    "XsltExtensions",
    "XsltInspectionError",
    "XsltInvocationError",
    "XsltProcessor",
    "XsltSerializationError",
    "encode_xdm",
    "inspect_stylesheet",
    "no_args",
    "serialize_xdm",
    "xs_integer_to_integer",
}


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


def test_to_json_document_public_signature() -> None:
    method = signature(TransformationResult.to_json_document)
    assert tuple(method.parameters) == ("self", "uri")
    assert method.parameters["uri"] == Parameter(
        "uri", Parameter.KEYWORD_ONLY, default=None, annotation="str | None"
    )
    assert method.return_annotation == "JsonDocument"


def test_as_transform_public_signature() -> None:
    method = signature(CompiledStylesheet.as_transform)
    assert tuple(method.parameters) == ("self", "target_schema", "on_result")
    assert method.parameters["target_schema"] == Parameter(
        "target_schema", Parameter.KEYWORD_ONLY, annotation="Schema | RelaxNGSchema | None"
    )
    assert method.parameters["on_result"] == Parameter(
        "on_result",
        Parameter.KEYWORD_ONLY,
        default=None,
        annotation="Callable[[TransformationResult], None] | None",
    )
    assert method.return_annotation == "XsltDocumentTransform"


def test_json_document_keeps_a_separate_public_api() -> None:
    assert not issubclass(JsonDocument, Document)
    assert not hasattr(JsonDocument, "transform")
    assert not hasattr(JsonDocument, "as_json_transform")
    assert not hasattr(CompiledStylesheet, "as_json_transform")


def test_xslt_public_exports_expose_serialization_without_serializer_class() -> None:
    assert set(xslt.__all__) == PUBLIC_EXPORTS
    assert len(xslt.__all__) == len(PUBLIC_EXPORTS)
    assert "Serializer" not in xslt.__all__
    assert not hasattr(xslt, "Serializer")
    assert isinstance(SerializationParameters, type)
    from pyxsd.xslt.errors import XsltSerializationError as ErrorsSerializationError

    assert XsltSerializationError is ErrorsSerializationError


def test_xdm_serialization_public_signatures() -> None:
    for function, return_annotation in ((serialize_xdm, "str"), (encode_xdm, "bytes")):
        function_signature = signature(function)
        assert tuple(function_signature.parameters) == (
            "sequence",
            "parameters",
            "result_tree",
        )
        assert function_signature.parameters["sequence"] == Parameter(
            "sequence", Parameter.POSITIONAL_OR_KEYWORD, annotation="Iterable[XdmItem]"
        )
        assert function_signature.parameters["parameters"] == Parameter(
            "parameters",
            Parameter.POSITIONAL_OR_KEYWORD,
            default=None,
            annotation="SerializationParameters | Mapping[str, object] | None",
        )
        assert function_signature.parameters["result_tree"] == Parameter(
            "result_tree", Parameter.KEYWORD_ONLY, default=False, annotation="bool"
        )
        assert function_signature.return_annotation == return_annotation
