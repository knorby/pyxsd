"""Strict clean-worker pipeline wire contracts reject coercion and ambiguity."""

import json

import pytest

pytest.importorskip("pydantic")

from pydantic import ValidationError
from pyxsd.mcp.contracts import FileRef
from pyxsd.mcp.errors import ToolError
from pyxsd.mcp.pipeline_contracts import (
    MAX_CANONICAL_ID_LENGTH,
    PipelineConfig,
    PipelineOutputRef,
    validate_document_path,
    validate_output_directory,
    validate_output_name,
)
from pyxsd.mcp.worker_protocol import (
    CaptureMessage,
    PipelineOperation,
    decode_operation,
    encode_frame,
)

DIGEST = "a" * 64
FORMAT_ID = "catalog:demo/format/ubl@1"
XHTML_ID = "catalog:demo/format/xhtml@1"
PROFILE_ID = "catalog:demo/profile/invoice@1"
TRANSFORM_ID = "catalog:demo/transform/to-xhtml@1"
ROUTE_ID = "route-" + "b" * 64


def config(**overrides):
    fields = {
        "document": FileRef(path="invoice.xml"),
        "document_digest": DIGEST,
        "catalog_manifests": (FileRef(path="catalog.toml"),),
    }
    fields.update(overrides)
    return PipelineConfig(**fields)


def operation(**overrides):
    fields = {
        "request_id": "pipeline-1",
        "capture": CaptureMessage(root="/capture", files=()),
        "config": config(),
        "action": "inspect",
    }
    fields.update(overrides)
    return PipelineOperation(**fields)


def frame_of(value):
    return json.dumps(value.model_dump(mode="json"), separators=(",", ":")).encode() + b"\n"


def test_implementation_selectors_and_identities_are_absent():
    from pyxsd.mcp import pipeline_contracts, pipeline_service

    implementation = "catalog:demo/implementation/legacy@1"
    assert not hasattr(pipeline_contracts, "ImplementationCatalogId")
    assert not hasattr(pipeline_service, "ImplementationCatalogId")
    assert "implementation" not in PipelineConfig.model_fields
    with pytest.raises(ValidationError):
        config(implementation=implementation)
    with pytest.raises(ValidationError):
        operation(config=config(implementation=implementation))

    document = FileRef(path="invoice.xml")
    with pytest.raises(ValidationError):
        pipeline_service.PipelineRoutesRequest(
            workspace_id="ws",
            document=document,
            target_format=XHTML_ID,
            implementation=implementation,
        )
    with pytest.raises(ValidationError):
        pipeline_service.PipelineRunRequest(
            workspace_id="ws",
            document=document,
            source_format=FORMAT_ID,
            transform_ids=(TRANSFORM_ID,),
            outputs=("result.xml",),
            implementation=implementation,
        )
    with pytest.raises(ValidationError):
        pipeline_service.CatalogLockRequest(
            workspace_id="ws",
            action="verify",
            lock_json="{}",
            implementation=implementation,
        )
    with pytest.raises(ValidationError):
        pipeline_service.PipelineRoutesRequest(
            workspace_id="ws",
            document=document,
            target_format=XHTML_ID,
            implementation_id=implementation,
        )
    with pytest.raises(ValidationError):
        pipeline_service.PipelineRoutesRequest(
            workspace_id="ws",
            document=document,
            target_format=XHTML_ID,
            transform_ids=(TRANSFORM_ID,),
        )


def test_config_serializes_exact_catalog_overrides():
    ids = (*(f"catalog:demo/format/name-{index}@1" for index in range(31)), TRANSFORM_ID)
    original = operation(config=config(catalog_overrides=ids))
    decoded = decode_operation(frame_of(original), max_bytes=None, role="clean")
    assert isinstance(decoded, PipelineOperation)
    assert decoded.config.catalog_overrides == ids
    assert config().catalog_overrides == ()

    formula_route = "formula-route-" + "c" * 64
    decoded_route = decode_operation(
        frame_of(
            operation(
                action="run",
                route_id=formula_route,
                config=config(target_format=XHTML_ID),
                outputs=("result.xml",),
                output_directory="/scoped",
            )
        ),
        max_bytes=None,
        role="clean",
    )
    assert isinstance(decoded_route, PipelineOperation)
    assert decoded_route.route_id == formula_route


@pytest.mark.parametrize(
    "ids, error_type",
    [
        ((FORMAT_ID, FORMAT_ID), "value_error"),
        (("catalog:demo/format/ubl",), "string_pattern_mismatch"),
        (("format/ubl@1",), "string_pattern_mismatch"),
        ((f"{FORMAT_ID}\n",), "string_pattern_mismatch"),
        ((42,), "string_type"),
        (tuple(f"catalog:demo/format/name-{index}@1" for index in range(33)), "too_long"),
    ],
)
def test_config_rejects_invalid_catalog_overrides(ids, error_type):
    with pytest.raises(ValidationError) as exc:
        config(catalog_overrides=ids)
    assert exc.value.errors()[0]["type"] == error_type


def test_config_defaults_are_strict_and_bounded():
    parsed = config()
    assert parsed.hints is None
    assert parsed.group is None
    assert parsed.allow_document_catalogs is False
    assert parsed.document_base_uri is None
    assert parsed.source_format is None
    assert parsed.profile is None
    with pytest.raises(ValidationError):
        config(document_digest="A" * 64)
    with pytest.raises(ValidationError):
        config(document_digest="a" * 63)
    with pytest.raises(ValidationError):
        config(allow_document_catalogs=1)
    with pytest.raises(ValidationError):
        config(group="")
    with pytest.raises(ValidationError):
        config(group=7)
    assert config(group="g1").group == "g1"
    with pytest.raises(ValidationError):
        config(document_base_uri="https://example.test/has space/doc.xml")
    with pytest.raises(ValidationError):
        config(document_base_uri="x" * 2049)
    assert config(document_base_uri="https://example.test/doc.xml") is not None


@pytest.mark.parametrize(
    "fields",
    [
        {"unknown": 1},
        {"document_digest": 42},
        {"document_digest": "a" * 64 + "b"},
        {"hints": "sometimes"},
        {"hints": 3},
        {"allow_document_catalogs": "yes"},
        {"source_format": 12},
        {"document_base_uri": float("nan")},
        {"catalog_manifests": "catalog.toml"},
        {"catalog_manifests": (FileRef(path="catalog.toml"),) * 33},
    ],
)
def test_config_rejects_unknown_coercion_and_nonfinite(fields):
    with pytest.raises(ValidationError):
        config(**fields)


@pytest.mark.parametrize(
    "path",
    [
        "../doc.xml",
        "/abs/doc.xml",
        "a\\b.xml",
        "a//b.xml",
        "a/./b.xml",
        "doc.xml/",
        "",
        "..",
        ".hidden/doc.xml",
    ],
)
def test_config_rejects_unsafe_document_paths(path):
    with pytest.raises(ValidationError):
        config(document=FileRef(path=path))
    with pytest.raises(ValidationError):
        config(catalog_manifests=(FileRef(path=path),))


def test_config_accepts_nested_portable_paths():
    parsed = config(
        document=FileRef(path="sub/dir/invoice.xml"),
        catalog_manifests=(FileRef(path="catalogs/main.toml"),),
    )
    assert parsed.document.path == "sub/dir/invoice.xml"


@pytest.mark.parametrize(
    "value",
    [
        FORMAT_ID,
        "catalog:Demo_1/format/x-2@rev.3",
        "catalog:d/schema/s@1",
    ],
)
def test_format_ids_accept_canonical_tokens(value):
    # source_format is kind-locked to formats; schema IDs are rejected there.
    if "/schema/" in value:
        with pytest.raises(ValidationError):
            config(source_format=value)
    else:
        assert config(source_format=value).source_format == value


@pytest.mark.parametrize(
    "value",
    [
        "catalog:demo/transform/to-xhtml@1",
        "catalog:demo/provider/main@1",
        "demo/format/ubl@1",
        "catalog:demo/format/ubl",
        "catalog:demo/format/@1",
        "catalog:/format/ubl@1",
        "catalog:demo/format/ubl@",
        "catalog:demo/format/ub l@1",
        "catalog:demo/format/ubl@1/extra",
        "",
        "catalog:demo/format/" + "u" * 300 + "@1",
    ],
)
def test_format_ids_reject_malformed_and_overlong(value):
    with pytest.raises(ValidationError):
        config(source_format=value)


def test_canonical_id_length_budget_boundary():
    budget = MAX_CANONICAL_ID_LENGTH
    name = "u" * (budget - len("catalog:demo/format/@1"))
    value = f"catalog:demo/format/{name}@1"
    assert len(value) == budget
    assert config(source_format=value).source_format == value
    with pytest.raises(ValidationError):
        config(source_format=value + "u")


@pytest.mark.parametrize(
    "field,value",
    [
        ("target_format", TRANSFORM_ID),
        ("profile", FORMAT_ID),
        ("source_format", PROFILE_ID),
    ],
)
def test_kind_locked_fields_reject_other_kinds(field, value):
    with pytest.raises(ValidationError):
        config(**{field: value})


def test_operation_role_is_clean_only():
    assert operation().role == "clean"
    with pytest.raises(ValidationError):
        operation(role="execution")
    with pytest.raises(ValidationError):
        operation(role=None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"action": "execute"},
        {"action": 1},
        {"extra": "field"},
        {"route_id": "route-123"},
        {"route_id": "route-" + "B" * 64},
        {"route_id": "route-" + "b" * 63},
        {"route_id": 42},
        {"transform_ids": ("catalog:demo/transform/to-xhtml@1",) * 33},
        {"transform_ids": ("catalog:demo/format/xhtml@1",)},
        {"transform_ids": (TRANSFORM_ID, TRANSFORM_ID)},
        {"outputs": ("result.xml", "result.xml")},
        {"output_directory": 7},
        {"output_directory": ""},
        {"output_directory": "."},
        {"output_directory": ".."},
        {"output_directory": "relative/scoped"},
        {"output_directory": "/tmp/../evil"},
        {"output_directory": "/tmp/./scoped"},
        {"output_directory": "/"},
    ],
)
def test_operation_rejects_malformed_fields(overrides):
    base = {
        "action": "run",
        "route_id": ROUTE_ID,
        "config": config(target_format=XHTML_ID),
        "outputs": ("result.xml",),
        "output_directory": "/scoped",
    }
    base.update(overrides)
    with pytest.raises(ValidationError):
        operation(**base)


@pytest.mark.parametrize(
    "name",
    [
        "../evil.xml",
        "a/b.xml",
        "/abs.xml",
        ".hidden",
        "a..b",
        "a.",
        "a\\b.xml",
        "",
        "x" * 129,
        "with space.xml",
    ],
)
def test_output_names_reject_escapes_and_ambiguity(name):
    with pytest.raises(ValidationError):
        operation(
            action="run",
            route_id=ROUTE_ID,
            config=config(target_format=XHTML_ID),
            outputs=(name,),
            output_directory="/scoped",
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"action": "inspect", "route_id": ROUTE_ID},
        {"action": "inspect", "transform_ids": (TRANSFORM_ID,)},
        {"action": "inspect", "outputs": ("result.xml",)},
        {"action": "inspect", "output_directory": "/scoped"},
        {"action": "inspect", "config": config(hints="additive")},
        {"action": "inspect", "config": config(hints="document")},
        {"action": "routes"},
        {"action": "routes", "outputs": ("result.xml",)},
        {"action": "compile"},
        {"action": "compile", "config": config(hints="off")},
        {"action": "compile", "config": config(hints="inspect")},
        {"action": "run", "route_id": ROUTE_ID, "transform_ids": (TRANSFORM_ID,)},
        {"action": "run"},
        {
            "action": "run",
            "route_id": ROUTE_ID,
            "config": config(),
            "outputs": ("r.xml",),
            "output_directory": "/s",
        },
        {
            "action": "run",
            "route_id": ROUTE_ID,
            "config": config(target_format=XHTML_ID),
            "outputs": (),
            "output_directory": "/s",
        },
        {
            "action": "run",
            "route_id": ROUTE_ID,
            "config": config(target_format=XHTML_ID),
            "outputs": ("r.xml",),
            "output_directory": None,
        },
    ],
)
def test_operation_action_shapes_are_exclusive(overrides):
    base = {"action": "inspect"}
    base.update(overrides)
    if base["action"] == "run":
        base.setdefault("config", config(target_format=XHTML_ID))
        base.setdefault("outputs", ("result.xml",))
        base.setdefault("output_directory", "/scoped")
    with pytest.raises(ValidationError):
        operation(**base)


def test_run_accepts_route_or_exact_transform_chain():
    by_route = operation(
        action="run",
        route_id=ROUTE_ID,
        config=config(target_format=XHTML_ID),
        outputs=("result.xml", "copy.xml"),
        output_directory="/scoped",
    )
    assert by_route.transform_ids == ()
    by_chain = operation(
        action="run",
        transform_ids=(TRANSFORM_ID,),
        config=config(),
        outputs=("result.xml",),
        output_directory="/scoped",
    )
    assert by_chain.route_id is None
    chained_to_target = operation(
        action="run",
        transform_ids=(TRANSFORM_ID,),
        config=config(target_format=XHTML_ID),
        outputs=("result.xml",),
        output_directory="/scoped",
    )
    assert chained_to_target.config.target_format == XHTML_ID


def test_routes_and_compile_shapes_accept_explicit_choices():
    assert operation(action="routes", config=config(target_format=XHTML_ID)).action == "routes"
    assert (
        operation(action="compile", config=config(profile=PROFILE_ID, hints="additive")).action
        == "compile"
    )
    assert operation(action="compile", config=config(hints="document")).action == "compile"
    assert operation(action="compile", config=config(profile=PROFILE_ID)).action == "compile"
    assert operation(action="inspect", config=config(hints="inspect")).action == "inspect"
    assert operation(action="inspect", config=config(hints="off")).action == "inspect"


def test_operation_decoding_is_clean_only_and_strict():
    value = operation(action="routes", config=config(target_format=XHTML_ID))
    frame = frame_of(value)
    decoded = decode_operation(frame, max_bytes=len(frame), role="clean")
    assert isinstance(decoded, PipelineOperation)
    assert decoded.action == "routes"
    with pytest.raises(ToolError, match="ipc_protocol"):
        decode_operation(frame, max_bytes=None, role="execution")
    with pytest.raises(ToolError, match="ipc_limit"):
        decode_operation(frame, max_bytes=len(frame) - 1, role="clean")
    tampered = frame.replace(b'"routes"', b'"run"')
    with pytest.raises(ToolError, match="ipc_protocol"):
        decode_operation(tampered, max_bytes=None, role="clean")
    injected = frame.replace(
        b'"action":"routes"', b'"transform":{"kind":"python","code":"x"},"action":"routes"'
    )
    with pytest.raises(ToolError, match="ipc_protocol"):
        decode_operation(injected, max_bytes=None, role="clean")
    nonfinite = (
        b'{"kind":"pipeline","role":"clean","request_id":"r","capture":{"root":"/c","files":[]},'
        b'"config":{"document":{"path":"d.xml"},"document_digest":"'
        + DIGEST.encode()
        + b'"},"action":Infinity}\n'
    )
    with pytest.raises(ToolError, match="ipc_protocol"):
        decode_operation(nonfinite, max_bytes=None, role="clean")


def test_no_python_transform_union_membership():
    from typing import get_args

    from pyxsd.mcp.transforms import PythonTransformSpec, TrustedTransformSpec

    union = get_args(TrustedTransformSpec)[0]
    assert PythonTransformSpec in get_args(union)
    fields = set(PipelineOperation.model_fields) | set(PipelineConfig.model_fields)
    assert fields.isdisjoint({"transform", "transforms", "steps", "spec", "code", "command"})
    assert "transform" not in PipelineOperation.model_fields
    with pytest.raises(ValidationError):
        operation(transform={"kind": "python", "code": "evil"})  # type: ignore[call-arg]


def test_output_ref_is_strict_bounded_metadata():
    ref = PipelineOutputRef(
        name="result.xml", media_type="application/xhtml+xml", size=12, digest=DIGEST
    )
    assert ref.model_dump(mode="json") == {
        "name": "result.xml",
        "media_type": "application/xhtml+xml",
        "size": 12,
        "digest": DIGEST,
    }
    for overrides in [
        {"name": "../evil.xml"},
        {"name": "a/b.xml"},
        {"media_type": ""},
        {"media_type": "text/x" * 100},
        {"media_type": "has space"},
        {"size": True},
        {"size": -1},
        {"size": 1.5},
        {"size": float("inf")},
        {"digest": "A" * 64},
        {"digest": "a" * 63},
        {"extra": 1},
    ]:
        fields = {"name": "r.xml", "media_type": "text/xml", "size": 1, "digest": DIGEST}
        fields.update(overrides)
        with pytest.raises(ValidationError):
            PipelineOutputRef(**fields)


def test_path_helpers_enforce_budgets_directly():
    assert validate_output_name("result.xml") == "result.xml"
    with pytest.raises(ValueError, match="length budget"):
        validate_output_name("x" * 129)
    with pytest.raises(ValueError, match="length budget"):
        validate_output_name(7)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="file-name segment"):
        validate_output_name("../evil.xml")
    assert validate_document_path("sub/doc.xml") == "sub/doc.xml"
    with pytest.raises(ValueError, match="nonempty"):
        validate_document_path("")
    with pytest.raises(ValueError, match="nonempty"):
        validate_document_path(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="capture-relative"):
        validate_document_path("/abs.xml")
    with pytest.raises(ValueError, match="portable"):
        validate_document_path("a/../b.xml")
    assert validate_output_directory("/tmp/scoped") == "/tmp/scoped"
    for bad in ("", ".", "..", "relative/scoped", "/tmp/../evil", "/tmp/./scoped", "/"):
        with pytest.raises(ValueError, match="scoped output directory"):
            validate_output_directory(bad)


def test_encode_frame_uses_existing_ipc_budgets():
    value = operation()
    frame = encode_frame(value, max_bytes=8192)
    assert frame.endswith(b"\n")
    with pytest.raises(ToolError, match="ipc_limit"):
        encode_frame(value, max_bytes=len(frame) - 1)
