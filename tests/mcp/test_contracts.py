"""Strict optional-server contracts and exact JSON scalar encodings."""

import datetime as dt
import json
from dataclasses import dataclass
from decimal import Decimal
from xml.etree.ElementTree import QName

import pytest

pytest.importorskip("pydantic")

DEFAULTS = {
    "xml_file_bytes": 64 * 2**20,
    "schema_file_bytes": 16 * 2**20,
    "schema_closure_files": 128,
    "schema_closure_bytes": 64 * 2**20,
    "xml_depth": 256,
    "xml_elements": 1_000_000,
    "inline_bytes": 2**20,
    "request_bytes": 2 * 2**20,
    "workspace_bytes": 512 * 2**20,
    "workspaces": 32,
    "input_entries": 4096,
    "cache_entries": 8,
    "workers": 4,
    "worker_queue": 16,
    "compile_query_seconds": 30,
    "transform_seconds": 60,
    "batch_seconds": 300,
    "transform_source_bytes": 64 * 2**10,
    "batch_issue_items": 10,
    "artifact_read_bytes": 8 * 2**10,
    "pipeline_steps": 32,
    "result_bytes": 24 * 2**10,
    "page_items": 50,
    "preview_rows": 20,
    "collected_issues": 10_000,
    "message_bytes": 4 * 2**10,
    "output_bytes": 128 * 2**20,
    "cache_idle_seconds": 900,
    "worker_operations": 100,
    "corpus_files": 100,
    "corpus_max_files": 1000,
    "corpus_file_seconds": 10,
    "projection_search_depth": 8,
    "projection_searched_declarations": 100,
    "projection_candidates": 10,
    "path_bytes": 4096,
    "path_segments": 128,
    "path_segment_bytes": 255,
    "io_chunk_bytes": 65536,
    "relaxng_pattern_nodes": 1_000_000,
    "relaxng_derivative_states": 1_000_000,
    "relaxng_memo_entries": 1_000_000,
    "relaxng_evidence_states": 1_000_000,
    "relaxng_evidence_edges": 1_000_000,
    "relaxng_scalar_witnesses": 1_000_000,
    "relaxng_binding_summaries": 1_000_000,
    "relaxng_capture_entries": 10_000,
    "relaxng_projection_routes": 10_000,
    "relaxng_diagnostics": 10_000,
}


def test_limits_match_the_design():
    from pyxsd.mcp.config import Limits

    assert Limits(enforced=True).model_dump(exclude={"enforced"}) == DEFAULTS


def test_limits_are_disabled_and_unlimited_by_default():
    from pyxsd.mcp.config import Limits

    limits = Limits()
    assert limits.enforced is False
    assert limits.model_dump(exclude={"enforced"}) == dict.fromkeys(DEFAULTS)


def test_disabled_limits_normalize_supplied_budgets_to_unlimited():
    from pyxsd.mcp.config import Limits

    limits = Limits(enforced=False, xml_file_bytes=1, workers=2)
    assert limits.xml_file_bytes is None
    assert limits.workers is None


def test_enabling_limits_requires_every_resource_bound():
    import pydantic
    from pyxsd.mcp.config import Limits

    with pytest.raises(pydantic.ValidationError, match="must be set"):
        Limits(enforced=True, xml_file_bytes=None)


def test_compare_request_corpus_glob_is_optional_and_nonempty():
    from pydantic import ValidationError
    from pyxsd.mcp.contracts import FileRef, SchemaRef
    from pyxsd.mcp.services.comparison import CompareSchemasRequest

    request = CompareSchemasRequest(
        workspace_id="workspace",
        old_schema=SchemaRef(source=FileRef(path="old.xsd")),
        new_schema=SchemaRef(source=FileRef(path="new.xsd")),
    )
    assert request.corpus == ()
    assert request.corpus_glob is None
    selected = CompareSchemasRequest(
        workspace_id="workspace",
        old_schema=SchemaRef(source=FileRef(path="old.xsd")),
        new_schema=SchemaRef(source=FileRef(path="new.xsd")),
        corpus_glob="corpus/**/*.xml",
    )
    assert selected.corpus_glob == "corpus/**/*.xml"
    with pytest.raises(ValidationError):
        CompareSchemasRequest(
            workspace_id="workspace",
            old_schema=SchemaRef(source=FileRef(path="old.xsd")),
            new_schema=SchemaRef(source=FileRef(path="new.xsd")),
            corpus_glob="",
        )


@pytest.mark.parametrize("field", DEFAULTS)
@pytest.mark.parametrize("bad", [0, -1, True, "1", 1.5])
def test_each_budget_is_a_strict_positive_integer(field, bad):
    from pydantic import ValidationError
    from pyxsd.mcp.config import Limits

    with pytest.raises(ValidationError):
        Limits.model_validate({field: bad})


def test_configuration_and_wire_models_reject_unknown_or_coerced_fields(tmp_path):
    from pydantic import ValidationError
    from pyxsd.mcp.config import Limits, Settings
    from pyxsd.mcp.contracts import (
        CompileOptions,
        FileRef,
        Page,
        SchemaRef,
        SchematronValidateDocumentsRequest,
        SchematronValidateRequest,
        ToolEnvelope,
    )

    settings = Settings(state_dir=tmp_path)
    assert settings.execution_backend == "disabled"
    assert settings.limits == Limits()
    assert CompileOptions().model_dump() == {
        "binding": "lax",
        "namespaces": "strict",
        "xsd_version": "1.1",
        "namespace_schemas": {},
    }
    schema = SchemaRef(source=FileRef(path="schema.xsd"))
    assert schema.options == CompileOptions()
    assert Page().limit is None
    assert ToolEnvelope(data={"valid": False}).status == "ok"
    for cls, values in [
        (Limits, {"unbounded": True}),
        (Settings, {"state_dir": tmp_path, "unknown": True}),
        (FileRef, {"path": "x", "owner_id": "someone"}),
        (FileRef, {"path": 1}),
        (FileRef, {"path": ""}),
        (CompileOptions, {"namespaces": "lax"}),
        (CompileOptions, {"facets": "off"}),
        (Page, {"limit": 0}),
        (Settings, {"state_dir": tmp_path, "execution_backend": "unsafe"}),
        (
            SchematronValidateRequest,
            {
                "workspace_id": "workspace",
                "schema": {"path": "rules.sch"},
                "document": {"path": "document.xml"},
                "schema_ref": {"source": {"path": "rules.sch"}},
            },
        ),
        (
            SchematronValidateDocumentsRequest,
            {
                "workspace_id": "workspace",
                "schema": {"path": "rules.sch"},
                "documents": ({"path": "document.xml"},),
                "unknown": True,
            },
        ),
    ]:
        with pytest.raises(ValidationError):
            cls.model_validate(values)


def test_schematron_requests_use_shared_strict_wire_rules():
    from pydantic import ValidationError
    from pyxsd.mcp.contracts import SchematronValidateRequest

    payload = {
        "workspace_id": "workspace",
        "schema": {"path": "rules.sch"},
        "document": {"path": "document.xml"},
        "parameters": {"text": "value", "count": 2, "ratio": 0.5, "flag": True},
    }
    request = SchematronValidateRequest.model_validate(payload)
    assert request.parameters == payload["parameters"]
    assert type(request.parameters["count"]) is int
    with pytest.raises(ValidationError, match="finite_number"):
        SchematronValidateRequest.model_validate({**payload, "parameters": {"count": float("nan")}})


@pytest.mark.parametrize(
    "source,invocation",
    [
        ({}, {"initial_template": "start"}),
        ({"document": {"path": "input.xml"}}, {}),
    ],
)
def test_xslt_preview_allows_missing_source_schema_and_preserves_source_absence(source, invocation):
    from pyxsd.mcp.contracts import FileRef
    from pyxsd.mcp.previews import PreviewTransformRequest

    request = PreviewTransformRequest.model_validate_json(
        json.dumps(
            {
                "workspace_id": "workspace",
                "transform": {
                    "kind": "xslt",
                    "stylesheet": {"path": "main.xsl"},
                    **invocation,
                },
                **source,
            }
        )
    )
    assert request.source_schema is None
    assert request.document == (FileRef(path="input.xml") if source else None)
    assert request.transform.initial_template == invocation.get("initial_template")


@pytest.mark.parametrize(
    "transform",
    [{"kind": "python", "source": "pass"}, {"kind": "pipeline", "steps": [{"name": "step"}]}],
)
@pytest.mark.parametrize("field", ["document", "source_schema"])
@pytest.mark.parametrize("null", [False, True])
def test_trusted_preview_still_requires_both_source_inputs(transform, field, null):
    from pydantic import ValidationError
    from pyxsd.mcp.previews import PreviewTransformRequest

    payload = {
        "workspace_id": "workspace",
        "transform": transform,
        "document": {"path": "input.xml"},
        "source_schema": {"source": {"path": "source.xsd"}},
    }
    del payload[field]
    if null:
        payload[field] = None
    with pytest.raises(ValidationError):
        PreviewTransformRequest.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize(
    "transform,default_target",
    [
        ({"kind": "python", "source": "pass"}, "source.xsd"),
        ({"kind": "pipeline", "steps": [{"name": "step"}]}, "source.xsd"),
        ({"kind": "xslt", "stylesheet": {"path": "main.xsl"}}, None),
    ],
)
@pytest.mark.parametrize("explicit", [False, True])
def test_preview_effective_target_schema_depends_on_transform_kind(
    transform, default_target, explicit
):
    from pyxsd.mcp.contracts import FileRef, SchemaRef
    from pyxsd.mcp.previews import PreviewTransformRequest

    target = SchemaRef(source=FileRef(path="target.rng"), format="relax-ng")
    source = SchemaRef(source=FileRef(path="source.xsd"))
    payload = {
        "workspace_id": "workspace",
        "transform": transform,
        "document": {"path": "input.xml"},
        "source_schema": source.model_dump(mode="json"),
    }
    if explicit:
        payload["target_schema"] = target.model_dump(mode="json")
    request = PreviewTransformRequest.model_validate_json(json.dumps(payload))
    assert request.target_schema == (target if explicit else None)
    assert request.effective_target_schema == (
        target if explicit else source if default_target else None
    )


def test_xslt_transform_is_frozen_and_excluded_from_the_trusted_wire_contract():
    from pydantic import ValidationError
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.execution import ExecutionRequest
    from pyxsd.mcp.transforms import normalize_transform

    spec = normalize_transform({"kind": "xslt", "stylesheet": {"path": "main.xsl"}}, Limits())
    with pytest.raises(ValidationError, match="frozen_instance"):
        spec.indent = True
    transform = ExecutionRequest.model_json_schema()["properties"]["transform"]
    assert set(transform["discriminator"]["mapping"]) == {"python", "pipeline"}


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        (True, True),
        (False, False),
        (1, 1),
        (2**53 - 1, 2**53 - 1),
        (2**53, str(2**53)),
        (-(2**53), str(-(2**53))),
        (1.25, 1.25),
        (float("nan"), "NaN"),
        (float("inf"), "INF"),
        (float("-inf"), "-INF"),
        (Decimal("0.10"), "0.10"),
        (Decimal("NaN"), "NaN"),
        (Decimal("Infinity"), "Infinity"),
        ("text", "text"),
        (b"\x00\xff", {"encoding": "base64", "data": "AP8="}),
        (dt.datetime(2026, 10, 26, 12, 30, tzinfo=dt.UTC), "2026-10-26T12:30:00+00:00"),
        (dt.date(2026, 10, 26), "2026-10-26"),
        (dt.time(12, 30), "12:30:00"),
        (QName("urn:a/b", "name"), "{urn:a/b}name"),
        ({"a": (Decimal("1.20"), 2**60)}, {"a": ["1.20", str(2**60)]}),
    ],
)
def test_exact_wire_values(value, expected):
    from pyxsd.mcp.encoding import encode_value

    result = encode_value(value)
    assert result == expected
    assert json.loads(json.dumps(result, allow_nan=False)) == expected
    if isinstance(expected, bool):
        assert result is expected


def test_core_descriptions_and_xsd_values_have_explicit_encodings():
    from pyxsd.locations import IssueLocation, PathStep
    from pyxsd.mcp.encoding import encode_value
    from pyxsd.xsd_data_types import Boolean, DateTime, QName

    assert encode_value(Boolean("true")) is True
    assert encode_value(Boolean("false")) is False
    assert (
        encode_value(DateTime("2000-01-01T00:00:00.123456789Z")) == "2000-01-01T00:00:00.123456789Z"
    )
    assert encode_value(QName("p:name")) == "p:name"
    location = IssueLocation("a.xml", (PathStep("{urn:x/y}r", 1),))
    encoded = encode_value(location)
    assert list(encoded) == ["source", "path", "attribute"]
    assert encoded == {
        "source": "a.xml",
        "path": [{"name": "{urn:x/y}r", "index": 1}],
        "attribute": None,
    }


def test_spanned_location_encodes_its_span_only_when_present():
    from pyxsd.locations import IssueLocation, PathStep, SourceTextSpan
    from pyxsd.mcp.encoding import encode_value

    span = SourceTextSpan(start=4, end=9, line=2, column=4, end_line=2, end_column=9)
    location = IssueLocation("schema.rnc", (PathStep("start", 1),), span=span)

    encoded = encode_value(location)
    assert list(encoded) == ["source", "path", "attribute", "span"]
    assert encoded == {
        "source": "schema.rnc",
        "path": [{"name": "start", "index": 1}],
        "attribute": None,
        "span": {
            "start": 4,
            "end": 9,
            "line": 2,
            "column": 4,
            "end_line": 2,
            "end_column": 9,
        },
    }
    encoded_span = encode_value(span)
    assert list(encoded_span) == ["start", "end", "line", "column", "end_line", "end_column"]
    assert encoded_span == encoded["span"]


@pytest.mark.parametrize(
    "value",
    [object(), {1: "x"}, {"x"}],
)
def test_unsupported_values_fail_with_typed_fault_not_repr(value):
    from pyxsd.mcp.encoding import encode_value
    from pyxsd.mcp.errors import ToolError

    with pytest.raises(ToolError) as exc:
        encode_value(value)
    assert exc.value.fault.code == "unsupported_value"
    assert exc.value.fault.retryable is False
    assert "0x" not in exc.value.fault.message


def test_codec_rejects_cycles_and_excess_depth_without_recursion_errors():
    from pyxsd.mcp.encoding import encode_value
    from pyxsd.mcp.errors import ToolError

    cyclic = []
    cyclic.append(cyclic)
    for value in (cyclic, [[[0]]]):
        with pytest.raises(ToolError, match="unsupported_value"):
            encode_value(value, max_depth=2)
    with pytest.raises(ValueError, match="positive"):
        encode_value(1, max_depth=0)
    shared = [1]
    assert encode_value([shared, shared]) == [[1], [1]]


def test_unregistered_dataclass_is_not_an_implicit_wire_contract():
    from pyxsd.mcp.encoding import encode_value
    from pyxsd.mcp.errors import ToolError

    @dataclass
    class Secret:
        password: str

    with pytest.raises(ToolError, match="unsupported_value"):
        encode_value(Secret("not-for-the-wire"))


def test_wire_records_and_fault_details_are_explicit_json():
    from pydantic import ValidationError
    from pyxsd.mcp.contracts import ArtifactRef, PageResult, ToolEnvelope
    from pyxsd.mcp.encoding import encode_value
    from pyxsd.mcp.errors import ToolError

    artifact = ArtifactRef(
        id="opaque",
        path="/tmp/output",
        digest="a" * 64,
        size=0,
        media_type="text/plain",
        created_at=1.0,
        kind="result",
    )
    envelope = ToolEnvelope(artifacts=[artifact], page=PageResult(returned=0))
    assert encode_value(envelope) == json.loads(envelope.model_dump_json())
    fault = ToolError("busy", "Queue is full", retryable=True, details={"limit": 1}).fault
    assert encode_value(fault)["details"] == {"limit": 1}
    assert fault.retryable
    with pytest.raises(ValidationError):
        ToolEnvelope(data=float("nan"))


def test_unsafe_integer_encoding_does_not_depend_on_interpreter_digit_limit():
    from pyxsd.mcp.encoding import encode_value

    assert encode_value(10**5000) == "1" + "0" * 5000


@pytest.mark.parametrize("missing", ["pydantic", "pydantic._internal"])
def test_optional_dependency_errors_distinguish_absence_from_broken_installation(
    monkeypatch, missing
):
    import builtins
    import runpy

    from pyxsd.mcp import contracts

    original = builtins.__import__

    def intercepted(name, *args, **kwargs):
        if name == "pydantic":
            raise ModuleNotFoundError("simulated unavailable dependency", name=missing)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", intercepted)
    with pytest.raises(ImportError) as exc:
        runpy.run_path(contracts.__file__)
    if missing == "pydantic":
        assert "pyxsd[mcp]" in str(exc.value)
    else:
        assert exc.value.name == missing
        assert "Install" not in str(exc.value)
