"""The shared native-data guide documents and runs native TOML workflows."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
GUIDE = DOCS / "schemaless-data.md"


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
    index = (DOCS / "index.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    assert "native JSON and TOML documents" in index
    assert "native JSON or TOML" in index
    assert "native TOML values" in readme
    assert "native JSON or TOML" in readme
    assert "Native TOML documents" in changelog
    assert "{doc}`schemaless-data`" in index


def test_documented_toml_examples_are_runnable():
    blocks = _python_blocks(GUIDE.read_text(encoding="utf-8"))
    for token in ("from_toml(", "to_xdm()", "to_xml(", "json_schema="):
        assert any(token in block for block in blocks), token
    assert any("to_json_document(" in block and "TomlJsonProjection(" in block for block in blocks)
    assert any("to_json_document(" in block and "json_schema=" in block for block in blocks)

    for index, source in enumerate(blocks):
        if not any(
            token in source for token in ("from_toml(", "to_xdm()", "to_xml(", "json_schema=")
        ):
            continue
        namespace: dict = {}
        exec(compile(source, f"schemaless-data.md[{index}]", "exec"), namespace)
