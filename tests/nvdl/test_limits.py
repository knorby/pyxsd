"""Every ``NvdlLimits`` field at its exact boundary and first crossing.

Each case is parameterized twice: once with the smallest budget that
crosses the field (``observed == configured + 1`` at the first crossing,
with the stable stage named) and once at the exact budget (which must
succeed).  All cases run through the public ``pyxsd.nvdl.compile`` /
``NvdlProgram.dispatch`` path, not the individual builders, so the budgets
are pinned where callers observe them.  The deferred pre-filter
``max_candidates`` case generates three candidates while clause 8.6
filtering keeps only two survivors: the budget charges generated
candidates, so a limit of two fails although the survivors would fit.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

import pyxsd.nvdl as nvdl
from pyxsd.nvdl import NvdlLimits
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    SourceRef,
)
from pyxsd.xdm.nodes import XdmDocument

NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
VALID_XSD = f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root" type="xs:string"/></xs:schema>'

ATTACH_SCRIPT = (
    f'<rules xmlns="{NS}"><anyNamespace match="elements"><attach/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace></rules>'
)
# A lifted nested mode on an attach action: authored root mode plus one
# generated mode, with no referenced schema to load.
MODES_SCRIPT = (
    f'<rules xmlns="{NS}" startMode="root"><mode name="root">'
    '<namespace ns="urn:a"><attach><mode><anyNamespace><attach/></anyNamespace></mode>'
    "</attach></namespace></mode></rules>"
)
# Generated candidates: 3 (two interpretations of the doc duty at sizes 1
# and 3 elements, one embed duty).  Clause 8.6 keeps the maximal doc
# candidate plus the embed candidate: 2 survivors.
GROWTH_SCRIPT = (
    f'<rules xmlns="{NS}" startMode="root">'
    '<mode name="root"><namespace ns="urn:doc"><allow useMode="inner"/></namespace></mode>'
    '<mode name="inner"><namespace ns="urn:embed"><allow/><attach/></namespace></mode>'
    "</rules>"
)
GROWTH_INSTANCE = '<doc xmlns="urn:doc"><e:embed xmlns:e="urn:embed"><e:leaf/></e:embed></doc>'
SECTION_INSTANCE = '<root xmlns="urn:a" xmlns:q="urn:q" plain="1" q:n="2"/>'


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def compile_text(text: str, **kwargs):
    return nvdl.compile(io.BytesIO(text.encode()), **kwargs)


def _case_script_elements(tmp_path, policy_factory, limits):
    # ATTACH_SCRIPT holds 5 elements: rules, two anyNamespace rules, and
    # one attach action in each.
    return compile_text(ATTACH_SCRIPT, limits=limits)


def _case_modes(tmp_path, policy_factory, limits):
    return compile_text(MODES_SCRIPT, limits=limits)


def _case_sections(tmp_path, policy_factory, limits):
    program = compile_text(ATTACH_SCRIPT, limits=limits)
    return program.dispatch(pipeline_document(SECTION_INSTANCE))


def _case_interpretations(tmp_path, policy_factory, limits):
    program = compile_text(GROWTH_SCRIPT, limits=limits)
    return program.dispatch(pipeline_document(GROWTH_INSTANCE))


def _case_candidates(tmp_path, policy_factory, limits):
    program = compile_text(GROWTH_SCRIPT, limits=limits)
    return program.dispatch(pipeline_document(GROWTH_INSTANCE))


def _case_candidate_elements(tmp_path, policy_factory, limits):
    program = compile_text(GROWTH_SCRIPT, limits=limits)
    return program.dispatch(pipeline_document(GROWTH_INSTANCE))


def _case_schema_resources(tmp_path, policy_factory, limits):
    policy = policy_factory({"a.xsd": VALID_XSD.encode(), "b.xsd": VALID_XSD.encode()})
    script = (
        f'<rules xmlns="{NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements">'
        '<validate schema="a.xsd" useMode="m"/><validate schema="b.xsd" useMode="m"/>'
        "</anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    return compile_text(script, resource_policy=policy, limits=limits)


def _cycle_script(target: str) -> str:
    return (
        f'<rules xmlns="{NS}" startMode="m"><mode name="m">'
        f'<anyNamespace match="elements"><validate schema="{target}" useMode="m"/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )


def _case_schema_depth(tmp_path: Path, policy_factory, limits):
    # top -> b (depth 1) -> c (depth 2) -> schema.xsd (depth 3).
    (tmp_path / "schema.xsd").write_text(VALID_XSD, encoding="utf-8")
    (tmp_path / "c.nvdl").write_text(_cycle_script("schema.xsd"), encoding="utf-8")
    (tmp_path / "b.nvdl").write_text(_cycle_script("c.nvdl"), encoding="utf-8")
    top = tmp_path / "top.nvdl"
    top.write_text(_cycle_script("b.nvdl"), encoding="utf-8")
    return nvdl.compile(str(top), limits=limits)


# (budget, stage, first-crossing kwargs, exact-boundary kwargs, observed, builder)
_CASES = [
    pytest.param(
        "max_script_elements",
        "parse",
        {"max_script_elements": 4},
        {"max_script_elements": 5},
        5,
        _case_script_elements,
        id="max_script_elements",
    ),
    pytest.param(
        "max_modes",
        "simplify",
        {"max_modes": 1},
        {"max_modes": 2},
        2,
        _case_modes,
        id="max_modes",
    ),
    pytest.param(
        "max_sections",
        "sections",
        {"max_sections": 2},
        {"max_sections": 3},
        3,
        _case_sections,
        id="max_sections",
    ),
    pytest.param(
        "max_interpretations",
        "interpretations",
        {"max_interpretations": 1},
        {"max_interpretations": 2},
        2,
        _case_interpretations,
        id="max_interpretations",
    ),
    pytest.param(
        "max_candidates",
        "candidates",
        {"max_candidates": 2},
        {"max_candidates": 3},
        3,
        _case_candidates,
        id="max_candidates",
    ),
    pytest.param(
        "max_candidate_elements",
        "candidates",
        {"max_candidate_elements": 5},
        {"max_candidate_elements": 6},
        6,
        _case_candidate_elements,
        id="max_candidate_elements",
    ),
    pytest.param(
        "max_schema_resources",
        "schema-load",
        {"max_schema_resources": 1},
        {"max_schema_resources": 2},
        2,
        _case_schema_resources,
        id="max_schema_resources",
    ),
    pytest.param(
        "max_schema_depth",
        "schema-load",
        {"max_schema_depth": 2},
        {"max_schema_depth": 3},
        3,
        _case_schema_depth,
        id="max_schema_depth",
    ),
]


@pytest.mark.parametrize(
    "budget,stage,crossing,boundary,observed,builder",
    _CASES,
)
def test_every_limit_field_crosses_at_first_excess_and_passes_at_boundary(
    budget, stage, crossing, boundary, observed, builder, tmp_path, policy_factory
):
    from pyxsd.nvdl.errors import NvdlLimitError

    with pytest.raises(NvdlLimitError) as caught:
        builder(tmp_path, policy_factory, NvdlLimits(**crossing))
    error = caught.value
    assert error.stage == stage
    assert error.budget == budget
    assert error.configured == crossing[budget]
    assert error.observed == observed == error.configured + 1
    assert error.code == "nvdl-limit-exceeded"
    assert error.location is not None

    # The exact budget succeeds (fresh tmp subdir state is irrelevant: the
    # builders are idempotent over the same tmp_path).
    result = builder(tmp_path, policy_factory, NvdlLimits(**boundary))
    assert result is not None


def test_max_candidates_charges_generated_before_filtering(tmp_path):
    # Deferred pre-filter control: with the exact generated budget the
    # dispatch succeeds and clause 8.6 filtering keeps 2 of 3 generated
    # candidates, proving the crossing case above failed on generation,
    # not on the survivor count.
    program = compile_text(GROWTH_SCRIPT, limits=NvdlLimits(max_candidates=3))
    dispatch = program.dispatch(pipeline_document(GROWTH_INSTANCE))
    assert len(dispatch.candidates) == 2
    assert len(dispatch.interpretations) == 2

    with pytest.raises(nvdl.NvdlLimitError) as caught:
        compile_text(GROWTH_SCRIPT, limits=NvdlLimits(max_candidates=2)).dispatch(
            pipeline_document(GROWTH_INSTANCE)
        )
    assert caught.value.budget == "max_candidates"
    assert caught.value.observed == 3


def test_max_candidate_elements_is_cumulative_across_generated_candidates():
    # Generated element total is 6 even though only 2 candidates survive.
    program = compile_text(GROWTH_SCRIPT, limits=NvdlLimits(max_candidate_elements=6))
    dispatch = program.dispatch(pipeline_document(GROWTH_INSTANCE))
    assert len(dispatch.candidates) == 2
    total = sum(c.descendant_element_count + 1 for c in dispatch.candidates)
    assert total < 6  # survivors alone would fit the smaller budget below
    with pytest.raises(nvdl.NvdlLimitError) as caught:
        compile_text(GROWTH_SCRIPT, limits=NvdlLimits(max_candidate_elements=5)).dispatch(
            pipeline_document(GROWTH_INSTANCE)
        )
    assert caught.value.budget == "max_candidate_elements"
    assert caught.value.observed == 6
