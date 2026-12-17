"""User-facing contracts for safe native YAML documents, projection, and import."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import fields
from pathlib import Path

from pyxsd.schemaless import (
    NativeYamlValue,
    YamlDocument,
    YamlDocumentReport,
    YamlJsonProjection,
    YamlLimitError,
    YamlLimits,
    YamlParseError,
    YamlProjectionError,
    YamlStream,
    from_yaml,
    from_yaml_stream,
)

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
GUIDE = DOCS / "schemaless-data.md"
PUBLIC_YAML_NAMES = (
    "NativeYamlValue",
    "YamlDocument",
    "YamlDocumentReport",
    "YamlLimitError",
    "YamlLimits",
    "YamlParseError",
    "YamlProjectionError",
    "YamlJsonProjection",
    "YamlStream",
    "from_yaml",
    "from_yaml_stream",
)


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _python_blocks(markdown: str) -> list[str]:
    blocks = []
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        if lines[index].startswith("```python"):
            body = []
            index += 1
            while index < len(lines) and not lines[index].startswith("```"):
                body.append(lines[index])
                index += 1
            blocks.append("\n".join(body))
        index += 1
    return blocks


def test_yaml_guide_and_api_reference_cover_public_names() -> None:
    guide = _read("docs/schemaless-data.md")
    assert "## Native YAML" in guide
    api = _read("docs/api.md")
    for name in PUBLIC_YAML_NAMES:
        assert name in guide, name
        assert name in api, name
        assert name in _flat(guide)
    for name in (
        "YamlImportAdapter",
        "pyxsd[yaml]",
        "PyYAML>=6",
        "application/yaml",
        "xdm-sequence",
    ):
        assert name in guide, name
    assert "{doc}`formats`" in guide
    assert "yml" not in guide.lower() or "yaml" in guide.lower()


def test_yaml_support_matrix_matches_the_safe_loader_contract() -> None:
    guide = _flat(_read("docs/schemaless-data.md"))
    for phrase in (
        "YAML 1.1",
        "PyYAML",
        "SafeLoader",
        "no Python",
        "duplicate mapping keys",
        "merge keys",
        "!!binary",
        "sets",
        "complex mapping keys",
        "recursive aliases",
        "UTF-8",
        "BOM",
        "exactly one YAML document",
        "from_yaml_stream",
        "source report",
        "not a validation report",
        "no schema validation",
        "invalid-yaml-pointer",
        "unknown-yaml-pointer",
        "not stringified",
        "wide offset",
        "±14:00",
        "max_projection_values",
        "yaml-json-projection",
        "YamlProjectionError",
        "application/yaml",
        "xdm-sequence",
    ):
        assert phrase in guide, phrase
    assert "YAML 1.2" not in guide
    assert "YamlDocument.is_valid" not in guide


def test_yaml_limits_and_projection_fields_are_exact() -> None:
    guide = _flat(_read("docs/schemaless-data.md"))
    limits = YamlLimits()
    for field in fields(YamlLimits):
        assert field.name in guide, field.name
        assert getattr(limits, field.name) is None, field.name

    projection = YamlJsonProjection()
    for field in fields(YamlJsonProjection):
        assert field.name in guide, field.name
        assert getattr(projection, field.name) == "reject", field.name
    for option in ("base64", "iso8601", "string"):
        assert option in guide, option
    for field in fields(YamlDocumentReport):
        assert field.name in guide, field.name
    for field in ("documents", "reports", "source_indexes"):
        assert field in guide, field

    guide_text = _read("docs/schemaless-data.md")
    for command in (
        "tests/schemaless/test_yaml_values.py",
        "tests/schemaless/test_yaml_document.py",
        "tests/schemaless/test_yaml_xdm.py",
        "tests/schemaless/test_yaml_projection.py",
        "tests/schemaless/test_yaml_documentation.py",
        "tests/pipeline/test_yaml_import.py",
    ):
        assert command in guide_text, command


def test_yaml_optional_dependency_claims_are_documented_and_lazy() -> None:
    guide = _flat(_read("docs/schemaless-data.md")).lower()
    for phrase in (
        "lazily",
        "base import",
        "never imports `yaml`",
        "missing pyyaml",
        "capabilityunavailable",
        "pyxsd[yaml]",
        "remediation",
        "pyyaml>=6",
    ):
        assert phrase in guide, phrase
    script = """
import sys

import pyxsd.pipeline
import pyxsd.schemaless

assert "yaml" not in sys.modules
assert "pyxsd.pipeline.yaml" not in sys.modules
assert "YamlImportAdapter" in pyxsd.pipeline.__all__
pyxsd.pipeline.YamlImportAdapter()
assert "yaml" not in sys.modules
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": ""},
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_yaml_guide_examples_execute_and_cover_landed_workflows() -> None:
    blocks = _python_blocks(_read("docs/schemaless-data.md"))
    yaml_blocks = [
        source
        for source in blocks
        if any(
            token in source
            for token in (
                "from_yaml",
                "from_yaml_stream",
                "YamlJsonProjection",
                "YamlImportAdapter",
                "YamlLimits",
            )
        )
    ]
    assert len(yaml_blocks) >= 5
    namespaces = []
    for source in yaml_blocks:
        namespace: dict = {}
        exec(compile(source, "schemaless-data.md[YAML]", "exec"), namespace)
        namespaces.append(namespace)
    assert any("root" in namespace for namespace in namespaces)
    assert any("projected" in namespace for namespace in namespaces)
    assert any("outcome" in namespace for namespace in namespaces)
    assert any("rejected" in namespace for namespace in namespaces)
    assert any("error" in namespace for namespace in namespaces)


def test_yaml_guide_links_and_boundaries_are_clean() -> None:
    text = _read("docs/schemaless-data.md")
    for match in re.findall(r"\{doc\}`([^`]+)`", text):
        name, _, anchor = match.partition("#")
        assert (DOCS / f"{name}.md").is_file(), match
        if anchor:
            assert f"({anchor})=" in (DOCS / f"{name}.md").read_text(encoding="utf-8"), match
    lower = _flat(text).lower()
    for forbidden in (
        "generated by",
        "rendered by",
        "docs/superpowers",
        "/users/",
        "automatically installs",
        "will install",
        "xslt replacement",
    ):
        assert forbidden not in lower, forbidden
    assert "replacement" not in lower
    for name in PUBLIC_YAML_NAMES:
        assert getattr(__import__("pyxsd.schemaless", fromlist=[name]), name) is not None
    assert NativeYamlValue is not None
    assert YamlDocument is not None
    assert YamlDocumentReport is not None
    assert YamlJsonProjection is not None
    assert YamlLimitError is not None
    assert YamlLimits is not None
    assert YamlParseError is not None
    assert YamlProjectionError is not None
    assert YamlStream is not None
    assert from_yaml is not None
    assert from_yaml_stream is not None
