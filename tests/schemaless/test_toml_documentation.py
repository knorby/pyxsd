"""The shared native-data guide documents and runs native TOML workflows."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
GUIDE = DOCS / "schemaless-data.md"

TOML_WORKFLOWS = {
    "XDM": ("XdmArray", "XdmAtomic", "to_xdm()"),
    "XML mapping": ("XmlMapping.compact(", "to_xml("),
    "deterministic TOML output": ("negative_zero = -0.0", "doc.to_toml()"),
    "explicit JSON projection": ("config.to_json_document(", "encoded.to_data()"),
    "projected JSON Schema": (
        "to_json_document(",
        "validated = from_data(",
        "json_schema=",
    ),
}


def _python_blocks(markdown: str) -> list[str]:
    """Return every fenced ``python`` block in document order."""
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


def test_native_toml_is_documented_with_explicit_json_projection():
    text = GUIDE.read_text(encoding="utf-8")
    assert "Native TOML" in text
    assert "TomlJsonProjection" in text
    assert "signed 64-bit" in text
    assert "xs:double" in text
    assert "does not preserve comments" in text


def test_capability_lists_include_native_toml():
    guide = " ".join(GUIDE.read_text(encoding="utf-8").split())
    index = (DOCS / "index.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    assert "native JSON and TOML documents" in index
    assert "native JSON or TOML" in index
    assert "native TOML values" in readme
    assert "native JSON or TOML" in readme
    assert "project TOML explicitly into JSON" in readme
    assert "Native TOML documents" in changelog
    assert "{doc}`schemaless-data`" in index
    # Schema guidance is scoped to JSON documents, not implied for native TOML.
    assert "JSON Schema/OpenAPI guidance evaluates a JSON document" in guide
    assert "JSON Schema/OpenAPI guidance for JSON documents" in readme
    assert "schema-guided XML mapping also takes a JSON document" in guide


def test_every_matching_capability_list_names_native_toml():
    def flat(name):
        return " ".join((DOCS / name).read_text(encoding="utf-8").split())

    api = flat("api.md")
    workflows = flat("data-workflows.md")
    comparison = flat("comparison-xsdata.md")
    integrations = flat("integrations.md")
    guide = flat("schemaless-data.md")
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    conf = (DOCS / "conf.py").read_text(encoding="utf-8")

    assert "## Schemaless XML, native JSON, and native TOML" in api
    assert "schemaless XML, native JSON, native TOML" in api
    for name in (
        "TomlDocument",
        "from_toml",
        "from_toml_data",
        "TomlLimits",
        "TomlJsonProjection",
        "TomlParseError",
        "TomlLimitError",
        "TomlProjectionError",
    ):
        assert name in api
    assert "Root name and per-pointer rules for native JSON/TOML-to-XML projection." in api

    assert "keep native JSON or TOML" in workflows
    assert "explicit XML or JSON projection" in workflows
    assert "APIs handle XML, JSON, and TOML without generated bindings or a schema." in comparison
    assert "Native schemaless XML, native JSON, and native TOML need none of these extras" in (
        integrations
    )
    assert "Native XML/JSON/TOML processing needs no integration extra" in readme
    assert "convert XML/JSON/TOML data" in conf

    assert "explicit mapping or projection policy" in guide
    assert "`from_toml()` parses TOML text, bytes, `bytearray`, `memoryview`, or a stream" in guide


def test_documented_toml_examples_are_runnable():
    blocks = _python_blocks(GUIDE.read_text(encoding="utf-8"))
    toml_blocks = [block for block in blocks if "from_toml(" in block]
    assert toml_blocks
    for workflow, tokens in TOML_WORKFLOWS.items():
        assert any(all(token in block for token in tokens) for block in toml_blocks), (
            f"no TOML example demonstrates {workflow}"
        )

    for index, source in enumerate(blocks):
        if "from_toml(" not in source:
            continue
        namespace: dict = {}
        exec(compile(source, f"schemaless-data.md[{index}]", "exec"), namespace)


def test_toml_rejection_examples_fail_on_unexpected_success():
    blocks = _python_blocks(GUIDE.read_text(encoding="utf-8"))
    guided = next(block for block in blocks if "json-projection-required" in block)
    projection = next(block for block in blocks if "toml-json-projection" in block)
    assert "guided_failure is not None" in guided
    assert "projection_failure is not None" in projection
