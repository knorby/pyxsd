"""Portable XSLT skill discovery, documentation, and executable examples."""

import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from pyxsd import __version__
from pyxsd.skills import SkillInfo, export_skill, list_skills

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "src/pyxsd/skills"
NAME = "pyxsd-xslt"
EXPECTED = {"pyxsd-cli", "pyxsd-development", "pyxsd-mcp", "pyxsd-xml-doctor", NAME}
FIXTURES = ROOT / "tests/fixtures/xslt/docs"
PUBLIC_DOCS = {
    "https://pyxsd.knorby.com/cli.html": "docs/cli.md",
    "https://pyxsd.knorby.com/mcp.html": "docs/mcp.md",
    "https://pyxsd.knorby.com/relax-ng.html": "docs/relax-ng.md",
    "https://pyxsd.knorby.com/schematron.html": "docs/schematron.md",
    "https://pyxsd.knorby.com/xslt.html": "docs/xslt.md",
}


@pytest.fixture
def xslt_skill() -> str:
    path = SKILLS / NAME / "SKILL.md"
    assert path.is_file(), path
    return path.read_text(encoding="utf-8")


def test_discovery_lists_exactly_one_new_skill() -> None:
    assert {skill.name for skill in list_skills()} == EXPECTED


def test_frontmatter_is_discoverable(xslt_skill: str) -> None:
    opening, header, _body = xslt_skill.split("---\n", 2)
    assert opening == ""
    fields = dict(line.split(": ", 1) for line in header.splitlines())
    assert set(fields) == {"name", "description"}
    assert fields["name"] == NAME
    description = fields["description"]
    assert description.startswith("Use when ")
    assert not re.search(r"\b(I|we|you|your)\b", description, re.IGNORECASE)
    assert len(header) <= 1024
    assert description.index("XSLT stylesheet") < 25
    for trigger in (
        "compile reuse",
        "XSD",
        "RELAX NG",
        "source/target validation",
        "principal/secondary",
        "namespace",
        "resolver",
        "parameter",
        "result-shape",
        "limit",
        "CLI/MCP",
    ):
        assert trigger in description
    assert SkillInfo(NAME, description) in list_skills()


def test_export_matches_packaged_skill_and_shared_references(
    xslt_skill: str, tmp_path: Path
) -> None:
    exported = export_skill(NAME, tmp_path)
    assert (exported / "SKILL.md").read_text(encoding="utf-8") == xslt_skill
    assert {path.name for path in exported.iterdir()} == {"SKILL.md", "references"}
    assert {path.name: path.read_bytes() for path in (exported / "references").glob("*.md")} == {
        path.name: path.read_bytes() for path in (SKILLS / "references").glob("*.md")
    }


def test_skill_links_target_public_documentation(xslt_skill: str) -> None:
    links = set(re.findall(r"\]\(([^)]+)\)", xslt_skill))
    assert links == PUBLIC_DOCS.keys()
    for link in links:
        assert (ROOT / PUBLIC_DOCS[link]).is_file()


@pytest.mark.parametrize(
    "path",
    [
        "src/pyxsd/skills/pyxsd-xslt/SKILL.md",
        "src/pyxsd/skills/pyxsd-cli/SKILL.md",
        "src/pyxsd/skills/pyxsd-mcp/SKILL.md",
        "src/pyxsd/skills/pyxsd-development/SKILL.md",
        "docs/skills.md",
    ],
)
def test_guidance_is_portable(path: str) -> None:
    source = ROOT / path
    assert source.is_file(), source
    text = source.read_text(encoding="utf-8")
    for forbidden in ("docs/superpowers", ".superpowers", "/Users", "AGENTS.local.md", "../"):
        assert forbidden not in text


@pytest.mark.skipif("PYXSD_DIST_DIR" not in os.environ, reason="requires fresh built archives")
def test_wheel_and_sdist_bundle_exact_skills_and_references() -> None:
    dist = Path(os.environ["PYXSD_DIST_DIR"])
    (wheel,) = dist.glob(f"pyxsd-{__version__}-*.whl")
    project = f"pyxsd-{__version__}"
    assets = {f"{name}/SKILL.md": (SKILLS / name / "SKILL.md").read_bytes() for name in EXPECTED}
    assets.update(
        {
            f"references/{path.name}": path.read_bytes()
            for path in (SKILLS / "references").glob("*.md")
        }
    )
    with zipfile.ZipFile(wheel) as archive:
        prefix = "pyxsd/skills/"
        assert {
            path.removeprefix(prefix): archive.read(path)
            for path in archive.namelist()
            if path.startswith(prefix) and path.endswith(".md")
        } == assets
    with tarfile.open(dist / f"{project}.tar.gz") as source:
        prefix = f"{project}/src/pyxsd/skills/"
        names = source.getnames()
        assert {
            path.removeprefix(prefix)
            for path in names
            if path.startswith(prefix) and path.endswith(".md")
        } == assets.keys()
        for path, expected in assets.items():
            member = source.extractfile(prefix + path)
            assert member is not None
            with member:
                assert member.read() == expected
        assert {f"{project}/{path}" for path in PUBLIC_DOCS.values()} <= set(names)
        fixtures = {
            path.relative_to(ROOT).as_posix() for path in FIXTURES.rglob("*") if path.is_file()
        }
        assert {f"{project}/{path}" for path in fixtures} <= set(names)


def test_skill_cli_examples_run_with_declared_inputs_and_outputs(
    xslt_skill: str, tmp_path: Path
) -> None:
    _, commands, _ = re.split(r"```bash\n|```", xslt_skill, maxsplit=2)
    report, stdin, absent = (shlex.split(line) for line in commands.strip().splitlines())
    inputs = tmp_path / "inputs"
    shutil.copytree(FIXTURES, inputs)
    assert stdin[-2:] == ["<", "orders.xml"]
    for command, supplied, expected in (
        (report, b"", b"<summary>2</summary>"),
        (stdin[:-2], (inputs / stdin[-1]).read_bytes(), b"<summary>2</summary>"),
        (absent, b"", b"ready"),
    ):
        assert command[:2] == ["pyxsd", "xslt"]
        result = subprocess.run(
            [sys.executable, "-m", *command],
            cwd=inputs,
            input=supplied,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == expected
    assert (inputs / "results/detail.txt").read_bytes() == b"full"
    assert {path.relative_to(inputs) for path in inputs.rglob("*") if path.is_file()} == {
        path.relative_to(FIXTURES) for path in FIXTURES.rglob("*") if path.is_file()
    } | {Path("results/detail.txt")}


@pytest.mark.parametrize(
    "contract, terms",
    [
        (
            "compile and invoke separately",
            (
                "XsltProcessor.compile",
                "CompiledStylesheet.transform",
                "conditional compilation",
                "compiled global",
                "pyxsd.xslt.errors.XsltStaticError",
            ),
        ),
        (
            "validate the XML tree, not its serialization",
            (
                "capture_xdm=True",
                "require_valid()",
                'delivery="document"',
                "to_document(None)",
                "to_document(target_schema)",
                "without reserialization",
                "lexical XDM",
                "RELAX NG annotations are not XSD type annotations",
                "schema-aware XSLT",
            ),
        ),
        (
            "resolve lexical prefixes in the correct context",
            (
                "lexical QName",
                "principal stylesheet root",
                "EQName",
                "Clark",
                "string values",
                "--param",
                "--static-param",
                "parameters",
                "static_parameters",
                "Static EQNames do not bind in Python or MCP",
                "runtime EQNames do bind",
            ),
        ),
        (
            "apply policy before construction and explicit writes",
            (
                "resource_policy",
                "output_policy",
                "before constructing",
                "again on write",
                "ExecutionLimits",
                "no file or network writes",
                "--result-dir",
                "principal bytes",
                "as_transform(target_schema=target_schema, on_result=None)",
                "secondary results or messages",
            ),
        ),
        (
            "distinguish invalid XML from unsupported result shape",
            (
                "atomic value inside a result element",
                "bare atomic",
                "text-only",
                "result_shape",
                "`0` success",
                "`1` invalid",
                "`2` usage",
                "`3` operational fault",
            ),
        ),
        (
            "use clean MCP capture",
            (
                "pyxsd_preview_transform",
                '"kind": "xslt"',
                "execution_backend=disabled",
                "trusted-local",
                "resources",
                "candidate",
                "xslt.secondary",
                "pyxsd_read_artifact",
                "cache=bypass",
                "no result cache",
            ),
        ),
        (
            "route standalone Schematron separately",
            (
                "pyxsd-cli",
                "pyxsd-mcp",
                "pyxsd schematron --schema RULES INSTANCE",
                "pyxsd_schematron_validate",
                "pyxsd_schematron_validate_documents",
                "SchemaRef",
            ),
        ),
    ],
)
def test_skill_covers_workflow_contract(
    xslt_skill: str, contract: str, terms: tuple[str, ...]
) -> None:
    text = " ".join(xslt_skill.split())
    assert not (missing := [term for term in terms if term not in text]), (contract, missing)


@pytest.mark.parametrize(
    "path, terms",
    [
        ("pyxsd-cli", ("pyxsd-xslt", "pyxsd xslt", "pyxsd schematron --schema RULES INSTANCE")),
        (
            "pyxsd-mcp",
            (
                "pyxsd-xslt",
                '"kind": "xslt"',
                "pyxsd_schematron_validate",
                "pyxsd_schematron_validate_documents",
            ),
        ),
        (
            "pyxsd-development",
            (
                "pyxsd-xslt",
                "xslt-engine",
                "xslt-operations",
                "Schematron",
                "pyxsd-cli",
                "pyxsd-mcp",
            ),
        ),
    ],
)
def test_existing_skills_route_to_dedicated_workflows(path: str, terms: tuple[str, ...]) -> None:
    source = (SKILLS / path / "SKILL.md").read_text(encoding="utf-8")
    _, header, body = source.split("---\n", 2)
    assert f"name: {path}\n" in header
    assert "disable-model-invocation" not in header
    assert not (missing := [term for term in terms if term not in " ".join(body.split())]), missing


def test_development_description_covers_xslt_compile_reuse_and_schematron_routing() -> None:
    description = next(
        skill.description for skill in list_skills() if skill.name == "pyxsd-development"
    )
    assert description.startswith("Build Python bindings from XML Schemas")
    assert "XSLT compile-once workflows and engine suites" in description
    assert "Schematron routing" in description


def test_skill_index_routes_xslt_and_schematron_separately() -> None:
    text = " ".join((ROOT / "docs/skills.md").read_text(encoding="utf-8").split())
    assert "**pyxsd-xslt**" in text
    assert "all five skills" in text
    assert "Schematron" in text
    assert "pyxsd-schematron" not in text
