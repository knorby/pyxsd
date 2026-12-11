"""Offline pinned Jing NVDL corpus (D4 Task 9).

Every expectation in the vendored catalog runs here; there is no
expected-failure baseline and no network access. The catalog and its
embedded resources are verified against ``SOURCES.json`` and the pinned
upstream hashes.
"""

from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import pytest
from jing_runner import (
    CorpusResourcePolicy,
    JingCase,
    JingInstance,
    _tag_end,
    load_cases,
    run_case,
)

from pyxsd.resource_policy import ResourceData, ResourcePolicyError

CORPUS_DIR = Path(__file__).parent / "corpus"
CATALOG = CORPUS_DIR / "nvdltest.xml"
PINNED_COMMIT = "263a35a5e3ebbfccf8eb9752077e59cde9acc9a1"
PINNED_CATALOG_SHA256 = "8e81b2bfbf9a46e356a1093e58cd5e0bbb18b65fabef1f25085e3b59dabf1874"
NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
ALLOW_ALL_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}"><anyNamespace><allow/></anyNamespace></rules>'
).encode()


@pytest.fixture(scope="module")
def cases() -> tuple[JingCase, ...]:
    return load_cases(CATALOG)


def test_catalog_inventory_is_exactly_the_pinned_shape(cases):
    assert len(cases) == 12
    assert [case.name for case in cases] == [f"case-{index:02d}" for index in range(12)]
    assert sum(case.script_expected == "correct" for case in cases) == 10
    assert sum(case.script_expected == "incorrect" for case in cases) == 2
    valid = sum(instance.expected == "valid" for case in cases for instance in case.instances)
    invalid = sum(instance.expected == "invalid" for case in cases for instance in case.instances)
    assert (valid, invalid) == (30, 23)
    assert valid + invalid == 53
    assert sum(len(case.instances) for case in cases) == 53


def test_catalog_sha256_matches_the_pinned_upstream_digest():
    assert hashlib.sha256(CATALOG.read_bytes()).hexdigest() == PINNED_CATALOG_SHA256


def test_sources_manifest_matches_catalog_and_extracted_resources(cases):
    manifest = json.loads((CORPUS_DIR / "SOURCES.json").read_text(encoding="utf-8"))
    upstream = manifest["upstream"]
    assert upstream["commit"] == PINNED_COMMIT
    assert upstream["repository"] == "https://github.com/relaxng/jing-trang"
    assert (
        upstream["catalog_url"]
        == f"https://raw.githubusercontent.com/relaxng/jing-trang/{PINNED_COMMIT}"
        "/mod/nvdl/test/nvdltest.xml"
    )
    assert upstream["catalog_sha256"] == PINNED_CATALOG_SHA256
    assert manifest["catalog"] == {"path": "nvdltest.xml", "sha256": PINNED_CATALOG_SHA256}
    assert manifest["counts"] == {
        "cases": 12,
        "correct": 10,
        "incorrect": 2,
        "valid": 30,
        "invalid": 23,
    }

    expected = {}
    for case in cases:
        for name, content in case.resources:
            expected[(case.index, name)] = content
    recorded = {}
    for entry in manifest["resources"]:
        key = (entry["case_index"], entry["name"])
        assert key not in recorded
        recorded[key] = entry
        vendored = (CORPUS_DIR / entry["path"]).read_bytes()
        assert vendored == expected[key]
        assert entry["case_name"] == f"case-{entry['case_index']:02d}"
        assert entry["path"] == f"resources/case-{entry['case_index']:02d}/{entry['name']}"
        assert entry["sha256"] == hashlib.sha256(vendored).hexdigest()
        assert entry["size"] == len(vendored)
    assert recorded.keys() == expected.keys()
    assert len(recorded) == 13


def test_upstream_notices_record_provenance_and_license():
    notices = (CORPUS_DIR / "UPSTREAM-NOTICES.txt").read_text(encoding="utf-8")
    assert PINNED_COMMIT in notices
    assert PINNED_CATALOG_SHA256 in notices
    assert "Thai Open Source Software Center Ltd" in notices
    assert "soap-envelope.xsd" in notices


def _cases_for_ids() -> tuple[JingCase, ...]:
    return load_cases(CATALOG)


@pytest.mark.parametrize("case", _cases_for_ids(), ids=lambda case: case.name)
def test_corpus_case(case):
    outcome = run_case(case)
    assert outcome.case_name == case.name
    if case.script_expected == "correct":
        assert outcome.script_outcome == "correct", outcome.detail
    else:
        assert outcome.script_outcome == "script-error", outcome.detail
        assert outcome.instance_outcomes == ()
        return
    assert outcome.instance_outcomes == tuple(instance.expected for instance in case.instances), (
        outcome.detail
    )


def test_embedded_resources_cover_mns_rnc_xsd_and_rng(cases):
    by_name: dict[str, set[int]] = {}
    for case in cases:
        for name, _content in case.resources:
            by_name.setdefault(name.rsplit(".", 1)[-1], set()).add(case.index)
    assert by_name["mns"] == {8, 9}
    assert by_name["rnc"] == {5, 7, 11}
    assert by_name["xsd"] == {10, 11}
    assert by_name["rng"] == {4, 5, 10}
    # Case 4 and 5 embed the same XHTML payload under different wrapper
    # grammars; both copies must survive extraction independently.
    case4 = dict(cases[4].resources)
    case5 = dict(cases[5].resources)
    assert case4["xhtml.rng"] != case5["ibtwsh6.rng"]
    assert b"http://www.w3.org/1999/xhtml" in case4["xhtml.rng"]


def test_policy_read_exact_basename_and_unknown():
    policy = CorpusResourcePolicy({"schema.rng": b"<grammar/>"})
    exact = policy.read("schema.rng", base=None, purpose="schema")
    assert exact == ResourceData("nvdl-corpus/schema.rng", b"<grammar/>")
    based = policy.read("schema.rng", base="nvdl-corpus/other.rng", purpose="schema")
    assert based.content == b"<grammar/>"
    pathed = policy.read("/some/dir/schema.rng", base=None, purpose="schema")
    assert pathed.source_id == "nvdl-corpus/schema.rng"
    with pytest.raises(ResourcePolicyError, match="unknown"):
        policy.read("missing.rng", base=None, purpose="schema")
    assert [read[0] for read in policy.reads] == [
        "schema.rng",
        "schema.rng",
        "/some/dir/schema.rng",
        "missing.rng",
    ]


def test_policy_parse_populates_namespace_context_and_rejects_dtd():
    from pyxsd.namespaces import NamespaceContext

    policy = CorpusResourcePolicy({})
    context = NamespaceContext()
    root = policy.parse(ResourceData("memory", f'<foo xmlns="{NVDL_NS}"/>'.encode()), context)
    assert root.tag == f"{{{NVDL_NS}}}foo"
    with pytest.raises(ResourcePolicyError, match="DOCTYPE"):
        policy.parse(
            ResourceData("memory", b"<!DOCTYPE foo [<!ENTITY x 'y'>]><foo/>"),
            NamespaceContext(),
        )


def _write_catalog(tmp_path, text: str) -> Path:
    path = tmp_path / "catalog.xml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_cases_extracts_element_and_text_resources(tmp_path):
    catalog = _write_catalog(
        tmp_path,
        "<testSuite><testCase>"
        '<resource name="a.rng"><grammar xmlns="http://relaxng.org/ns/structure/1.0"/></resource>'
        '<resource name="b.rnc">start = empty\n</resource>'
        '<resource name="empty.rnc"/>'
        f'<correct><rules xmlns="{NVDL_NS}"/></correct>'
        '<valid><foo xmlns="http://www.example.org/a"/></valid>'
        "</testCase></testSuite>",
    )
    [case] = load_cases(catalog)
    assert case.name == "case-00"
    assert case.script_expected == "correct"
    assert dict(case.resources) == {
        "a.rng": b'<grammar xmlns="http://relaxng.org/ns/structure/1.0"/>',
        "b.rnc": b"start = empty\n",
        "empty.rnc": b"",
    }
    assert case.instances == (
        JingInstance(
            name="case-00/valid/0",
            expected="valid",
            xml=b'<foo xmlns="http://www.example.org/a"/>',
        ),
    )


def test_load_cases_rejects_malformed_catalog(tmp_path):
    with pytest.raises(ET.ParseError):
        load_cases(_write_catalog(tmp_path, "<testSuite><testCase>"))


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("<other/>", "testSuite"),
        ("<testSuite><other/></testSuite>", "testCase"),
        ("<testSuite><testCase/></testSuite>", "exactly one"),
        (
            "<testSuite><testCase><correct><rules/></correct>"
            "<incorrect><rules/></incorrect></testCase></testSuite>",
            "exactly one",
        ),
        ("<testSuite><testCase><correct/></testCase></testSuite>", "exactly one child"),
        (
            f'<testSuite><testCase><correct><rules xmlns="{NVDL_NS}"/></correct>'
            "<valid/></testCase></testSuite>",
            "exactly one child",
        ),
        (
            "<testSuite><testCase><correct><rules/></correct><bogus/></testCase></testSuite>",
            "unknown",
        ),
        (
            '<testSuite><testCase><resource name="a.rng"><g/><g/></resource>'
            "<correct><rules/></correct></testCase></testSuite>",
            "exactly one child",
        ),
        (
            "<testSuite><testCase><resource><g/></resource>"
            "<correct><rules/></correct></testCase></testSuite>",
            "requires a name",
        ),
        (
            '<testSuite><testCase><resource name="a.rng"><g/></resource>'
            '<resource name="a.rng"><g/></resource>'
            "<correct><rules/></correct></testCase></testSuite>",
            "duplicate",
        ),
    ],
)
def test_load_cases_rejects_bad_catalog_shapes(tmp_path, text, match):
    with pytest.raises(ValueError, match=match):
        load_cases(_write_catalog(tmp_path, text))


def test_tag_end_respects_quoted_gt_and_rejects_unterminated():
    assert _tag_end(b'<a b="x>y">', 0) == 10
    assert _tag_end(b"<a b='x>y'>", 0) == 10
    with pytest.raises(ValueError, match="unterminated"):
        _tag_end(b"<a", 0)


def _synthetic_case(**overrides) -> JingCase:
    base = JingCase(
        index=0,
        name="case-00",
        script_expected="correct",
        script=ALLOW_ALL_SCRIPT,
        resources=(),
        instances=(),
    )
    return replace(base, **overrides)


def test_run_case_classifies_script_error_operational_and_instance_operational():
    script_error = run_case(_synthetic_case(script=b"<not-rules/>"))
    assert script_error.script_outcome == "script-error"
    assert script_error.instance_outcomes == ()
    assert "ParseError" in script_error.detail or "NvdlScriptError" in script_error.detail

    missing = (
        f'<rules xmlns="{NVDL_NS}"><anyNamespace>'
        '<validate schema="missing.rng"/></anyNamespace></rules>'
    ).encode()
    operational = run_case(_synthetic_case(script=missing))
    assert operational.script_outcome == "operational"
    assert operational.detail

    malformed_instance = JingInstance("case-00/valid/0", "valid", b"<foo")
    outcome = run_case(_synthetic_case(instances=(malformed_instance,)))
    assert outcome.script_outcome == "correct"
    assert outcome.instance_outcomes == ("operational",)
    assert "case-00/valid/0" in outcome.detail


def test_run_case_distinguishes_valid_and_invalid_without_exceptions():
    case = _synthetic_case(
        instances=(
            JingInstance("case-00/valid/0", "valid", b"<foo/>"),
            JingInstance("case-00/invalid/1", "invalid", b"<bar/>"),
        )
    )
    outcome = run_case(case)
    assert outcome.instance_outcomes == ("valid", "valid")
    assert outcome.detail == ""
