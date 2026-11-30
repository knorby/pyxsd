"""Contract tests for the pinned SchXslt specification corpus harness.

The synthetic tests in this module always run.  They pin the catalog,
disposition, and verdict semantics without needing the vendored corpus.  The
full corpus executes only when ``PYXSD_RUN_SCHEMATRON=1`` is set, which the
``core`` suite runner does; a missing corpus skips that execution with a clear
reason, while a present but malformed corpus fails.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from tests.schematron.catalog import (
    CASE_DIRECTORY,
    MAX_CATALOG_BYTES,
    CatalogError,
    CorpusUnavailable,
    load_cases,
    require_beneath,
    schema_check_kinds,
    validate_expectation,
    validate_path_component,
    validate_relative_path,
)
from tests.schematron.dispositions import (
    Disposition,
    DispositionError,
    load_dispositions,
    plan_cases,
    validate_dispositions,
)
from tests.schematron.driver import (
    ExpectationError,
    SchematronDriver,
    SvrlError,
    evaluate_expectation,
    format_results,
    summarize,
)
from tests.schematron.model import (
    RUN_FULL_CORPUS_ENV,
    SUPPORTED_FEATURES,
    SUPPORTED_QUERY_BINDINGS,
    CaseFailure,
    CasePlan,
    CaseResult,
    CorpusCase,
    ExpectationResult,
    Outcome,
    corpus_enabled,
    validate_case_id,
)

from pyxsd.exceptions import PyXSDError
from pyxsd.schematron import SchematronCompileError, SchematronEvaluationError, SchematronLimitError
from pyxsd.schematron.svrl import SchematronSerializationError

CORPUS = Path(__file__).resolve().parent / "corpus"
DISPOSITIONS = Path(__file__).resolve().parent / "dispositions.toml"
CASE_NAMESPACE = "tag:dmaus@dmaus.name,2019:Schematron:Testsuite"
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"
SVRL_NS = "http://purl.oclc.org/dsdl/svrl"

#: The exact pinned inventory.  Changing it requires reviewing the upstream
#: suite and PROVENANCE.md, not editing this set to match drift.
PINNED_CASE_IDS = frozenset(
    {
        "extends-baseuri-fixup",
        "extends-recursive",
        "include-baseuri-fixup",
        "include-recursive",
        "let-element-content",
        "let-order-global",
        "let-order-pattern",
        "let-order-phase",
        "let-pattern-global",
        "pattern-abstract",
        "pattern-documents",
        "rule-abstract",
        "rule-context-attribute",
        "rule-context-comment",
        "rule-context-element",
        "rule-context-pi",
        "rule-context-root",
        "rule-context-text",
        "rule-order",
        "schema-default-phase",
        "schema-default-phase-token",
        "svrl-diagnostic",
        "svrl-diagnostic-language",
        "svrl-name-context",
        "svrl-name-path",
        "svrl-property",
        "svrl-value-of",
    }
)

DEFAULT_DOCUMENT = '<element xmlns=""/>'
DEFAULT_PATTERN = (
    '<sch:pattern><sch:rule context="/element"><sch:assert test="true()"/></sch:rule></sch:pattern>'
)


def schema_manifest(
    query_binding: str | None = None,
    body: str = DEFAULT_PATTERN,
) -> str:
    binding = "" if query_binding is None else f' queryBinding="{query_binding}"'
    return f'<sch:schema xmlns:sch="{SCHEMATRON_NS}"{binding}>{body}</sch:schema>'


def case_manifest(
    case_id: str,
    *,
    expect_valid: str = "false",
    documents: tuple[str, ...] | None = None,
    schemas: tuple[str, ...] | None = None,
    expectations: tuple[str, ...] = (),
    features: str | None = None,
    phase: str | None = None,
    label: str = "synthetic case",
    document_ref: str = "primary",
) -> str:
    if documents is None:
        documents = (
            f'<document id="primary" filename="document.xml">{DEFAULT_DOCUMENT}</document>',
        )
    if schemas is None:
        schemas = (schema_manifest(),)
    feature_attr = "" if features is None else f' features="{features}"'
    phase_attr = "" if phase is None else f' phase="{phase}"'
    expectation_xml = ""
    if expectations:
        expectation_xml = (
            "<expectations>"
            + "".join(f'<expectation test="{item}"/>' for item in expectations)
            + "</expectations>"
        )
    return (
        f'<testcase xmlns="{CASE_NAMESPACE}" id="{case_id}" '
        f'expectValid="{expect_valid}"{feature_attr}>'
        f"<label>{label}</label>"
        f"<documents>{''.join(documents)}</documents>"
        f'<schemas document="{document_ref}"{phase_attr}>{"".join(schemas)}</schemas>'
        f"{expectation_xml}"
        "</testcase>"
    )


def write_manifest(root: Path, hrefs: tuple[str, ...]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "testsuite.xml"
    cases = "".join(f'<testcase href="{href}"/>' for href in hrefs)
    path.write_text(
        f'<testsuite xmlns="{CASE_NAMESPACE}"><label>synthetic</label>{cases}</testsuite>',
        encoding="utf-8",
    )
    return path


def install_cases(root: Path, cases: dict[str, str]) -> None:
    write_manifest(root, tuple(cases))
    for href, text in cases.items():
        path = root / href
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def load_synthetic(root: Path, cases: dict[str, str]) -> tuple[CorpusCase, ...]:
    install_cases(root, cases)
    return load_cases(root)


def synthetic_case(case_id: str = "alpha", **kwargs: object) -> CorpusCase:
    document = Path(f"{case_id}/document.xml")
    schema = Path(f"{case_id}/schema.sch")
    return CorpusCase(
        id=case_id,
        schema=schema,
        document=document,
        documents=(document,),
        phase=kwargs.get("phase"),  # type: ignore[arg-type]
        expect_valid=kwargs.get("expect_valid", True),  # type: ignore[arg-type]
        query_binding=kwargs.get("query_binding", "xslt"),  # type: ignore[arg-type]
        features=kwargs.get("features", ()),  # type: ignore[arg-type]
        expectations=kwargs.get("expectations", ()),  # type: ignore[arg-type]
        source=f"tests/{case_id}.xml",
    )


def synthetic_plan(
    case: CorpusCase | None = None,
    *,
    expected_valid: bool | None = None,
    expectations: tuple[str, ...] | None = None,
    excluded_features: tuple[str, ...] = (),
    adjudications: tuple[str, ...] = (),
) -> CasePlan:
    selected = case or synthetic_case()
    return CasePlan(
        case=selected,
        expected_valid=selected.expect_valid if expected_valid is None else expected_valid,
        expectations=selected.expectations if expectations is None else expectations,
        excluded_features=excluded_features,
        adjudications=adjudications,
    )


def disposition_entry(
    entry_id: str,
    kind: str,
    *,
    cases: tuple[str, ...] = ("alpha",),
    feature: str = "svrl",
    reason: str = "a reason",
    **extra: object,
) -> Disposition:
    values: dict[str, object] = {
        "id": entry_id,
        "kind": kind,
        "feature": feature,
        "cases": cases,
        "reason": reason,
        "standards": extra.pop("standards", None),
        "expected_valid": extra.pop("expected_valid", None),
        "upstream_expectation": extra.pop("upstream_expectation", None),
        "replacement_expectation": extra.pop("replacement_expectation", None),
        "added_expectations": extra.pop("added_expectations", ()),
    }
    assert not extra
    return Disposition(**values)  # type: ignore[arg-type]


def toml_entry(line: str) -> str:
    return f"[[dispositions]]\n{line}\n"


def write_disposition_file(path: Path, *entries: str) -> Path:
    path.write_text("\n".join(entries), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Case model and outcomes
# ---------------------------------------------------------------------------


def test_outcome_vocabulary_is_the_explicit_taxonomy():
    assert {outcome.value for outcome in Outcome} == {
        "pass",
        "fail",
        "adapter-gap",
        "profile-excluded",
    }
    assert Outcome("adapter-gap") is Outcome.ADAPTER_GAP


def test_supported_features_and_query_bindings_are_closed():
    assert frozenset({"svrl"}) == SUPPORTED_FEATURES
    assert frozenset({"xslt", "xslt2", "xslt3"}) == SUPPORTED_QUERY_BINDINGS


def test_case_id_must_be_a_stable_ascii_component():
    assert validate_case_id("rule-context-element") == "rule-context-element"
    for bad in ("", " ", "has space", "naïve", "../escape", "a/b", ".hidden", "a:b"):
        with pytest.raises(ValueError, match="case id"):
            validate_case_id(bad)


def test_case_features_distinguish_supported_and_unsupported_requirements():
    supported = synthetic_case(features=("svrl",))
    assert supported.required_features == ("svrl",)
    assert supported.unsupported_features == ()

    unsupported = synthetic_case(features=("iso2016",))
    assert unsupported.required_features == ("iso2016",)
    assert unsupported.unsupported_features == ("iso2016",)

    binding = synthetic_case(query_binding="xpath2")
    assert binding.required_features == ("queryBinding:xpath2",)
    assert binding.unsupported_features == ("queryBinding:xpath2",)


def test_corpus_case_rejects_inconsistent_metadata():
    with pytest.raises(ValueError, match="case id"):
        synthetic_case("not valid")
    with pytest.raises(ValueError, match="documents"):
        CorpusCase(
            id="alpha",
            schema=Path("schema.sch"),
            document=Path("document.xml"),
            documents=(),
            phase=None,
            expect_valid=False,
            query_binding="xslt",
            features=(),
            expectations=(),
            source="tests/alpha.xml",
        )
    with pytest.raises(ValueError, match="documents"):
        CorpusCase(
            id="alpha",
            schema=Path("schema.sch"),
            document=Path("other.xml"),
            documents=(Path("document.xml"),),
            phase=None,
            expect_valid=False,
            query_binding="xslt",
            features=(),
            expectations=(),
            source="tests/alpha.xml",
        )
    with pytest.raises(ValueError, match="phase"):
        synthetic_case(phase="   ")
    with pytest.raises(ValueError, match="expect_valid"):
        synthetic_case(expect_valid=1)
    with pytest.raises(ValueError, match="query binding"):
        synthetic_case(query_binding="  ")
    with pytest.raises(ValueError, match="source"):
        CorpusCase(
            id="alpha",
            schema=Path("schema.sch"),
            document=Path("document.xml"),
            documents=(Path("document.xml"),),
            phase=None,
            expect_valid=False,
            query_binding="xslt",
            features=(),
            expectations=(),
            source=" ",
        )
    with pytest.raises(ValueError, match="features"):
        synthetic_case(features=("",))
    with pytest.raises(ValueError, match="expectation"):
        synthetic_case(expectations=("  ",))


def test_corpus_enabled_reads_only_the_explicit_switch():
    assert corpus_enabled({RUN_FULL_CORPUS_ENV: "1"})
    assert not corpus_enabled({RUN_FULL_CORPUS_ENV: "true"})
    assert not corpus_enabled({})


def test_case_plan_reports_exclusion():
    plan = synthetic_plan(excluded_features=("queryBinding:xpath2",))
    assert plan.excluded
    assert not synthetic_plan().excluded


def test_case_result_classifies_a_matching_verdict():
    case = synthetic_case()
    assert CaseResult(case=case, outcome=Outcome.PASS).satisfies_expectation
    assert not CaseResult(case=case, outcome=Outcome.FAIL).satisfies_expectation


# ---------------------------------------------------------------------------
# Path admission
# ---------------------------------------------------------------------------


def test_path_components_reject_traversal_absolute_and_non_ascii():
    assert validate_path_component("document.xml") == "document.xml"
    for bad in ("", ".", "..", "a/b", "a\\b", "naïve", "-leading"):
        with pytest.raises(CatalogError, match="path component"):
            validate_path_component(bad)


def test_relative_paths_must_be_canonical_and_stay_local():
    assert str(validate_relative_path("subdir/include.sch")) == "subdir/include.sch"
    for bad in ("", "/absolute", "../escape", "a/../b", "a//b", "a/./b", "naïve.xml", "a\\b"):
        with pytest.raises(CatalogError, match="path"):
            validate_relative_path(bad)


def test_require_beneath_rejects_the_directory_and_any_escape(tmp_path: Path):
    base = tmp_path / "Case"
    base.mkdir()
    inside = base / "document.xml"
    assert require_beneath(base, inside) == inside.resolve()
    with pytest.raises(CatalogError, match="escape"):
        require_beneath(base, base)
    with pytest.raises(CatalogError, match="escape"):
        require_beneath(base, base / ".." / "outside.xml")


# ---------------------------------------------------------------------------
# Catalog reading and materialization
# ---------------------------------------------------------------------------


def test_catalog_materializes_canonical_case_parts_only(tmp_path: Path):
    expectation = "count(//svrl:successful-report) = 1"
    cases = load_synthetic(
        tmp_path,
        {
            "tests/alpha.xml": case_manifest(
                "alpha",
                expect_valid="true",
                documents=(
                    '<document id="primary" filename="document.xml">'
                    '<root xmlns=""><item/></root></document>',
                    '<document filename="subdir/shared.xml"><shared xmlns=""/></document>',
                ),
                schemas=(schema_manifest(body="<sch:pattern/>"),),
                expectations=(expectation,),
                features="svrl",
                phase="phase",
            )
        },
    )

    assert len(cases) == 1
    case = cases[0]
    assert case.id == "alpha"
    assert case.source == "tests/alpha.xml"
    assert case.expect_valid
    assert case.query_binding == "xslt"
    assert case.phase == "phase"
    assert case.features == ("svrl",)
    assert case.expectations == (expectation,)
    assert case.document.name == "document.xml"
    assert {path.name for path in case.documents} == {"document.xml", "shared.xml"}
    assert case.schema.parent.name == "alpha"
    assert case.schema.parent.parent.name == CASE_DIRECTORY
    assert "<sch:schema" in case.schema.read_text(encoding="utf-8")
    assert (case.schema.parent / "subdir" / "shared.xml").is_file()
    assert not (tmp_path / "tests" / "document.xml").exists()

    # Loading again rewrites only when content differs and never mutates the
    # canonical case source.
    before = case.schema.read_bytes()
    again = load_cases(tmp_path)
    assert again[0].schema.read_bytes() == before


def test_catalog_rewrites_a_changed_derived_file(tmp_path: Path):
    cases = load_synthetic(
        tmp_path,
        {"tests/alpha.xml": case_manifest("alpha", expect_valid="true")},
    )
    document = cases[0].document
    document.write_text("<stale/>", encoding="utf-8")
    replayed = load_cases(tmp_path)
    assert replayed[0].document.read_text(encoding="utf-8") != "<stale/>"


def test_missing_corpus_is_distinct_from_a_malformed_one(tmp_path: Path):
    with pytest.raises(CorpusUnavailable, match="missing"):
        load_cases(tmp_path)
    (tmp_path / "testsuite.xml").write_text("<not-well-formed>", encoding="utf-8")
    with pytest.raises(CatalogError, match="cannot parse"):
        load_cases(tmp_path)
    (tmp_path / "testsuite.xml").unlink()
    (tmp_path / "tests").mkdir()
    with pytest.raises(CorpusUnavailable, match="missing"):
        load_cases(tmp_path)


def test_present_non_file_manifest_is_malformed(tmp_path: Path):
    (tmp_path / "testsuite.xml").mkdir()
    with pytest.raises(CatalogError, match="regular file"):
        load_cases(tmp_path)


def test_corpus_root_that_is_a_file_is_malformed(tmp_path: Path):
    root = tmp_path / "corpus"
    root.write_text("not a directory", encoding="utf-8")
    with pytest.raises(CatalogError, match="not a directory"):
        load_cases(root)


def test_manifest_inspection_failure_is_malformed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manifest = tmp_path / "testsuite.xml"
    real_lstat = Path.lstat

    def deny_manifest(self: Path) -> os.stat_result:
        if self == manifest:
            raise PermissionError("denied")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", deny_manifest)
    with pytest.raises(CatalogError, match="cannot inspect"):
        load_cases(tmp_path)


def test_unreadable_manifest_is_malformed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manifest = write_manifest(tmp_path, ("tests/a.xml",))
    real_read_bytes = Path.read_bytes

    def deny_manifest(self: Path) -> bytes:
        if self == manifest:
            raise PermissionError("denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", deny_manifest)
    with pytest.raises(CatalogError, match="cannot read"):
        load_cases(tmp_path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('<wrong xmlns="urn:x"/>', "testsuite"),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label></testsuite>',
            "testcase",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><testcase href="tests/a.xml"/></testsuite>',
            "label",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label><unknown/></testsuite>',
            "unknown",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label>'
            '<foreign xmlns="urn:foreign"/></testsuite>',
            "unknown",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label> </label>'
            '<testcase href="tests/a.xml"/></testsuite>',
            "label",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label>'
            '<testcase href="/absolute.xml"/></testsuite>',
            "path",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label>'
            '<testcase href="../escape.xml"/></testsuite>',
            "path",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label>'
            '<testcase href="tests/naïve.xml"/></testsuite>',
            "ASCII",
        ),
        (
            f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label>'
            '<testcase href="tests/a.xml" extra="1"/></testsuite>',
            "attribute",
        ),
    ],
)
def test_malformed_synthetic_manifests_always_fail(tmp_path: Path, text: str, message: str):
    (tmp_path / "testsuite.xml").write_text(text, encoding="utf-8")
    if (tmp_path / "tests").is_dir():
        (tmp_path / "tests" / "a.xml").write_text(case_manifest("alpha"), encoding="utf-8")
    with pytest.raises(CatalogError, match=message):
        load_cases(tmp_path)


def test_manifest_rejects_duplicate_case_hrefs(tmp_path: Path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "a.xml").write_text(case_manifest("alpha"), encoding="utf-8")
    (tmp_path / "testsuite.xml").write_text(
        f'<testsuite xmlns="{CASE_NAMESPACE}"><label>x</label>'
        '<testcase href="tests/a.xml"/><testcase href="tests/a.xml"/></testsuite>',
        encoding="utf-8",
    )
    with pytest.raises(CatalogError, match="duplicate"):
        load_cases(tmp_path)


def test_catalog_rejects_missing_and_oversized_files(tmp_path: Path):
    write_manifest(tmp_path, ("tests/a.xml",))
    with pytest.raises(CatalogError, match="cannot read"):
        load_cases(tmp_path)

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "a.xml").write_text(
        case_manifest("alpha") + (" " * (MAX_CATALOG_BYTES + 1)),
        encoding="utf-8",
    )
    with pytest.raises(CatalogError, match="too large"):
        load_cases(tmp_path)


def test_catalog_rejects_doctype_declarations(tmp_path: Path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "a.xml").write_text("<!DOCTYPE testcase><testcase/>", encoding="utf-8")
    write_manifest(tmp_path, ("tests/a.xml",))
    with pytest.raises(CatalogError, match="DOCTYPE"):
        load_cases(tmp_path)


@pytest.mark.parametrize(
    ("case_text", "message"),
    [
        (case_manifest("alpha").replace('expectValid="false"', ""), "expectValid"),
        (
            case_manifest("alpha").replace('expectValid="false"', 'expectValid="maybe"'),
            "expectValid",
        ),
        (case_manifest("alpha").replace('id="alpha"', ""), "id"),
        (case_manifest("alpha").replace('id="alpha"', 'id="naïve"'), "case id"),
        (case_manifest("alpha").replace("<label>", "<label></label><label>"), "label"),
        (case_manifest("alpha").replace("</testcase>", "<unknown/></testcase>"), "unknown"),
        (
            case_manifest("alpha")
            .replace(
                "<documents>",
                '<documents><document filename="document.xml"><element xmlns=""/></document>',
            )
            .replace("</documents>", "</documents>"),
            "duplicate",
        ),
        (
            case_manifest(
                "alpha",
                documents=('<document filename="document.xml"><element xmlns=""/></document>',),
            ),
            "@document",
        ),
        (
            case_manifest("alpha").replace(
                'document id="primary" filename="document.xml"',
                'document filename="/absolute.xml"',
            ),
            "path",
        ),
        (
            case_manifest("alpha").replace(
                'document id="primary" filename="document.xml"',
                'document id="primary" filename="naïve.xml"',
            ),
            "ASCII",
        ),
        (case_manifest("alpha", schemas=()), "schema"),
        (
            case_manifest(
                "alpha", schemas=(f'<other xmlns:sch="{SCHEMATRON_NS}"><sch:pattern/></other>',)
            ),
            "schema",
        ),
        (case_manifest("alpha", features="naïve"), "feature"),
        (case_manifest("alpha", expectations=("//svrl:missing[",)), "expectation"),
    ],
)
def test_malformed_synthetic_cases_are_rejected(tmp_path: Path, case_text: str, message: str):
    with pytest.raises(CatalogError, match=message):
        load_synthetic(tmp_path, {"tests/alpha.xml": case_text})


def without_tag(text: str, tag: str) -> str:
    import re

    return re.sub(rf"<{tag}[^>]*>.*?</{tag}>", "", text, flags=re.S)


@pytest.mark.parametrize(
    ("case_text", "message"),
    [
        (
            case_manifest("alpha").replace(
                "</testcase>", '<foreign xmlns="urn:foreign"/></testcase>'
            ),
            "unknown",
        ),
        (
            case_manifest("alpha").replace("<label>synthetic case</label>", "<label> </label>"),
            "label",
        ),
        (
            case_manifest("alpha").replace(
                "<label>synthetic case</label>",
                "<label>synthetic case</label><reference>a</reference><reference>b</reference>",
            ),
            "reference",
        ),
        (
            case_manifest("alpha").replace(
                "<label>synthetic case</label>",
                "<label>synthetic case</label><reference> </reference>",
            ),
            "reference",
        ),
        (without_tag(case_manifest("alpha"), "documents"), "documents"),
        (without_tag(case_manifest("alpha"), "schemas"), "schemas"),
        (
            case_manifest("alpha").replace("</testcase>", "<expectations/></testcase>"),
            "expectation",
        ),
        (
            case_manifest("alpha").replace(
                "</testcase>", "<expectations><other/></expectations></testcase>"
            ),
            "unknown",
        ),
        (
            case_manifest("alpha", expectations=("true()", "true()")),
            "duplicate expectation",
        ),
        (case_manifest("alpha", features="svrl svrl"), "duplicate feature"),
        (case_manifest("alpha", documents=()), "documents must not be empty"),
        (case_manifest("alpha", documents=("<other/>",)), "unknown element"),
        (
            case_manifest(
                "alpha",
                documents=(
                    '<document id="primary" filename="schema.sch"><a xmlns=""/></document>',
                ),
            ),
            "reserved",
        ),
        (
            case_manifest(
                "alpha",
                documents=('<document id="primary" filename="document.xml"></document>',),
            ),
            "payload",
        ),
        (
            case_manifest(
                "alpha",
                documents=(
                    '<document id="primary" filename="document.xml">'
                    '<a xmlns=""/><b xmlns=""/></document>',
                ),
            ),
            "payload",
        ),
        (case_manifest("alpha", phase="naïve"), "phase"),
        (
            case_manifest("alpha").replace("<documents>", '<documents xmlns="urn:foreign">'),
            "documents",
        ),
        (
            case_manifest("alpha").replace(
                '<schemas document="primary">',
                '<schemas xmlns="urn:foreign" document="primary">',
            ),
            "schemas",
        ),
        (
            case_manifest("alpha").replace(
                "<label>synthetic case</label>",
                '<label extra="1">synthetic case</label>',
            ),
            "attribute",
        ),
        (
            case_manifest("alpha").replace(' filename="document.xml"', ""),
            "filename",
        ),
    ],
)
def test_case_structure_rejections(tmp_path: Path, case_text: str, message: str):
    with pytest.raises(CatalogError, match=message):
        load_synthetic(tmp_path, {"tests/alpha.xml": case_text})


def test_materialization_reports_case_directory_failure(tmp_path: Path):
    install_cases(tmp_path, {"tests/alpha.xml": case_manifest("alpha")})
    (tmp_path / CASE_DIRECTORY / "alpha").parent.mkdir(parents=True)
    (tmp_path / CASE_DIRECTORY / "alpha").write_text("not a directory", encoding="utf-8")
    with pytest.raises(CatalogError, match="case directory"):
        load_cases(tmp_path)


def test_materialization_reports_write_failure(tmp_path: Path):
    install_cases(tmp_path, {"tests/alpha.xml": case_manifest("alpha")})
    (tmp_path / CASE_DIRECTORY / "alpha" / "document.xml").mkdir(parents=True)
    with pytest.raises(CatalogError, match="cannot write"):
        load_cases(tmp_path)


def test_materialization_reports_subdirectory_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install_cases(
        tmp_path,
        {
            "tests/alpha.xml": case_manifest(
                "alpha",
                documents=(
                    '<document id="primary" filename="sub/document.xml"><a xmlns=""/></document>',
                ),
            )
        },
    )
    real_mkdir = Path.mkdir

    def failing_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self.name == "sub":
            raise OSError("denied")
        real_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", failing_mkdir)
    with pytest.raises(CatalogError, match="cannot create directory"):
        load_cases(tmp_path)


def test_duplicate_case_ids_are_rejected(tmp_path: Path):
    with pytest.raises(CatalogError, match="duplicate case id"):
        load_synthetic(
            tmp_path,
            {
                "tests/alpha.xml": case_manifest("alpha"),
                "tests/copy.xml": case_manifest("alpha"),
            },
        )


def test_document_ids_must_be_unique_and_referenced(tmp_path: Path):
    duplicate = case_manifest(
        "alpha",
        documents=(
            '<document id="primary" filename="one.xml"><a xmlns=""/></document>',
            '<document id="primary" filename="two.xml"><b xmlns=""/></document>',
        ),
    )
    with pytest.raises(CatalogError, match="duplicate document id"):
        load_synthetic(tmp_path, {"tests/alpha.xml": duplicate})

    with pytest.raises(CatalogError, match="@document"):
        load_synthetic(
            tmp_path,
            {"tests/alpha.xml": case_manifest("alpha", document_ref="missing")},
        )


# ---------------------------------------------------------------------------
# Schema selection
# ---------------------------------------------------------------------------


def test_schema_selection_prefers_the_harness_binding(tmp_path: Path):
    cases = load_synthetic(
        tmp_path,
        {
            "tests/alpha.xml": case_manifest(
                "alpha",
                schemas=(
                    schema_manifest("xslt2"),
                    schema_manifest("xslt"),
                    schema_manifest(),
                ),
            )
        },
    )
    assert cases[0].query_binding == "xslt"
    assert 'queryBinding="xslt"' in cases[0].schema.read_text(encoding="utf-8")


def test_schema_selection_uses_an_unspecific_schema_for_the_harness_binding(
    tmp_path: Path,
):
    cases = load_synthetic(
        tmp_path,
        {"tests/alpha.xml": case_manifest("alpha", schemas=(schema_manifest(),))},
    )
    assert cases[0].query_binding == "xslt"
    assert "queryBinding" not in cases[0].schema.read_text(encoding="utf-8")


def test_schema_selection_adopts_a_single_supported_explicit_binding(tmp_path: Path):
    cases = load_synthetic(
        tmp_path,
        {"tests/alpha.xml": case_manifest("alpha", schemas=(schema_manifest("xslt2"),))},
    )
    assert cases[0].query_binding == "xslt2"


def test_schema_selection_marks_an_unsupported_binding(tmp_path: Path):
    cases = load_synthetic(
        tmp_path,
        {"tests/alpha.xml": case_manifest("alpha", schemas=(schema_manifest("xpath2"),))},
    )
    assert cases[0].query_binding == "xpath2"
    assert cases[0].unsupported_features == ("queryBinding:xpath2",)


def test_schema_selection_rejects_ambiguity_and_blank_bindings(tmp_path: Path):
    with pytest.raises(CatalogError, match="ambiguous"):
        load_synthetic(
            tmp_path,
            {
                "tests/alpha.xml": case_manifest(
                    "alpha", schemas=(schema_manifest("xslt2"), schema_manifest("xslt3"))
                )
            },
        )
    blank = load_synthetic(
        tmp_path,
        {"tests/alpha.xml": case_manifest("alpha", schemas=(schema_manifest("   "),))},
    )
    assert blank[0].query_binding == "xslt"


def test_schema_selection_rejects_unknown_binding_tokens(tmp_path: Path):
    with pytest.raises(CatalogError, match="feature"):
        load_synthetic(
            tmp_path,
            {"tests/alpha.xml": case_manifest("alpha", schemas=(schema_manifest("xpath 2"),))},
        )


# ---------------------------------------------------------------------------
# Schema closure inspection
# ---------------------------------------------------------------------------


def test_schema_check_kinds_follows_local_include_and_extends_closures(
    tmp_path: Path,
):
    root = tmp_path / "case"
    root.mkdir()
    schema = root / "schema.sch"
    schema.write_text(
        f'<sch:schema xmlns:sch="{SCHEMATRON_NS}">'
        '<sch:include href="pattern.sch"/>'
        '<sch:pattern><sch:rule context="/"><sch:extends href="rule.sch#part"/></sch:rule></sch:pattern>'
        "</sch:schema>",
        encoding="utf-8",
    )
    (root / "pattern.sch").write_text(
        f'<sch:pattern xmlns:sch="{SCHEMATRON_NS}"><sch:rule context="/">'
        '<sch:report test="true()"/></sch:rule></sch:pattern>',
        encoding="utf-8",
    )
    (root / "rule.sch").write_text(
        f'<sch:rule xmlns:sch="{SCHEMATRON_NS}" context="/"><sch:assert test="true()"/></sch:rule>',
        encoding="utf-8",
    )
    kinds = schema_check_kinds(schema, root=root)
    assert kinds == {"assert", "report"}


def test_schema_check_kinds_handles_cycles_and_fragment_only_references(
    tmp_path: Path,
):
    root = tmp_path / "case"
    root.mkdir()
    schema = root / "schema.sch"
    schema.write_text(
        f'<sch:schema xmlns:sch="{SCHEMATRON_NS}">'
        '<sch:extends rule="local" href="#fragment"/>'
        '<foreign xmlns="urn:foreign"/>'
        '<sch:include href="self.sch"/>'
        '<sch:pattern><sch:rule context="/"><sch:report test="true()"/></sch:rule></sch:pattern>'
        "</sch:schema>",
        encoding="utf-8",
    )
    (root / "self.sch").write_text(
        f'<sch:schema xmlns:sch="{SCHEMATRON_NS}"><sch:include href="self.sch"/></sch:schema>',
        encoding="utf-8",
    )
    assert schema_check_kinds(schema, root=root) == {"report"}


def test_schema_check_kinds_rejects_escaping_and_missing_resources(tmp_path: Path):
    root = tmp_path / "case"
    root.mkdir()
    schema = root / "schema.sch"
    schema.write_text(
        f'<sch:schema xmlns:sch="{SCHEMATRON_NS}"><sch:include href="../escape.sch"/></sch:schema>',
        encoding="utf-8",
    )
    with pytest.raises(CatalogError, match="path"):
        schema_check_kinds(schema, root=root)

    schema.write_text(
        f'<sch:schema xmlns:sch="{SCHEMATRON_NS}"><sch:include href="missing.sch"/></sch:schema>',
        encoding="utf-8",
    )
    with pytest.raises(CatalogError, match="cannot read"):
        schema_check_kinds(schema, root=root)


def test_expectation_validation_uses_the_standard_svrl_binding():
    validate_expectation("count(//svrl:successful-report) = 1")
    with pytest.raises(CatalogError, match="expectation"):
        validate_expectation("//svrl:successful-report[")


# ---------------------------------------------------------------------------
# Dispositions
# ---------------------------------------------------------------------------


def test_load_dispositions_reads_all_three_kinds(tmp_path: Path):
    path = write_disposition_file(
        tmp_path / "dispositions.toml",
        toml_entry(
            'id = "legacy"\nkind = "feature"\nfeature = "iso2016"\n'
            'cases = ["alpha"]\nreason = "not implemented"'
        ),
        toml_entry(
            'id = "validity"\nkind = "validity"\nfeature = "successful-report-validity"\n'
            'expected_valid = true\ncases = ["alpha"]\n'
            'standards = "ISO clause"\nreason = "reports do not invalidate"'
        ),
        toml_entry(
            'id = "expectation"\nkind = "expectation"\nfeature = "message-focus"\n'
            'cases = ["alpha"]\nupstream_expectation = "true()"\n'
            'replacement_expectation = "false()"\n'
            'standards = "ISO clause"\nreason = "upstream focus is wrong"'
        ),
    )
    entries = load_dispositions(path)
    assert [entry.kind for entry in entries] == ["feature", "validity", "expectation"]
    assert entries[1].expected_valid is True
    assert entries[2].replacement_expectation == "false()"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[[unknown]]\nid = 1", "unknown"),
        ('dispositions = "not a list"', "array of tables"),
        ("[[dispositions]]\nid = 1", "id must be a string"),
        (
            toml_entry(
                'id = "x"\nkind = "feature"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nunknown = 1'
            ),
            "unknown field",
        ),
        (
            toml_entry('id = "x"\nkind = "feature"\nfeature = "x"\ncases = []\nreason = "r"'),
            "no cases",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "feature"\nfeature = "x"\ncases = ["a", "a"]\nreason = "r"'
            ),
            "duplicate case",
        ),
        (
            toml_entry('id = "x"\nkind = "invented"\nfeature = "x"\ncases = ["a"]\nreason = "r"'),
            "unknown kind",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "feature"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nexpected_valid = true'
            ),
            "feature",
        ),
        (
            toml_entry('id = "x"\nkind = "validity"\nfeature = "x"\ncases = ["a"]\nreason = "r"'),
            "expected_valid",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "expectation"\nfeature = "x"\ncases = ["a"]\nreason = "r"'
            ),
            "upstream_expectation",
        ),
        (
            toml_entry('id = "x"\nkind = "feature"\nfeature = "x"\ncases = "a"\nreason = "r"'),
            "array of strings",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "feature"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nstandards = 1'
            ),
            "standards must be a string",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "validity"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nexpected_valid = "true"\nstandards = "s"'
            ),
            "expected_valid must be a boolean",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "expectation"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nupstream_expectation = 1'
            ),
            "upstream_expectation must be a string",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "expectation"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nreplacement_expectation = 1'
            ),
            "replacement_expectation must be a string",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "feature"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nstandards = "s"'
            ),
            "must not carry standards",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "validity"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nexpected_valid = true\nstandards = " "'
            ),
            "validity requires standards",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "validity"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nexpected_valid = true\nstandards = "s"\n'
                'upstream_expectation = "x"'
            ),
            "must not carry expectation fields",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "expectation"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nupstream_expectation = "x"\nstandards = "s"'
            ),
            "requires replacement_expectation",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "expectation"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nupstream_expectation = "x"\n'
                'replacement_expectation = "y"'
            ),
            "requires standards",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "expectation"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nupstream_expectation = "x"\n'
                'replacement_expectation = "y"\nstandards = "s"\n'
                "expected_valid = true"
            ),
            "must not carry expected_valid",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "oracle"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nstandards = "s"'
            ),
            "oracle requires added_expectations",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "oracle"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nstandards = "s"\n'
                'added_expectations = ["true()", "true()"]'
            ),
            "duplicate added expectation",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "oracle"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nstandards = "s"\n'
                'added_expectations = "true()"'
            ),
            "array of strings",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "oracle"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nstandards = "s"\nexpected_valid = true\n'
                'added_expectations = ["true()"]'
            ),
            "must not carry validity or replacement fields",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "oracle"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nadded_expectations = ["true()"]'
            ),
            "oracle requires standards",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "feature"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nadded_expectations = ["true()"]'
            ),
            "must not carry added expectations",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "validity"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nexpected_valid = true\nstandards = "s"\n'
                'added_expectations = ["true()"]'
            ),
            "must not carry expectation fields",
        ),
        (
            toml_entry(
                'id = "x"\nkind = "expectation"\nfeature = "x"\ncases = ["a"]\n'
                'reason = "r"\nupstream_expectation = "x"\n'
                'replacement_expectation = "y"\nstandards = "s"\n'
                'added_expectations = ["true()"]'
            ),
            "must not carry expected_valid or added_expectations",
        ),
    ],
)
def test_malformed_disposition_files_are_rejected(tmp_path: Path, text: str, message: str):
    path = write_disposition_file(tmp_path / "dispositions.toml", text)
    with pytest.raises(DispositionError, match=message):
        load_dispositions(path)


def test_disposition_loading_rejects_bad_toml_duplicates_and_blank_fields(
    tmp_path: Path,
):
    with pytest.raises(DispositionError, match="cannot read"):
        load_dispositions(tmp_path / "missing.toml")

    path = write_disposition_file(tmp_path / "bad.toml", "[[dispositions]")
    with pytest.raises(DispositionError, match="malformed TOML"):
        load_dispositions(path)

    not_a_table = write_disposition_file(tmp_path / "not-a-table.toml", "dispositions = [1]")
    with pytest.raises(DispositionError, match="not a table"):
        load_dispositions(not_a_table)

    duplicate = write_disposition_file(
        tmp_path / "duplicate.toml",
        toml_entry('id = "x"\nkind = "feature"\nfeature = "a"\ncases = ["alpha"]\nreason = "r"'),
        toml_entry('id = "x"\nkind = "feature"\nfeature = "b"\ncases = ["alpha"]\nreason = "r"'),
    )
    with pytest.raises(DispositionError, match="duplicate"):
        load_dispositions(duplicate)

    blank = write_disposition_file(
        tmp_path / "blank.toml",
        toml_entry('id = " "\nkind = "feature"\nfeature = "a"\ncases = ["alpha"]\nreason = "r"'),
    )
    with pytest.raises(DispositionError, match="id"):
        load_dispositions(blank)


def test_unsupported_features_require_an_explicit_disposition():
    case = synthetic_case(features=("iso2016",))
    with pytest.raises(DispositionError, match="no feature disposition"):
        validate_dispositions((), {"alpha": case})

    entry = disposition_entry("legacy", "feature", feature="iso2016")
    validate_dispositions((entry,), {"alpha": case})
    plan = plan_cases((entry,), {"alpha": case})[0]
    assert plan.excluded
    assert plan.excluded_features == ("iso2016",)


def test_feature_dispositions_cannot_exclude_supported_or_absent_features():
    case = synthetic_case(features=("svrl",))
    with pytest.raises(DispositionError, match="does not require feature"):
        validate_dispositions(
            (disposition_entry("svrl", "feature", feature="svrl"),),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="does not require feature"):
        validate_dispositions(
            (disposition_entry("other", "feature", feature="other"),),
            {"alpha": case},
        )


def test_dispositions_reject_unknown_cases_and_duplicate_claims():
    case = synthetic_case(features=("iso2016",))
    with pytest.raises(DispositionError, match="unknown case"):
        validate_dispositions(
            (disposition_entry("legacy", "feature", cases=("missing",), feature="iso2016"),),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="duplicate claim"):
        validate_dispositions(
            (
                disposition_entry("one", "feature", feature="iso2016"),
                disposition_entry("two", "feature", feature="iso2016"),
            ),
            {"alpha": case},
        )


def test_feature_dispositions_cannot_mix_with_validity_or_expectation():
    case = synthetic_case(features=("iso2016",))
    with pytest.raises(DispositionError, match="mix"):
        validate_dispositions(
            (
                disposition_entry("legacy", "feature", feature="iso2016"),
                disposition_entry(
                    "validity",
                    "validity",
                    feature="successful-report-validity",
                    expected_valid=True,
                    standards="ISO",
                ),
            ),
            {"alpha": case},
        )


def test_validity_disposition_requires_a_report_only_closure(tmp_path: Path):
    cases = load_synthetic(
        tmp_path,
        {
            "tests/alpha.xml": case_manifest(
                "alpha",
                schemas=(
                    schema_manifest(
                        body='<sch:pattern><sch:rule context="/">'
                        '<sch:report test="true()"/></sch:rule></sch:pattern>'
                    ),
                ),
            )
        },
    )
    case = cases[0]
    entry = disposition_entry(
        "reports",
        "validity",
        feature="successful-report-validity",
        expected_valid=True,
        standards="ISO 3.25",
    )
    validate_dispositions((entry,), {"alpha": case})
    plan = plan_cases((entry,), {"alpha": case})[0]
    assert plan.expected_valid is True
    assert plan.adjudications == ("reports: ISO 3.25",)


def test_validity_disposition_rejects_assertions_and_missing_reports(tmp_path: Path):
    assertion = load_synthetic(
        tmp_path,
        {"tests/alpha.xml": case_manifest("alpha", schemas=(schema_manifest(),))},
    )[0]
    with pytest.raises(DispositionError, match="sch:assert"):
        validate_dispositions(
            (
                disposition_entry(
                    "wrong",
                    "validity",
                    feature="successful-report-validity",
                    expected_valid=True,
                    standards="ISO",
                ),
            ),
            {"alpha": assertion},
        )

    empty = load_synthetic(
        tmp_path / "second",
        {
            "tests/alpha.xml": case_manifest(
                "alpha", schemas=(schema_manifest(body="<sch:pattern/>"),)
            )
        },
    )[0]
    with pytest.raises(DispositionError, match="sch:report"):
        validate_dispositions(
            (
                disposition_entry(
                    "wrong",
                    "validity",
                    feature="successful-report-validity",
                    expected_valid=True,
                    standards="ISO",
                ),
            ),
            {"alpha": empty},
        )


def test_validity_disposition_requires_a_false_upstream_verdict():
    case = synthetic_case(expect_valid=True)
    with pytest.raises(DispositionError, match="expectValid"):
        validate_dispositions(
            (
                disposition_entry(
                    "wrong",
                    "validity",
                    feature="successful-report-validity",
                    expected_valid=True,
                    standards="ISO",
                ),
            ),
            {"alpha": case},
        )


def test_expectation_disposition_replaces_exactly_the_declared_expression(
    tmp_path: Path,
):
    case = load_synthetic(
        tmp_path,
        {
            "tests/alpha.xml": case_manifest(
                "alpha", expectations=("normalize-space(//svrl:text) = 'x'",)
            )
        },
    )[0]
    entry = disposition_entry(
        "focus",
        "expectation",
        feature="message-focus",
        upstream_expectation="normalize-space(//svrl:text) = 'x'",
        replacement_expectation="normalize-space(//svrl:text) = ''",
        standards="ISO 5.4.14",
    )
    validate_dispositions((entry,), {"alpha": case})
    plan = plan_cases((entry,), {"alpha": case})[0]
    assert plan.expectations == ("normalize-space(//svrl:text) = ''",)
    assert plan.adjudications == ("focus: ISO 5.4.14",)


def test_expectation_disposition_rejects_unknown_equal_and_malformed_replacements(
    tmp_path: Path,
):
    case = load_synthetic(
        tmp_path,
        {"tests/alpha.xml": case_manifest("alpha", expectations=("true()",))},
    )[0]
    with pytest.raises(DispositionError, match="does not declare"):
        validate_dispositions(
            (
                disposition_entry(
                    "unknown",
                    "expectation",
                    feature="message-focus",
                    upstream_expectation="false()",
                    replacement_expectation="true()",
                    standards="ISO",
                ),
            ),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="must differ"):
        validate_dispositions(
            (
                disposition_entry(
                    "same",
                    "expectation",
                    feature="message-focus",
                    upstream_expectation="true()",
                    replacement_expectation="true()",
                    standards="ISO",
                ),
            ),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="expectation"):
        validate_dispositions(
            (
                disposition_entry(
                    "malformed",
                    "expectation",
                    feature="message-focus",
                    upstream_expectation="true()",
                    replacement_expectation="//svrl:broken[",
                    standards="ISO",
                ),
            ),
            {"alpha": case},
        )


def report_only_case(
    tmp_path: Path,
    *,
    features: str | None = None,
    report_test: str = "true()",
) -> CorpusCase:
    return load_synthetic(
        tmp_path,
        {
            "tests/alpha.xml": case_manifest(
                "alpha",
                features=features,
                schemas=(
                    schema_manifest(
                        body='<sch:pattern><sch:rule context="/">'
                        f'<sch:report test="{report_test}"/></sch:rule></sch:pattern>'
                    ),
                ),
            )
        },
    )[0]


def test_validation_rejects_blank_direct_entries():
    case = synthetic_case()
    with pytest.raises(DispositionError, match="tracking id is blank"):
        validate_dispositions((disposition_entry(" ", "feature", feature="x"),), {"alpha": case})
    with pytest.raises(DispositionError, match="unknown kind"):
        validate_dispositions(
            (
                Disposition(
                    id="unknown",
                    kind="invented",
                    feature="x",
                    cases=("alpha",),
                    reason="r",
                ),
            ),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="feature is blank"):
        validate_dispositions(
            (disposition_entry("blank-feature", "feature", feature=" "),),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="reason is blank"):
        validate_dispositions(
            (disposition_entry("blank-reason", "feature", feature="x", reason=" "),),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="no cases listed"):
        validate_dispositions(
            (disposition_entry("empty", "feature", feature="x", cases=()),),
            {"alpha": case},
        )
    with pytest.raises(DispositionError, match="standards is blank"):
        validate_dispositions(
            (
                Disposition(
                    id="blank-standards",
                    kind="validity",
                    feature="successful-report-validity",
                    cases=("alpha",),
                    reason="r",
                    standards=" ",
                    expected_valid=True,
                ),
            ),
            {"alpha": case},
        )


def test_validation_rejects_duplicate_tracking_ids():
    case = synthetic_case()
    with pytest.raises(DispositionError, match="duplicate tracking id"):
        validate_dispositions(
            (
                disposition_entry("same", "invented", feature="x"),
                disposition_entry("same", "invented", feature="x"),
            ),
            {"alpha": case},
        )


def test_validation_rejects_duplicate_validity_and_expectation_claims(tmp_path: Path):
    case = report_only_case(tmp_path)
    validity = disposition_entry(
        "one",
        "validity",
        feature="successful-report-validity",
        expected_valid=True,
        standards="ISO",
    )
    with pytest.raises(DispositionError, match="duplicate validity claim"):
        validate_dispositions(
            (
                validity,
                disposition_entry(
                    "two",
                    "validity",
                    feature="successful-report-validity",
                    expected_valid=True,
                    standards="ISO",
                ),
            ),
            {"alpha": case},
        )
    false_adjudication = disposition_entry(
        "false",
        "validity",
        feature="successful-report-validity",
        expected_valid=False,
        standards="ISO",
    )
    with pytest.raises(DispositionError, match="must adjudicate expected_valid=true"):
        validate_dispositions((false_adjudication,), {"alpha": case})

    expectation_case = load_synthetic(
        tmp_path / "expectation",
        {"tests/alpha.xml": case_manifest("alpha", expectations=("true()",))},
    )[0]
    entry = disposition_entry(
        "one",
        "expectation",
        feature="message-focus",
        upstream_expectation="true()",
        replacement_expectation="false()",
        standards="ISO",
    )
    with pytest.raises(DispositionError, match="duplicate expectation claim"):
        validate_dispositions(
            (
                entry,
                disposition_entry(
                    "two",
                    "expectation",
                    feature="message-focus",
                    upstream_expectation="true()",
                    replacement_expectation="false()",
                    standards="ISO",
                ),
            ),
            {"alpha": expectation_case},
        )


def test_feature_and_adjudication_mixing_is_rejected_in_both_orders(tmp_path: Path):
    case = report_only_case(tmp_path, features="iso2016")
    feature = disposition_entry("feature", "feature", feature="iso2016")
    validity = disposition_entry(
        "validity",
        "validity",
        feature="successful-report-validity",
        expected_valid=True,
        standards="ISO",
    )
    with pytest.raises(DispositionError, match="mix"):
        validate_dispositions((validity, feature), {"alpha": case})

    expectation = disposition_entry(
        "expectation",
        "expectation",
        feature="message-focus",
        upstream_expectation="true()",
        replacement_expectation="false()",
        standards="ISO",
    )
    expectation_case = load_synthetic(
        tmp_path / "mixing",
        {"tests/alpha.xml": case_manifest("alpha", features="iso2016", expectations=("true()",))},
    )[0]
    with pytest.raises(DispositionError, match="mix"):
        validate_dispositions(
            (disposition_entry("feature", "feature", feature="iso2016"), expectation),
            {"alpha": expectation_case},
        )


def test_runtime_oracle_requires_a_validity_adjudication(tmp_path: Path):
    case = report_only_case(tmp_path)
    oracle = disposition_entry(
        "oracle",
        "oracle",
        feature="successful-report-count",
        added_expectations=("count(//svrl:successful-report) = 1",),
        standards="ISO",
    )
    with pytest.raises(DispositionError, match="without a validity adjudication"):
        validate_dispositions((oracle,), {"alpha": case})


def test_runtime_oracle_rejects_duplicates_and_bad_expressions(tmp_path: Path):
    case = report_only_case(tmp_path)
    validity = disposition_entry(
        "validity",
        "validity",
        feature="successful-report-validity",
        expected_valid=True,
        standards="ISO",
    )
    oracle = disposition_entry(
        "oracle",
        "oracle",
        feature="successful-report-count",
        added_expectations=("count(//svrl:successful-report) = 1",),
        standards="ISO",
    )
    with pytest.raises(DispositionError, match="duplicate runtime oracle"):
        validate_dispositions((validity, oracle, oracle), {"alpha": case})

    duplicate_expression = disposition_entry(
        "duplicate-expression",
        "oracle",
        feature="successful-report-count",
        added_expectations=("true()",),
        standards="ISO",
    )
    expectation_case = load_synthetic(
        tmp_path / "authored",
        {"tests/alpha.xml": case_manifest("alpha", expectations=("true()",))},
    )[0]
    with pytest.raises(DispositionError, match="already declares expectation"):
        validate_dispositions(
            (
                disposition_entry(
                    "validity",
                    "validity",
                    feature="successful-report-validity",
                    expected_valid=True,
                    standards="ISO",
                ),
                duplicate_expression,
            ),
            {"alpha": expectation_case},
        )

    malformed = disposition_entry(
        "malformed",
        "oracle",
        feature="successful-report-count",
        added_expectations=("//svrl:broken[",),
        standards="ISO",
    )
    with pytest.raises(DispositionError, match="added expectation"):
        validate_dispositions(
            (
                disposition_entry(
                    "validity",
                    "validity",
                    feature="successful-report-validity",
                    expected_valid=True,
                    standards="ISO",
                ),
                malformed,
            ),
            {"alpha": case},
        )


def test_runtime_oracle_feature_mixing_is_rejected(tmp_path: Path):
    case = report_only_case(tmp_path, features="iso2016")
    with pytest.raises(DispositionError, match="runtime oracle"):
        validate_dispositions(
            (
                disposition_entry("feature", "feature", feature="iso2016"),
                disposition_entry(
                    "oracle",
                    "oracle",
                    feature="successful-report-count",
                    added_expectations=("true()",),
                    standards="ISO",
                ),
            ),
            {"alpha": case},
        )


def test_report_only_case_needs_an_emitted_report_to_pass(tmp_path: Path):
    firing = report_only_case(tmp_path / "firing")
    silent = report_only_case(tmp_path / "silent", report_test="false()")
    validity = disposition_entry(
        "validity",
        "validity",
        feature="successful-report-validity",
        expected_valid=True,
        standards="ISO",
    )
    oracle = disposition_entry(
        "oracle",
        "oracle",
        feature="successful-report-count",
        added_expectations=("count(//svrl:successful-report) = 1",),
        standards="ISO",
    )
    dispositions = (validity, oracle)
    firing_plan = plan_cases(dispositions, {"alpha": firing})[0]
    assert firing_plan.expectations == ("count(//svrl:successful-report) = 1",)
    assert firing_plan.adjudications == ("validity: ISO", "oracle: ISO")
    firing_result = SchematronDriver().run(firing_plan)
    assert firing_result.outcome is Outcome.PASS

    silent_result = SchematronDriver().run(plan_cases(dispositions, {"alpha": silent})[0])
    assert silent_result.outcome is Outcome.FAIL
    assert silent_result.failure is CaseFailure.WRONG_SVRL
    assert "count(//svrl:successful-report) = 1" in (silent_result.detail or "")


def test_replacement_expectations_require_the_expected_report_count():
    dispositions = load_dispositions(DISPOSITIONS)
    replacements = {
        entry.id: entry.replacement_expectation
        for entry in dispositions
        if entry.kind == "expectation"
    }
    assert replacements == {
        "svrl-value-of-context-focus": (
            "count(//svrl:successful-report) = 1 and normalize-space(//svrl:successful-report) = ''"
        ),
        "svrl-name-path-context-focus": (
            "count(//svrl:successful-report) = 1 and "
            "normalize-space(//svrl:successful-report) eq ''"
        ),
    }
    absent = f'<schematron-output xmlns="{SVRL_NS}"/>'
    one_empty = (
        f'<schematron-output xmlns="{SVRL_NS}">'
        "<successful-report><text> </text></successful-report>"
        "</schematron-output>"
    )
    two_empty = (
        f'<schematron-output xmlns="{SVRL_NS}">'
        "<successful-report><text> </text></successful-report>"
        "<successful-report><text> </text></successful-report>"
        "</schematron-output>"
    )
    for expression in replacements.values():
        assert not evaluate_expectation(absent, expression)
        assert evaluate_expectation(one_empty, expression)
        assert not evaluate_expectation(two_empty, expression)


def test_disposition_validation_aggregates_every_problem():
    with pytest.raises(DispositionError) as caught:
        validate_dispositions(
            (disposition_entry("bad", "feature", cases=("missing",), feature="x"),),
            {},
        )
    assert "unknown case" in str(caught.value)


# ---------------------------------------------------------------------------
# Driver classification
# ---------------------------------------------------------------------------


class FakeReport:
    def __init__(
        self,
        valid: bool,
        *,
        svrl: str = f'<schematron-output xmlns="{SVRL_NS}"/>',
        svrl_error: Exception | None = None,
    ) -> None:
        self.is_valid = valid
        self._svrl = svrl
        self._svrl_error = svrl_error

    def to_svrl(self) -> str:
        if self._svrl_error is not None:
            raise self._svrl_error
        return self._svrl


def driver_with(
    *,
    compiler_error: Exception | None = None,
    validator_error: Exception | None = None,
    report: FakeReport | None = None,
    evaluator=None,
) -> SchematronDriver:
    def compiler(path: Path, binding: str) -> object:
        del path, binding
        if compiler_error is not None:
            raise compiler_error
        return object()

    def validator(schema: object, case: CorpusCase) -> FakeReport:
        del schema, case
        if validator_error is not None:
            raise validator_error
        return report or FakeReport(True)

    return SchematronDriver(
        compiler=compiler,  # type: ignore[arg-type]
        validator=validator,  # type: ignore[arg-type]
        evaluator=evaluator,
    )


def test_excluded_case_is_not_executed():
    driver = driver_with(compiler_error=AssertionError("must not compile"))
    result = driver.run(synthetic_plan(excluded_features=("iso2016",)))
    assert result.outcome is Outcome.PROFILE_EXCLUDED
    assert result.failure is CaseFailure.NONE
    assert "iso2016" in (result.detail or "")


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (SchematronLimitError("compile", "max_expressions", 1, 2), CaseFailure.LIMIT),
        (SchematronCompileError("bad schema"), CaseFailure.COMPILE_ERROR),
        (PyXSDError("cannot read"), CaseFailure.COMPILE_ERROR),
        (RuntimeError("crash"), CaseFailure.CRASH),
    ],
)
def test_compile_failures_are_adapter_gaps(error: Exception, failure: CaseFailure):
    result = driver_with(compiler_error=error).run(synthetic_plan())
    assert result.outcome is Outcome.ADAPTER_GAP
    assert result.failure is failure
    assert result.actual_valid is None


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (SchematronLimitError("validate", "max_outcomes", 1, 2), CaseFailure.LIMIT),
        (SchematronEvaluationError("dynamic error"), CaseFailure.EVALUATION_ERROR),
        (PyXSDError("cannot read instance"), CaseFailure.EVALUATION_ERROR),
        (RuntimeError("crash"), CaseFailure.CRASH),
    ],
)
def test_validation_failures_are_adapter_gaps(error: Exception, failure: CaseFailure):
    result = driver_with(validator_error=error).run(synthetic_plan())
    assert result.outcome is Outcome.ADAPTER_GAP
    assert result.failure is failure
    assert result.actual_valid is None


def test_native_verdict_mismatch_is_a_fail():
    result = driver_with(report=FakeReport(False)).run(synthetic_plan())
    assert result.outcome is Outcome.FAIL
    assert result.failure is CaseFailure.WRONG_VERDICT
    assert result.expected_valid is True
    assert result.actual_valid is False
    assert "native validity mismatch" in (result.detail or "")


def test_svrl_serialization_crashes_are_adapter_gaps():
    for error in (
        SchematronSerializationError("cannot serialize"),
        ValueError("unexpected"),
        RuntimeError("serializer crash"),
    ):
        result = driver_with(report=FakeReport(True, svrl_error=error)).run(
            synthetic_plan(expectations=("true()",))
        )
        assert result.outcome is Outcome.ADAPTER_GAP
        assert result.failure is CaseFailure.SERIALIZATION_ERROR
        assert result.expected_valid is True
        assert result.actual_valid is True
        assert "SVRL serialization failed" in (result.detail or "")


def test_svrl_parse_failure_is_a_fail():
    result = driver_with(report=FakeReport(True, svrl="<broken>")).run(
        synthetic_plan(expectations=("true()",))
    )
    assert result.outcome is Outcome.FAIL
    assert result.failure is CaseFailure.SVRL_ERROR


def test_expectation_evaluation_failures_are_adapter_gaps():
    def broken(svrl: str, expression: str) -> bool:
        del svrl, expression
        raise ExpectationError("unsupported")

    result = driver_with(evaluator=broken).run(synthetic_plan(expectations=("true()",)))
    assert result.outcome is Outcome.ADAPTER_GAP
    assert result.failure is CaseFailure.EXPECTATION_ERROR

    def crashed(svrl: str, expression: str) -> bool:
        del svrl, expression
        raise RuntimeError("crash")

    result = driver_with(evaluator=crashed).run(synthetic_plan(expectations=("true()",)))
    assert result.outcome is Outcome.ADAPTER_GAP
    assert result.failure is CaseFailure.EXPECTATION_ERROR


def test_false_expectation_is_a_structural_fail():
    calls: list[str] = []

    def evaluate(svrl: str, expression: str) -> bool:
        del svrl
        calls.append(expression)
        return expression != "false()"

    result = driver_with(evaluator=evaluate).run(
        synthetic_plan(expectations=("true()", "false()", "true()"))
    )
    assert result.outcome is Outcome.FAIL
    assert result.failure is CaseFailure.WRONG_SVRL
    assert calls == ["true()", "false()"]
    assert [item.expression for item in result.expectations] == ["true()", "false()"]
    assert "false()" in (result.detail or "")


def test_passing_case_records_expectations_and_adjudications():
    case = synthetic_case(expectations=("true()",))
    result = driver_with(evaluator=lambda svrl, expression: True).run(
        synthetic_plan(
            case=case,
            expectations=("true()",),
            adjudications=("standards: reason",),
        )
    )
    assert result.outcome is Outcome.PASS
    assert result.failure is CaseFailure.NONE
    assert result.expected_valid is True
    assert result.actual_valid is True
    assert result.expectations == (ExpectationResult("true()", True),)
    assert result.adjudications == ("standards: reason",)


def test_expectation_result_marks_a_disposition_replacement():
    case = synthetic_case(expectations=("false()",))
    result = driver_with(evaluator=lambda svrl, expression: True).run(
        synthetic_plan(case=case, expectations=("true()",))
    )
    assert result.expectations[0].replacement is True


def test_summary_and_diagnostics_are_deterministic():
    pass_result = driver_with().run(synthetic_plan())
    fail_result = driver_with(report=FakeReport(False)).run(synthetic_plan())
    counts = summarize((pass_result, fail_result))
    assert counts[Outcome.PASS] == 1
    assert counts[Outcome.FAIL] == 1
    assert counts[Outcome.ADAPTER_GAP] == 0
    assert counts[Outcome.PROFILE_EXCLUDED] == 0
    assert format_results((fail_result,)) == (
        "alpha: fail (wrong-verdict): native validity mismatch: expected True, observed False"
    )
    assert format_results((pass_result,)) == ""


# ---------------------------------------------------------------------------
# Default SVRL expectation evaluator
# ---------------------------------------------------------------------------


def test_default_evaluator_reads_svrl_structure():
    svrl = (
        f'<schematron-output xmlns="{SVRL_NS}">'
        "<successful-report><text>element</text></successful-report>"
        "</schematron-output>"
    )
    assert evaluate_expectation(svrl, "normalize-space(//svrl:successful-report) = 'element'")
    assert not evaluate_expectation(svrl, "normalize-space(//svrl:successful-report) = 'other'")


def test_default_evaluator_distinguishes_svrl_and_expression_failures():
    with pytest.raises(SvrlError, match="SVRL"):
        evaluate_expectation("<not-xml>", "true()")
    with pytest.raises(ExpectationError, match="expectation"):
        evaluate_expectation(f'<root xmlns="{SVRL_NS}"/>', "//svrl:broken[")


# ---------------------------------------------------------------------------
# Pinned corpus
# ---------------------------------------------------------------------------


def _available_corpus() -> Path:
    try:
        (CORPUS / "testsuite.xml").lstat()
    except FileNotFoundError:
        pytest.skip(f"pinned SchXslt corpus is missing at {CORPUS}")
    return CORPUS


def test_pinned_corpus_files_are_verbatim():
    root = _available_corpus()
    sums = {}
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, relative = line.split("  ", 1)
        sums[relative] = digest
    expected = {"LICENSE", "testsuite.xml"} | {
        f"tests/{path.name}" for path in (root / "tests").glob("*.xml")
    }
    assert set(sums) == expected
    for relative, digest in sums.items():
        assert hashlib.sha256((root / relative).read_bytes()).hexdigest() == digest
    license_text = (root / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text
    provenance = (root / "PROVENANCE.md").read_text(encoding="utf-8")
    assert "4b695a611d2d82506295ef86878b7072909575c0" in provenance


def test_pinned_corpus_inventory_and_dispositions():
    root = _available_corpus()
    cases = load_cases(root)
    assert {case.id for case in cases} == PINNED_CASE_IDS
    assert len(cases) == len(PINNED_CASE_IDS) == 27

    dispositions = load_dispositions(DISPOSITIONS)
    validate_dispositions(dispositions, {case.id: case for case in cases})
    plans = plan_cases(dispositions, {case.id: case for case in cases})
    excluded = [plan.case.id for plan in plans if plan.excluded]
    assert excluded == []

    overridden_validity = {
        plan.case.id for plan in plans if plan.expected_valid is not plan.case.expect_valid
    }
    assert len(overridden_validity) == 12
    assert all(plan.expected_valid for plan in plans if plan.case.id in overridden_validity)
    assert all(
        any("3.25" in reason for reason in plan.adjudications)
        for plan in plans
        if plan.case.id in overridden_validity
    )
    oracle_cases = {
        "extends-baseuri-fixup",
        "extends-recursive",
        "include-baseuri-fixup",
        "include-recursive",
        "pattern-documents",
        "rule-abstract",
    }
    assert all(
        plan.expectations == ("count(//svrl:successful-report) = 1",)
        for plan in plans
        if plan.case.id in oracle_cases
    )
    assert all(plan.expectations for plan in plans if plan.case.id in overridden_validity)


def test_full_pinned_corpus_execution():
    if not corpus_enabled(os.environ):
        pytest.skip(f"set {RUN_FULL_CORPUS_ENV}=1 to execute the pinned corpus")
    try:
        cases = load_cases(CORPUS)
    except CorpusUnavailable as exc:
        pytest.skip(str(exc))

    dispositions = load_dispositions(DISPOSITIONS)
    plans = plan_cases(dispositions, {case.id: case for case in cases})
    results = SchematronDriver().run_all(plans)

    counts = summarize(results)
    assert counts[Outcome.PASS] == len(cases) == 27
    assert counts[Outcome.FAIL] == 0
    assert counts[Outcome.ADAPTER_GAP] == 0
    assert counts[Outcome.PROFILE_EXCLUDED] == 0
    assert format_results(results) == ""
