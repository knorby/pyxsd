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
    text = Path("docs/schemaless-data.md").read_text(encoding="utf-8")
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
