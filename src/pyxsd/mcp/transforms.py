"""Bounded transform recipes; normalization never executes code or imports names."""

import ast
import json
from typing import Annotated, Literal, overload

from pydantic import (
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pyxsd.xslt.errors import XsltSerializationError
from pyxsd.xslt.serialization import SerializationParameters, Serializer

from .config import Limits
from .contracts import FileRef, WireModel
from .errors import ToolError
from .safe_io import validate_paths

TransformName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class PythonTransformSpec(WireModel):
    kind: Literal["python"] = "python"
    source: Annotated[str, Field(min_length=1)]


class PipelineStep(WireModel):
    name: TransformName
    args: tuple[JsonValue, ...] = ()
    kwargs: dict[str, JsonValue] = Field(default_factory=dict)
    checkpoint: bool = False


class PipelineTransformSpec(WireModel):
    kind: Literal["pipeline"] = "pipeline"
    steps: Annotated[tuple[PipelineStep, ...], Field(min_length=1, max_length=32)]
    definitions: dict[TransformName, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def referenced_definitions(self) -> "PipelineTransformSpec":
        if self.definitions.keys() - {step.name for step in self.steps}:
            raise ValueError("Pipeline definitions must be referenced by a step")
        return self


class XsltTransformSpec(WireModel):
    """Declare a stylesheet, captured resources, and optional invocation overrides."""

    kind: Literal["xslt"] = "xslt"
    stylesheet: FileRef
    resources: tuple[FileRef, ...] = ()
    parameters: dict[str, str] = Field(default_factory=dict)
    static_parameters: dict[str, str] = Field(default_factory=dict)
    initial_template: str | None = None
    initial_mode: str | None = None
    output_uri: str | None = None
    method: Literal["xml", "xhtml", "html", "text", "json", "adaptive"] | None = None
    encoding: str | None = None
    indent: bool | None = None
    omit_xml_declaration: bool | None = None

    @field_validator("encoding")
    @classmethod
    def validate_encoding(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                Serializer.encode("", SerializationParameters(encoding=value))
            except (XsltSerializationError, LookupError) as exc:
                raise ValueError("Unsupported XSLT serialization encoding") from exc
        return value

    @model_validator(mode="after")
    def unique_paths(self) -> "XsltTransformSpec":
        try:
            validate_paths([self.stylesheet.path, *(ref.path for ref in self.resources)])
        except ToolError as exc:
            raise ValueError(exc.fault.message) from exc
        return self


TrustedTransformSpec = Annotated[
    PythonTransformSpec | PipelineTransformSpec, Field(discriminator="kind")
]
TransformSpec = Annotated[
    PythonTransformSpec | PipelineTransformSpec | XsltTransformSpec, Field(discriminator="kind")
]
_SPEC: TypeAdapter[TransformSpec] = TypeAdapter(TransformSpec)


def _source_budget(sources: list[str], limits: Limits) -> None:
    if any(not source for source in sources):
        raise ToolError("invalid_transform", "Transform source exceeds its UTF-8 byte budget")
    if (
        limits.transform_source_bytes is not None
        and sum(len(source.encode("utf-8")) for source in sources) > limits.transform_source_bytes
    ):
        raise ToolError("invalid_transform", "Transform source exceeds its UTF-8 byte budget")


@overload
def normalize_transform(value: TrustedTransformSpec, limits: Limits) -> TrustedTransformSpec: ...


@overload
def normalize_transform(value: object, limits: Limits) -> TransformSpec: ...


def normalize_transform(value: object, limits: Limits) -> TransformSpec:
    """Validate one data-only recipe under hard and operator-configured limits."""
    try:
        if isinstance(value, (PythonTransformSpec, PipelineTransformSpec, XsltTransformSpec)):
            value = value.model_dump(mode="json")
        encoded = json.dumps(value, allow_nan=False)
        spec = _SPEC.validate_json(encoded)
        if isinstance(spec, XsltTransformSpec):
            return spec
        sources = (
            [spec.source]
            if isinstance(spec, PythonTransformSpec)
            else list(spec.definitions.values())
        )
        _source_budget(sources, limits)
        if (
            isinstance(spec, PipelineTransformSpec)
            and limits.pipeline_steps is not None
            and len(spec.steps) > limits.pipeline_steps
        ):
            raise ToolError("invalid_transform", "Pipeline exceeds its step budget")
        return spec
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        location: list[JsonValue] = list(issue["loc"])
        raise ToolError(
            "invalid_transform",
            "Transform specification is invalid",
            details={"location": location, "reason": issue["msg"]},
        ) from exc
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ToolError("invalid_transform", "Transform specification is invalid") from exc


def parse_pipeline(expression: str, limits: Limits) -> PipelineTransformSpec:
    """Parse CLI-style calls without eval, name resolution, or cwd imports."""
    try:
        _source_budget([expression], limits)
        node = ast.parse(expression, mode="eval").body
        calls = [node]
        if isinstance(node, ast.Compare):
            if not all(isinstance(operator, ast.Gt) for operator in node.ops):
                raise ValueError("Only ordered pipeline separators are allowed")
            calls = [node.left, *node.comparators]
        steps = []
        for call in calls:
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
                raise ValueError("Pipeline steps must be named calls")
            kwargs = {}
            for keyword in call.keywords:
                if keyword.arg is None or keyword.arg in kwargs:
                    raise ValueError("Expanded or duplicate keywords are not allowed")
                kwargs[keyword.arg] = ast.literal_eval(keyword.value)
            steps.append(
                {
                    "name": call.func.id,
                    "args": [ast.literal_eval(argument) for argument in call.args],
                    "kwargs": kwargs,
                }
            )
        result = normalize_transform({"kind": "pipeline", "steps": steps}, limits)
        assert isinstance(result, PipelineTransformSpec)
        return result
    except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
        raise ToolError("invalid_transform", "Pipeline syntax is invalid") from exc


def resolve_sources(
    spec: PipelineTransformSpec, registry: dict[str, str], limits: Limits
) -> dict[str, str]:
    """Resolve only explicit recipe definitions and operator-registered sources."""
    sources = {}
    for step in spec.steps:
        source = spec.definitions.get(step.name, registry.get(step.name))
        if source is None:
            raise ToolError("unknown_transform", "Pipeline name is not registered")
        sources[step.name] = source
    _source_budget(list(sources.values()), limits)
    return sources
