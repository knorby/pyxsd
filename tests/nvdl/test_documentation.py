"""Public NVDL surface, support documentation, and executable guide examples.

The exact export contract is the supported ``pyxsd.nvdl`` root: private
module paths stay internal.  The guide examples are extracted from
``docs/nvdl.md`` and executed, so the published XSD and RELAX NG snippets
are the code these tests run.  Source action IDs (for example
``main/rule1/validate-1``) name the authored validate action in the simple
script, while the derived D2 node ID (``nvdl/<candidate_id>``) names the
plan node; the two namespaces stay distinct.

Note on the brief's illustrative ``rules/validate-1`` spelling: the approved
implementation formats action IDs as ``<mode>/rule<N>/<kind>-<M>`` (the rule
segment keeps two rules in one mode from colliding), so a mode named
``rules`` would yield ``rules/rule1/validate-1``, never ``rules/validate-1``.
These tests assert the actual documented ID instead of the unreachable
illustrative form.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

import pyxsd.nvdl as nvdl
from pyxsd.nvdl.adapters import XsdCandidateAdapter
from pyxsd.pipeline import Pipeline, Validity
from pyxsd.pipeline.errors import CapabilityUnavailable as PipelineCapabilityUnavailable
from pyxsd.validation import ValidationReport

REPO = Path(__file__).resolve().parents[2]
GUIDE = REPO / "docs" / "nvdl.md"

EXPECTED_ALL = {
    "compile",
    "NvdlProgram",
    "NvdlDispatch",
    "NvdlExtensions",
    "NvdlLimits",
    "NvdlDiagnostic",
    "NvdlScriptError",
    "NvdlLimitError",
    "CapabilityUnavailable",
    "NvdlConcurrencyError",
    "SchemaResourceIdentity",
    "CandidateSchemaAdapter",
    "CandidateAdapterRegistry",
    "SchemaInput",
    "SchemaContext",
    "CandidateContext",
    "CompiledCandidateSchema",
    "NvdlCandidate",
    "CandidateKind",
}

SEVEN_ACTIONS = (
    "validate",
    "allow",
    "reject",
    "attach",
    "unwrap",
    "attachPlaceholder",
    "cancelNestedActions",
)

ADAPTER_FAMILIES = ("predefined", "XSD", "RELAX NG", "Schematron", "DTD", "nested NVDL")


def test_dtd_media_and_candidate_boundary():
    guide = GUIDE.read_text(encoding="utf-8")
    assert "application/xml-dtd" in guide
    assert "candidate-scoped" in guide


INSTANCE_ELEMENTS = (
    "{http://purl.oclc.org/dsdl/nvdl/ns/instance/1.0}placeholder",
    "{http://purl.oclc.org/dsdl/nvdl/ns/instance/1.0}virtualElement",
)

JING_COMMAND = "UV_NO_SYNC=1 uv run pytest tests/nvdl/test_jing.py -q"


def _read(relative: str) -> str:
    return (REPO / relative).read_text(encoding="utf-8")


def _guide_blocks() -> dict[str, str]:
    assert GUIDE.is_file(), f"Missing NVDL guide: {GUIDE}"
    blocks = re.findall(
        r"^```python\n# guide-example: ([\w-]+)\n(.*?)^```$",
        GUIDE.read_text(encoding="utf-8"),
        re.MULTILINE | re.DOTALL,
    )
    assert [name for name, _ in blocks] == ["nvdl-xsd", "nvdl-rng"]
    return dict(blocks)


def _run_guide(name: str) -> dict:
    namespace: dict = {}
    exec(compile(_guide_blocks()[name], str(GUIDE), "exec"), namespace)
    return namespace


# -- public export contract ---------------------------------------------------


def test_public_all_is_exactly_the_supported_names():
    assert len(nvdl.__all__) == len(set(nvdl.__all__)), "duplicate export names"
    assert set(nvdl.__all__) == EXPECTED_ALL
    for name in EXPECTED_ALL:
        assert hasattr(nvdl, name), name
        assert getattr(nvdl, name) is not None
    assert nvdl.CapabilityUnavailable is PipelineCapabilityUnavailable


def test_dispatch_has_no_candidate_set_convenience_property():
    # Task 8 added an undocumented ``candidate_set`` convenience on
    # ``NvdlDispatch``; it is not part of the supported surface (the
    # ``candidates`` tuple is), so it was removed rather than ratified.
    assert not hasattr(nvdl.NvdlDispatch, "candidate_set")


def test_conf_registers_pyxsd_nvdl():
    assert '"pyxsd.nvdl"' in _read("docs/conf.py")


def test_docs_workflow_references_the_renamed_catalog_documentation_test():
    workflow = _read(".github/workflows/docs.yml")
    assert "tests/catalog/test_catalog_documentation.py" in workflow
    assert "tests/catalog/test_documentation.py" not in workflow


def test_public_module_docstring_has_no_internal_d_label():
    docstring = nvdl.__doc__ or ""
    assert "ordinary processing plan" in docstring
    assert not re.search(r"\bD\d+\b", docstring)


def _public_docstrings() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []

    def add(label: str, docstring: str | None) -> None:
        if docstring:
            found.append((label, docstring))

    for name in EXPECTED_ALL:
        obj = getattr(nvdl, name)
        add(name, getattr(obj, "__doc__", None))
        if not inspect.isclass(obj):
            continue
        for member_name, member in inspect.getmembers(obj):
            if member_name.startswith("_"):
                continue
            if isinstance(member, property):
                add(f"{name}.{member_name}", member.fget.__doc__ if member.fget else None)
            elif callable(member):
                add(f"{name}.{member_name}", getattr(member, "__doc__", None))
    add("Pipeline.compile", Pipeline.compile.__doc__)
    return found


def test_all_public_docstrings_have_no_internal_d_labels():
    inspected = _public_docstrings()
    assert len(inspected) >= len(EXPECTED_ALL)
    offenders = [label for label, docstring in inspected if re.search(r"\bD\d+\b", docstring)]
    assert offenders == []


def test_xsd_adapter_summary_documents_global_attribute_fallback():
    summary = " ".join((XsdCandidateAdapter.__doc__ or "").split())
    assert "global attribute declarations" in summary
    assert "virtualElement" in summary
    assert "must itself declare" not in summary


def test_guide_uses_the_mode_inclusion_clause_for_cancel_nested_actions():
    guide = _read("docs/nvdl.md")
    assert "6.4.10" in guide
    assert "6.4.9" not in guide


def test_guide_describes_requested_option_cache_identity():
    guide = " ".join(_read("docs/nvdl.md").split()).lower()
    assert "normalized requested options" in guide
    assert "adapter-effective" in guide


# -- documentation content ----------------------------------------------------


@pytest.mark.parametrize("action", SEVEN_ACTIONS)
def test_guide_names_every_action(action):
    assert re.search(rf"\b{re.escape(action)}\b", _read("docs/nvdl.md"))


@pytest.mark.parametrize("family", ADAPTER_FAMILIES)
def test_guide_names_every_adapter_family(family):
    assert family in _read("docs/nvdl.md")


@pytest.mark.parametrize("element", INSTANCE_ELEMENTS)
def test_guide_names_both_instance_namespace_elements(element):
    assert element in _read("docs/nvdl.md")


def test_guide_documents_strict_extensions_limits_and_jing_command():
    guide = _read("docs/nvdl.md")
    assert "https://pyxsd.invalid/nvdl/extension/1.0" in guide
    assert "nvdl-extension-disabled" in guide
    assert JING_COMMAND in guide
    for field in (
        "max_script_elements",
        "max_modes",
        "max_sections",
        "max_interpretations",
        "max_candidates",
        "max_candidate_elements",
        "max_schema_resources",
        "max_schema_depth",
    ):
        assert field in guide
    # Key capabilities and boundaries, stated precisely.
    for phrase in (
        "Pipeline.compile",
        "document=",
        "dispatch",
        "schema_closure",
        "original_document",
        "final_document",
        "NvdlConcurrencyError",
        "not whole-run mutual exclusion",
        "application/relax-ng-compact-syntax",
        "application/x-rnc",
        "application/xml",
        "text/xml",
    ):
        assert phrase in guide, phrase


def test_readme_index_and_changelog_register_opt_in_nvdl_extensions():
    for relative in ("README.md", "docs/index.md", "CHANGELOG.md"):
        text = " ".join(_read(relative).split())
        assert "opt in" in text.lower(), relative
        assert "candidate-local" in text.lower(), relative


def test_readme_index_and_changelog_mention_coordinated_nvdl_without_overclaims():
    for relative in ("README.md", "docs/index.md", "CHANGELOG.md"):
        text = _read(relative)
        assert "NVDL" in text, relative
        assert "XSLT replacement" not in text
        assert "D4" not in text
        assert "streaming support" not in text


def test_guide_documents_opt_in_extension_execution_and_boundaries():
    guide = " ".join(_read("docs/nvdl.md").split())
    for phrase in (
        "urn:pyxsd:nvdl:extensions:1",
        "NvdlExtensions.BIND_TRANSFORM",
        '<pyx:bind name="invoice" adapter="auto"/>',
        '<pyx:transform name="html"',
        'adapter="auto"',
        "require-valid",
        "catalog:",
        "PlanBuilder",
        "Python composer",
        "original_document",
        "final_document",
        "result.bindings",
        "ActionResult.document",
        "RunProvenance",
        "diagnostics",
        "no sink node",
        "no new result type",
        "display-only remediation",
    ):
        assert phrase in guide, phrase
    for forbidden in (
        "runs arbitrary",
        "executes arbitrary",
        "inline Python",
        "adds a sink",
        "implicit sink",
    ):
        assert forbidden not in guide, forbidden


def test_guide_makes_no_forbidden_claims():
    guide = _read("docs/nvdl.md")
    assert "XSLT replacement" not in guide
    assert "replaces XSLT" not in guide
    assert "D4" not in guide
    assert "streaming support" not in guide
    assert "full-streaming" not in guide


# -- executable guide examples ------------------------------------------------


def _check_valid_example(namespace: dict):
    result = namespace["result"]
    dispatch = namespace["dispatch"]
    document = namespace["document"]
    assert result.validity is Validity.VALID
    assert [candidate.action_id for candidate in dispatch.candidates] == ["main/rule1/validate-1"]
    node_id = f"nvdl/{dispatch.candidates[0].candidate_id}"
    assert node_id != dispatch.candidates[0].action_id
    assert isinstance(result.native_reports[node_id][0], ValidationReport)
    assert result.original_document is result.final_document is document


def _check_invalid_example(namespace: dict, invalid_xml: str):
    program = namespace["program"]
    pipeline_document = namespace["pipeline_document"]
    document = pipeline_document(invalid_xml)
    # Ordinary invalidity: a normal result, no operational exception.
    result = Pipeline().run(Pipeline().compile(program, document=document), document)
    assert result.validity is Validity.INVALID
    assert result.original_document is result.final_document is document
    dispatch = program.dispatch(document)
    assert [candidate.action_id for candidate in dispatch.candidates] == ["main/rule1/validate-1"]
    node_id = f"nvdl/{dispatch.candidates[0].candidate_id}"
    assert node_id != dispatch.candidates[0].action_id
    assert isinstance(result.native_reports[node_id][0], ValidationReport)


def test_documentation_inline_xsd_example_valid_and_invalid():
    namespace = _run_guide("nvdl-xsd")
    _check_valid_example(namespace)
    _check_invalid_example(namespace, "<root><child/></root>")


def test_documentation_inline_rng_example_valid_and_invalid():
    namespace = _run_guide("nvdl-rng")
    _check_valid_example(namespace)
    _check_invalid_example(namespace, "<other>hello</other>")
