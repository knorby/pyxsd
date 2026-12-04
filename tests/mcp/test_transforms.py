"""Transform recipes are bounded data, not implicit imports or expressions."""

import json

import pytest

pytest.importorskip("pydantic")

from pyxsd.mcp.config import Limits
from pyxsd.mcp.errors import ToolError


def test_python_source_is_retained_without_execution(tmp_path):
    from pyxsd.mcp.transforms import normalize_transform

    marker = tmp_path / "executed"
    source = f"open({str(marker)!r}, 'w').write('bad')\ndef transform(document, context): pass"
    result = normalize_transform({"kind": "python", "source": source}, Limits(enforced=True))
    assert result.source == source
    assert not marker.exists()
    assert result.kind == "python"


@pytest.mark.parametrize("size,allowed", [(65536, True), (65537, False)])
def test_source_budget_counts_utf8_bytes(size, allowed):
    from pyxsd.mcp.transforms import normalize_transform

    source = "#" + "x" * (size - 3) + "é"
    if allowed:
        assert (
            len(
                normalize_transform(
                    {"kind": "python", "source": source}, Limits(enforced=True)
                ).source.encode()
            )
            == size
        )
    else:
        with pytest.raises(ToolError, match="invalid_transform"):
            normalize_transform({"kind": "python", "source": source}, Limits(enforced=True))


def test_empty_pipeline_definition_is_rejected_as_an_invalid_transform():
    from pyxsd.mcp.transforms import normalize_transform

    with pytest.raises(ToolError, match="invalid_transform"):
        normalize_transform(
            {
                "kind": "pipeline",
                "steps": [{"name": "keep"}],
                "definitions": {"keep": ""},
            },
            Limits(enforced=True),
        )


def test_pipeline_preserves_json_arguments_checkpoints_and_explicit_code():
    from pyxsd.mcp.transforms import normalize_transform

    result = normalize_transform(
        {
            "kind": "pipeline",
            "steps": [
                {
                    "name": "Repair",
                    "args": [1, "x"],
                    "kwargs": {"enabled": True},
                    "checkpoint": True,
                },
                {"name": "Finish"},
            ],
            "definitions": {"Repair": "def transform(document, context, *args, **kwargs): pass"},
        },
        Limits(enforced=True),
    )
    assert result.steps[0].args == (1, "x")
    assert result.steps[0].kwargs == {"enabled": True}
    assert result.steps[0].checkpoint is True
    assert result.steps[1].checkpoint is False
    assert "Repair" in result.definitions
    assert json.loads(result.model_dump_json())["steps"][1]["name"] == "Finish"


def test_cli_recipe_is_parsed_as_literals_without_resolving_imports(tmp_path, monkeypatch):
    from pyxsd.mcp.transforms import parse_pipeline

    monkeypatch.chdir(tmp_path)
    (tmp_path / "repair.py").write_text("raise RuntimeError('must not import')", encoding="utf-8")
    result = parse_pipeline('Repair(2, label="x>y") > Finish()', Limits(enforced=True))
    assert [step.name for step in result.steps] == ["Repair", "Finish"]
    assert result.steps[0].kwargs == {"label": "x>y"}


@pytest.mark.parametrize(
    "expression",
    [
        "os.system('x')",
        "Repair(open('secret'))",
        "Repair(**{})",
        "Repair() >",
        "Repair(x=1, x=2)",
        "Repair() < Finish()",
    ],
)
def test_recipe_refuses_executable_or_ambiguous_syntax(expression):
    from pyxsd.mcp.transforms import parse_pipeline

    with pytest.raises(ToolError, match="invalid_transform"):
        parse_pipeline(expression, Limits(enforced=True))


@pytest.mark.parametrize(
    "value",
    [
        {"kind": "python", "source": ""},
        {"kind": "python", "source": "x", "unexpected": 1},
        {"kind": "pipeline", "steps": []},
        {"kind": "pipeline", "steps": [{"name": "x"}] * 33},
        {"kind": "pipeline", "steps": [{"name": "pkg.Name"}]},
        {"kind": "pipeline", "steps": [{"name": "x", "args": [float("nan")]}]},
        {"kind": "shell", "source": "x"},
        {"kind": "pipeline", "steps": [{"name": "X"}], "definitions": {"Unused": "pass"}},
    ],
)
def test_invalid_specs_are_typed_errors(value):
    from pyxsd.mcp.transforms import normalize_transform

    with pytest.raises(ToolError, match="invalid_transform"):
        normalize_transform(value, Limits(enforced=True))


def test_operator_budgets_and_explicit_registry_resolution():
    from pyxsd.mcp.transforms import normalize_transform, resolve_sources

    with pytest.raises(ToolError, match="invalid_transform"):
        normalize_transform(
            {"kind": "python", "source": "abcd"}, Limits(enforced=True, transform_source_bytes=3)
        )
    with pytest.raises(ToolError, match="invalid_transform"):
        normalize_transform(
            {"kind": "pipeline", "steps": [{"name": "X"}] * 2},
            Limits(enforced=True, pipeline_steps=1),
        )
    spec = normalize_transform(
        {"kind": "pipeline", "steps": [{"name": "X"}]}, Limits(enforced=True)
    )
    with pytest.raises(ToolError, match="unknown_transform"):
        resolve_sources(spec, {}, Limits(enforced=True))
    source = "def transform(document, context): return document"
    assert resolve_sources(spec, {"X": source}, Limits(enforced=True)) == {"X": source}
    explicit = spec.model_copy(update={"definitions": {"X": source + "\n"}})
    assert resolve_sources(explicit, {"X": source}, Limits(enforced=True))["X"] == source + "\n"
    with pytest.raises(ToolError, match="invalid_transform"):
        resolve_sources(spec, {"X": "x" * 65537}, Limits(enforced=True))


def test_minimal_xslt_recipe_defaults_and_model_normalization():
    from pyxsd.mcp.transforms import normalize_transform

    raw = {"kind": "xslt", "stylesheet": {"path": "main.xsl"}}
    spec = normalize_transform(raw, Limits(enforced=True))
    assert type(spec).__name__ == "XsltTransformSpec"
    assert spec.model_dump(mode="json") == {
        **raw,
        "resources": [],
        "parameters": {},
        "static_parameters": {},
        "initial_template": None,
        "initial_mode": None,
        "output_uri": None,
        "method": None,
        "encoding": None,
        "indent": None,
        "omit_xml_declaration": None,
    }
    assert normalize_transform(spec, Limits(enforced=True)) == spec


@pytest.mark.parametrize("method", ["xml", "xhtml", "html", "text", "json", "adaptive"])
def test_full_xslt_recipe_preserves_wire_values(method):
    from pyxsd.mcp.transforms import normalize_transform

    raw = {
        "kind": "xslt",
        "stylesheet": {"path": "main.xsl"},
        "resources": [{"path": "lib/one.xsl"}, {"path": "lib/two.xml"}],
        "parameters": {"Q{urn:config}title": "café"},
        "static_parameters": {"debug": "false"},
        "initial_template": "Q{urn:config}start",
        "initial_mode": "Q{urn:config}main",
        "output_uri": "results/principal.xml",
        "method": method,
        "encoding": "UTF-16",
        "indent": False,
        "omit_xml_declaration": True,
    }
    spec = normalize_transform(raw, Limits(enforced=True))
    assert spec.model_dump(mode="json") == raw


@pytest.mark.parametrize(
    "changes,location,error",
    [
        ({"unexpected": True}, "unexpected", "extra_forbidden"),
        ({"host_path": "/tmp"}, "host_path", "extra_forbidden"),
        ({"allow_network": True}, "allow_network", "extra_forbidden"),
        ({"callable": "run"}, "callable", "extra_forbidden"),
        ({"extensions": {}}, "extensions", "extra_forbidden"),
        ({"parameters": {"count": 1}}, "parameters", "string_type"),
        ({"static_parameters": {"debug": False}}, "static_parameters", "string_type"),
        ({"parameters": {"number": float("inf")}}, "parameters", "string_type"),
        ({"method": "HTML"}, "method", "literal_error"),
        ({"encoding": 1}, "encoding", "string_type"),
        ({"encoding": "not-a-codec"}, "encoding", "value_error"),
        ({"encoding": "base64"}, "encoding", "value_error"),
        ({"encoding": ""}, "encoding", "value_error"),
        ({"indent": "yes"}, "indent", "bool_type"),
        ({"omit_xml_declaration": 1}, "omit_xml_declaration", "bool_type"),
        ({"stylesheet": {"path": ""}}, "stylesheet", "string_too_short"),
        ({"stylesheet": {"path": "/main.xsl"}}, None, "value_error"),
        ({"stylesheet": "main.xsl"}, "stylesheet", "model_type"),
        ({"resources": ({"path": 1},)}, "resources", "string_type"),
        ({"resources": ({"path": "../main.xsl"},)}, None, "value_error"),
        ({"resources": ({"path": "https://example.org/a.xml"},)}, None, "value_error"),
        ({"resources": ({"path": "main.xsl"},)}, None, "value_error"),
        ({"resources": ({"path": "data.xml"}, {"path": "data.xml"})}, None, "value_error"),
        ({"resources": ({"path": "MAIN.xsl"},)}, None, "value_error"),
    ],
)
def test_xslt_specs_reject_invalid_wire_values(changes, location, error):
    from pydantic import TypeAdapter, ValidationError
    from pyxsd.mcp.transforms import TransformSpec

    with pytest.raises(ValidationError) as exc:
        TypeAdapter(TransformSpec).validate_python(
            {"kind": "xslt", "stylesheet": {"path": "main.xsl"}, **changes}
        )
    [issue] = exc.value.errors()
    assert issue["type"] == error
    assert issue["loc"][:2] == (("xslt",) if location is None else ("xslt", location))
