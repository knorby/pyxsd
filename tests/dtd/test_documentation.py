"""Keep the standalone DTD workflows runnable from the guide."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_guide_examples_and_profile():
    text = (ROOT / "docs/dtd.md").read_text(encoding="utf-8")
    for term in (
        "application-selected",
        "document-declared",
        "candidate",
        "finite",
        "DTDLimits.unlimited()",
        "Proper Group/PE Nesting",
        "XML 1.1",
        "proper-group-pe-nesting",
        "uv run python -m tests.xmlts.support fetch",
    ):
        assert term in text
    assert "XSLT replacement" not in text
    examples = re.findall(r"```python\n(.*?)```", text, re.S)
    assert len(examples) >= 2
    for example in examples:
        exec(example, {})


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "CHANGELOG.md",
        "src/pyxsd/skills/pyxsd-cli/SKILL.md",
        "src/pyxsd/skills/pyxsd-mcp/SKILL.md",
        *(
            f"docs/{page}.md"
            for page in (
                "index",
                "api",
                "supported",
                "validation",
                "xsd-validation",
                "xml-security",
                "architecture",
                "comparison-lxml",
                "comparison-xsdata",
                "comparison-xmlschema",
                "cli",
                "mcp",
                "relax-ng",
            )
        ),
    ],
)
def test_workflow_discoverable(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert any(
        key in text
        for key in ("`dtd`", "pyxsd.dtd ", "pyxsd.dtd`", "/dtd.html", 'language = "dtd"')
    )
