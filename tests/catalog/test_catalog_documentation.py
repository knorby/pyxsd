"""The catalog and provider guides are indexed and state their contracts."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
PAGES = ("catalog.md", "providers.md")

RECORD_TYPES = (
    "ResourceRecord",
    "SchemaRecord",
    "FormatRecord",
    "ProfileRecord",
    "TransformRecord",
    "ProviderRecord",
    "FormulaRecord",
    "RequirementRecord",
)

MANIFEST_TABLES = (
    "resources",
    "schemas",
    "formats",
    "profiles",
    "transforms",
    "providers",
    "requirements",
    "formulas",
)

SUPPORTED_OASIS = (
    "catalog",
    "group",
    "xml:base",
    "prefer",
    "uri",
    "uriSuffix",
    "rewriteURI",
    "delegateURI",
    "public",
    "delegatePublic",
    "system",
    "systemSuffix",
    "rewriteSystem",
    "delegateSystem",
    "nextCatalog",
)


def _doc(name: str) -> str:
    return (DOCS / name).read_text(encoding="utf-8")


def _root(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _lower(text: str) -> str:
    return _flat(text).lower()


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+", _flat(text))


def _lower_sentences(text: str) -> list[str]:
    return [sentence.lower() for sentence in _sentences(text)]


def _has_sentence(text: str, *parts: str, lower: bool = False) -> bool:
    source = _lower_sentences(text) if lower else _sentences(text)
    wanted = tuple(part.lower() for part in parts) if lower else parts
    return any(all(part in sentence for part in wanted) for sentence in source)


def _lead(text: str) -> str:
    return text.split("\n## ", 1)[0].lower()


def test_guides_are_indexed():
    for page in PAGES:
        assert (DOCS / page).is_file(), page
    index = _doc("index.md")
    toctree_blocks = re.findall(r"```\{toctree\}\n(.*?)```", index, re.S)
    entries = {line.strip() for block in toctree_blocks for line in block.splitlines()}
    assert {"catalog", "providers"} <= entries
    for name in ("catalog", "providers"):
        assert f"{{doc}}`{name}`" in index, name


def test_catalog_guide_names_all_six_record_types():
    text = _flat(_doc("catalog.md"))
    for name in RECORD_TYPES:
        assert name in text, name
    for table in MANIFEST_TABLES:
        assert f"[{table}." in text, table


def test_catalog_guide_documents_offline_and_explicit_fetch():
    text = _doc("catalog.md")
    flat = _flat(text)
    for token in ("FetchMode.OFFLINE", "ON_DEMAND", "Catalog.fetch", "ResourceUnavailable"):
        assert token in flat, token
    assert _has_sentence(text, "FetchMode.OFFLINE", "default")
    assert _has_sentence(text, "ResourceUnavailable", "Catalog.fetch")


def test_catalog_guide_documents_exact_local_overrides():
    text = _doc("catalog.md")
    flat = _flat(text)
    for token in ("FileCatalogSource", "overrides="):
        assert token in flat, token
    assert _has_sentence(text, "canonical", "exact", lower=True)
    assert _has_sentence(text, "installed", "override", "cannot", lower=True)


def test_catalog_guide_documents_structural_overlays():
    text = _doc("catalog.md")
    flat = _flat(text)
    for token in ("ProfileOverlay", "AddAction", "RemoveAction", "ReplaceAction"):
        assert token in flat, token
    assert "ordered" in flat.lower()
    assert "base profile" in flat.lower()
    assert _has_sentence(text, "settings", "validation", "remove", lower=True)


def test_catalog_guide_documents_resource_and_member_locks():
    text = _doc("catalog.md")
    flat = _flat(text)
    for token in ("CatalogLock", "SHA-256", "archive", "member", "informational"):
        assert token in flat, token
    assert _has_sentence(text, "distribution version", "stale", lower=True)
    assert _has_sentence(text, "manifest", "sha-256", lower=True)


def test_catalog_guide_has_no_provider_release_pins():
    text = _doc("catalog.md")
    flat = _flat(text)
    pinned = [sentence for sentence in _sentences(text) if "release pin" in sentence.lower()]
    assert pinned
    for sentence in pinned:
        assert re.search(r"\b(?:no|not|never)\b", sentence.lower()), sentence
    for sentence in _lower_sentences(text):
        mentions_version = "provider version" in sentence or "observed" in sentence
        mentions_lock = "lock input" in sentence or "inputs to a lock" in sentence
        if mentions_version and mentions_lock:
            assert re.search(r"\b(?:no|not|never)\b", sentence), sentence
    assert "diagnostic" in flat.lower()
    assert not re.search(r"(?:requires?|pins?|inputs?)[^.]*release pin", flat.lower())


def test_catalog_guide_names_only_supported_oasis_entries():
    text = _doc("catalog.md").split("## Map OASIS catalog locations\n", 1)[1].split("\n## ", 1)[0]
    listed = re.findall(r"^\| `([^`]+)` \|", text, re.M)
    assert len(listed) == len(SUPPORTED_OASIS)
    assert set(listed) == set(SUPPORTED_OASIS)
    assert _has_sentence(text, "does not", "validate DTDs", "DTD Compatibility")
    assert _has_sentence(text, "XML parser", "DOCTYPE", "external entities")
    assert _has_sentence(text, "ResolutionStep", "winning path")
    assert _has_sentence(text, "CatalogResourcePolicy", "cache")
    guide = _lower(_doc("catalog.md"))
    for stale in ("inert", "unsupportedcatalogentry", "supports all oasis"):
        assert stale not in guide


def test_catalog_guide_documents_the_fail_closed_next_catalog_deviation():
    text = _doc("catalog.md")
    flat = _flat(text)
    lowered = flat.lower()
    for phrase in ("`nextCatalog`", "missing or unreadable", "CatalogDefinitionError"):
        assert phrase in flat, phrase
    assert "fails closed" in lowered
    assert "deliberate" in lowered


def test_providers_guide_documents_paths_and_remediation():
    text = _doc("providers.md")
    flat = _flat(text)
    for token in (
        "ProviderEntry",
        "paths=",
        "configure(",
        "invalidate(",
        "ProviderProbe",
        "available",
        "Remediation",
        "ProviderProbeError",
    ):
        assert token in flat, token
    assert _has_sentence(text, "path change", "invalidate", "only", lower=True)


def test_providers_guide_documents_absence_and_no_installation():
    text = _doc("providers.md")
    lowered = _lower(text)
    assert "unavailable" in lowered and "broken" in lowered
    assert "never installs" in lowered or "does not install" in lowered
    assert "does not execute" in lowered
    assert "observed" in lowered and "diagnostic" in lowered
    for phrase in ("automatically installs", "will install", "runs transforms"):
        assert phrase not in lowered, phrase


def test_catalog_guide_documents_installed_contributors():
    text = _doc("catalog.md")
    flat = _flat(text)
    for token in (
        "pyxsd.catalog",
        "catalog_version",
        "manifest_revision",
        "informational",
    ):
        assert token in flat, token
    assert "0.1.0" not in flat
    assert not re.search(r"\b\d+\.\d+\.\d+\b", flat)
    assert "pip install pyxsd-catalog" not in flat.lower()


def test_guides_distinguish_integrity_from_trust_and_detection_from_execution():
    catalog_text = _lower(_doc("catalog.md"))
    provider_text = _lower(_doc("providers.md"))
    assert "publisher" in catalog_text and "integrity" in catalog_text
    assert "capability" in provider_text and "execution" in provider_text


def test_guides_lead_with_capabilities():
    catalog_lead = _lead(_doc("catalog.md"))
    for word in ("offline", "verified", "reuse"):
        assert word in catalog_lead, word
    provider_lead = _lead(_doc("providers.md"))
    for word in ("lazy", "capabilit", "remediation"):
        assert word in provider_lead, word
    for lead in (catalog_lead, provider_lead):
        for forbidden in ("experimental", "limitation", "not supported"):
            assert forbidden not in lead, forbidden


def test_guides_carry_no_markers_or_unsupported_claims():
    forbidden = (
        "generated by",
        "rendered by",
        "docs/superpowers",
        "/users/",
        "xslt replacement",
        "browser xslt",
        "full oasis",
        "oasis conformance",
        "automatically installs",
        "will install",
    )
    for page in PAGES:
        lowered = _lower(_doc(page))
        for phrase in forbidden:
            assert phrase not in lowered, (page, phrase)


def test_readme_index_changelog_capability_lists():
    readme = _flat(_root("README.md"))
    lowered = readme.lower()
    assert "catalog.html" in readme and "providers.html" in readme
    assert "catalog record" in lowered and "verified" in lowered
    assert "provider" in lowered and ("lazy" in lowered or "lazily" in lowered)
    changelog = _root("CHANGELOG.md")
    block = changelog.split("## [Unreleased]", 1)[1].split("\n## ", 1)[0]
    assert "### Added" in block
    added = block.split("### Added", 1)[1].split("\n### ", 1)[0]
    assert "catalog.html" in added and "providers.html" in added


def test_public_api_modules_include_both_facades_and_preflight():
    conf = DOCS / "conf.py"
    module = ast.parse(conf.read_text(encoding="utf-8"))
    (registered,) = (
        statement.value
        for statement in module.body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "PUBLIC_API_MODULES"
            for target in statement.targets
        )
    )
    names = set(ast.literal_eval(registered.args[0]))
    assert {"pyxsd.catalog", "pyxsd.providers"} <= names
    assert {
        name
        for name in names
        if name.startswith("pyxsd.catalog.") or name.startswith("pyxsd.providers.")
    } == {
        "pyxsd.catalog.bundles",
        "pyxsd.catalog.preflight",
        "pyxsd.catalog.release",
        "pyxsd.providers.local",
    }


def test_capability_lists_mention_complete_oasis_resolution():
    for relative in ("README.md", "docs/index.md", "CHANGELOG.md"):
        flat = _flat(_root(relative))
        for phrase in (
            "OASIS XML Catalogs 1.1",
            "rewrite",
            "suffix",
            "delegate",
            "nextCatalog",
            "ResolutionStep",
        ):
            assert phrase in flat, (relative, phrase)
    catalog_guide = _flat(_doc("catalog.md"))
    assert "does not parse or validate DTDs" in catalog_guide


def test_catalog_guide_documents_the_type_aliases():
    text = _doc("catalog.md")
    for name in ("ActionValue", "NativeScalar", "NativeValue"):
        assert f".. py:type:: pyxsd.catalog.{name}" in text, name


def test_guide_python_blocks_parse():
    blocks = [
        block
        for page in PAGES
        for block in re.findall(r"^```python\n(.*?)^```", _doc(page), re.S | re.M)
    ]
    assert blocks
    for block in blocks:
        ast.parse(block)


def test_catalog_guide_documents_schema_sources_and_public_node_helpers():
    conf = DOCS / "conf.py"
    module = ast.parse(conf.read_text(encoding="utf-8"))
    (registered,) = (
        statement.value
        for statement in module.body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "PUBLIC_API_MODULES"
            for target in statement.targets
        )
    )
    assert "pyxsd.nodes" in set(ast.literal_eval(registered.args[0]))
    catalog_text = _doc("catalog.md")
    catalog_flat = _flat(catalog_text)
    for token in (
        "Catalog.schema_source",
        "SchemaSource",
        'extensions="declared"',
        "offline",
        "pyxsd-catalog",
    ):
        assert token in catalog_flat, token
    assert "official" not in catalog_text.lower()
    api_text = _flat(_doc("api.md"))
    for token in (
        "pyxsd.nodes.expanded_name",
        "pyxsd.nodes.index_by_id",
        "do not implement XML ID typing, XLink, or XInclude",
    ):
        assert token in api_text, token


def test_catalog_guide_documents_manifest_identity_recursion_and_route_graph():
    text = _flat(_doc("catalog.md"))
    for token in (
        "catalog_version = 1",
        "manifest_id",
        "installed:{distribution}:{entry_point}:{manifest_id}",
        "recursive=True",
        "manifests",
        "PackageCatalogSource",
        "FileCatalogSource",
        "overrides=",
        "closure",
        "binding",
        "acquisition",
        "resolver",
        "extensions",
        "atomic format edge",
        "goal",
        "discovered",
        "lock_version = 1",
        "transforms",
        "display-only",
    ):
        assert token in text, token
    for retired in (
        "pyxsd.official",
        "ImplementationRecord",
        "implementation=",
        "--implementation",
        "implementation_id",
        "catalog_version = 2",
        "lock_version = 2",
        "lock version `2`",
    ):
        assert retired not in text, retired


def test_component_root_placeholder_commands_use_console_fences():
    found: set[str] = set()
    for path in sorted((ROOT / "examples").rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"```(\w+)\n(.*?)```", text, re.S):
            kind, body = match.groups()
            if "PYXSD_CATALOG_COMPONENT_ROOT=" not in body:
                continue
            found.add(path.relative_to(ROOT).as_posix())
            assert kind == "console", (path.relative_to(ROOT), kind)
            lines = [line for line in body.splitlines() if line.strip()]
            assert lines and lines[0].startswith("$ "), (path.relative_to(ROOT), body)
            for line in lines[1:]:
                assert line.startswith("    "), (path.relative_to(ROOT), line)
    assert found == {"examples/citygml/README.md", "examples/musicxml/README.md"}


def test_docs_and_examples_name_no_retired_catalog_model():
    pages = [
        ROOT / "README.md",
        ROOT / "docs" / "catalog.md",
        ROOT / "docs" / "pipelines.md",
        ROOT / "docs" / "mcp.md",
        ROOT / "docs" / "mcp-deployment.md",
        ROOT / "docs" / "api.md",
        ROOT / "docs" / "supported.md",
        ROOT / "docs" / "formats.md",
        ROOT / "docs" / "nvdl.md",
        ROOT / "docs" / "cli.md",
        ROOT / "docs" / "providers.md",
        ROOT / "docs" / "rendering-examples.md",
        ROOT / "docs" / "integrations.md",
        ROOT / "docs" / "index.md",
    ]
    examples = [
        path
        for path in sorted((ROOT / "examples").rglob("*"))
        if path.is_file()
        and path.suffix in {".py", ".toml", ".md"}
        and "out" not in path.parts
        and "__pycache__" not in path.parts
    ]
    assert examples, "expected example families in the core checkout"
    retired_tokens = (
        "pyxsd.official",
        "ImplementationRecord",
        "implementation=",
        "--implementation",
        "implementation_id",
        "pyxsd_catalog.adapters",
        "pyxsd_catalog._schemas",
        "pyxsd-catalog[xrechnung]",
        "pyxsd-catalog[weasyprint,reportlab]",
        "catalog_version = 2",
        "lock_version = 3",
        "lock version `2`",
        "version-2 lock",
    )
    retired_patterns = (
        r"pyxsd_catalog\.[a-z_]+\.(?:compile_schema|fetch_schema)",
        r"from pyxsd_catalog\.[a-z_]+\.schemas",
    )
    for path in [*pages, *examples]:
        text = path.read_text(encoding="utf-8")
        lowered = text.lower()
        for token in retired_tokens:
            assert token.lower() not in lowered, (path.relative_to(ROOT), token)
        for pattern in retired_patterns:
            assert not re.search(pattern, text), (path.relative_to(ROOT), pattern)


# --- durable agent guidance and public contracts ------------------------------


def _agents() -> str:
    return _root("AGENTS.md")


def test_agents_file_keeps_durable_rules_and_drops_temporary_working_notes():
    text = _agents()
    lowered = _lower(text)
    for pattern in (
        r"\bv1\.5\.0\b",
        r"\bunreleased and still in development\b",
        r"\bmerged prs\b",
        r"\bstill in development\b",
        r"\buntil the first `pyxsd-catalog` release\b",
        r"\bspending time or money\b",
        r"\bdo not spend time or money\b",
        r"\bbreak their record models\b",
        r"\btask \d+\b",
        r"\bt\d{1,2}\b",
        r"\bsession\b",
        r"\bdocs/superpowers\b",
        r"\bthe last release tag\b",
        r"\bcompatibility rules for released\b",
    ):
        assert not re.search(pattern, lowered), pattern
    for durable in (
        "## catalog, routes, providers, and provisioning",
        "core owns the reusable catalog and execution machinery",
        "no privileged conversion hub",
        "route enumeration returns every candidate",
        "display-only guidance",
        "not a package manager",
        "keep core independent of",
        "## python api documentation",
        "## every change needs 100% patch coverage",
        "## xsts conformance",
        "## do not depend on the developer machine",
        "## concurrency",
        "## prefer schema-backed xml representations",
        "## example outputs carry no library markers",
    ):
        assert durable in lowered, durable
    # The durable design rules that replaced the status notes.
    for rule in (
        "structural eligibility is not local readiness",
        "`guarantees` are existential",
        "`preserves` are universal",
        "content resources are declared by the records that use them",
        "formula enumeration is complete",
        "search-budget exhaustion",
        "core-owned `catalog:pyxsd/provider/xslt@1`",
        "docs/catalog.md",
        "docs/pipelines.md",
        "route matrix",
    ):
        assert rule in lowered, rule
    # The planner/preflight distinction and the budget trigger stay precise.
    assert 'eligibility == "eligible"' not in lowered
    assert 'route.state == "ineligible"' in lowered
    for token in ("routecandidate", "setuproute", "setuproute.state", "structural_remediation"):
        assert token in lowered, token
    assert _has_sentence(_agents(), "max_expansions", "RoutePlanningError", lower=True)
    for sentence in _lower_sentences(_agents()):
        if "routeplanningererror" in sentence:
            assert "max_steps" not in sentence, sentence
            assert "max_cost" not in sentence, sentence


def test_catalog_guide_documents_bare_formats_and_core_provider_trust():
    text = _doc("catalog.md")
    flat = _flat(text)
    lowered = _lower(text)
    for token in (
        "bare format",
        "formats alone",
        "core_catalog_source",
        "catalog:pyxsd/provider/xslt@1",
        "pyxsd.pipeline.xslt:XsltProvider",
        "ProviderRegistry.register",
    ):
        assert token in flat, token
    assert _has_sentence(text, "copying", "entry point", "trust", lower=True)
    assert _has_sentence(text, "distribution", "pyxsd", lower=True)
    assert "0.1.0" not in flat
    assert not re.search(r"\b\d+\.\d+\.\d+\b", flat)
    assert "pyxsd-catalog" in flat and "pip install pyxsd-catalog" not in lowered


def test_catalog_guide_documents_resource_first_declarations():
    text = _doc("catalog.md")
    flat = _flat(text)
    lowered = _lower(text)
    for token in (
        "SetupReport.resources",
        "SetupRoute.resource_ids",
        "SetupResource",
        "FormulaPreflight.describe",
        "FormulaPreflight.check",
        "resources = { stylesheet = ",
        "bundle",
        "extra",
        "distribution",
        "runner",
        "executable",
        "native-library",
        "service",
    ):
        assert token in flat, token
    # Content resources are never requirements; the retired wording that
    # listed a verified resource among requirement examples is gone.
    assert "such as a verified resource" not in lowered
    assert "content resources are never requirements" in lowered
    assert _has_sentence(text, "describe", "reads no resource", lower=True)
    assert _has_sentence(text, "check", "verifies each resource once", lower=True)
    assert _has_sentence(text, "resource_ids", "closure", lower=True)


def test_catalog_guide_documents_guarantees_versus_preserves():
    text = _doc("catalog.md")
    lowered = _lower(text)
    for token in ("`guarantees`", "`preserves`", "at least one transform", "every transform"):
        assert token in lowered, token
    assert _has_sentence(text, "guarantees", "at least one", lower=True)
    assert _has_sentence(text, "preserves", "every transform", lower=True)
    for surface in ("planning", "preflight", "locking"):
        assert surface in lowered, surface
    assert _has_sentence(text, "names", "transform", lower=True)
    assert "does not preserve" in lowered


def test_guides_document_structural_eligibility_and_complete_enumeration():
    catalog_text = _doc("catalog.md")
    pipeline_text = _doc("pipelines.md")
    for name, text in (("catalog.md", catalog_text), ("pipelines.md", pipeline_text)):
        flat = _flat(text)
        lowered = _lower(text)
        for token in ("eligibility", "structural_remediation", "ineligible", "max_routes=None"):
            assert token in flat, (name, token)
        assert _has_sentence(text, "ineligible", "every environment", lower=True), name
        assert _has_sentence(text, "eligible", "local", "readiness", lower=True), name
        assert "32" in flat, name
    for token in ("omitted_available", "omitted_blocked", "RoutePlanningError", "search budget"):
        assert token in _flat(pipeline_text), token
    assert _has_sentence(pipeline_text, "exhaust", "raises", lower=True)
    assert _has_sentence(pipeline_text, "omitted_available", "omitted_blocked", lower=True)
    lowered = _lower(catalog_text)
    for token in ("describe", "complete", "release", "eligible"):
        assert token in lowered, token
    assert _has_sentence(catalog_text, "release", "ineligible", lower=True)
    assert _has_sentence(catalog_text, "lock", "errors", "propagate", lower=True)
    assert _has_sentence(catalog_text, "declare", "no", "cap", lower=True) or _has_sentence(
        catalog_text, "describe", "result-count", lower=True
    )


def test_guides_distinguish_route_candidate_eligibility_from_setup_route_state():
    """`eligibility` belongs to planner RouteCandidate values; `describe` returns SetupRoute.state."""
    catalog_text = _doc("catalog.md")
    pipeline_text = _doc("pipelines.md")
    for name, text in (("catalog.md", catalog_text), ("pipelines.md", pipeline_text)):
        flat = _flat(text)
        assert "RouteCandidate" in flat, name
        assert 'eligibility == "eligible"' not in flat, name
        assert _has_sentence(text, "RouteCandidate", "eligibility", lower=True), name
    # `eligibility` is never attributed to preflight describe/SetupRoute results.
    for sentence in _lower_sentences(catalog_text):
        if "eligibility" not in sentence:
            continue
        for wrong in ("setuproute", "setupreport", "describe", "formula preflight"):
            assert wrong not in sentence, sentence
    # Preflight projects the verdict as SetupRoute.state, and release selection
    # filters route.state, not eligibility.
    catalog_flat = _flat(catalog_text)
    pipeline_flat = _flat(pipeline_text)
    assert "SetupRoute.state" in catalog_flat
    assert _has_sentence(catalog_text, "SetupRoute.state", "declared", lower=True)
    assert _has_sentence(catalog_text, "SetupRoute.state", "ineligible", lower=True)
    assert 'route.state == "ineligible"' in catalog_flat
    assert _has_sentence(catalog_text, "release selection", "state ==", lower=True) or (
        _has_sentence(catalog_text, "release", "route.state", "ineligible", lower=True)
    )
    assert "SetupRoute.state" in pipeline_flat or _has_sentence(
        pipeline_text, "ineligible", "structural_remediation", lower=True
    )
    assert _has_sentence(pipeline_text, "RouteCandidate", "structural_remediation", lower=True)


def test_guides_name_only_max_expansions_as_a_planning_error():
    catalog_text = _doc("catalog.md")
    pipeline_text = _doc("pipelines.md")
    for name, text in (("catalog.md", catalog_text), ("pipelines.md", pipeline_text)):
        flat = _flat(text)
        lowered = _lower(text)
        assert "route-search-limit" in flat, name
        assert _has_sentence(text, "max_expansions", "RoutePlanningError", lower=True), name
        assert _has_sentence(text, "max_steps", "max_cost", "ineligible", lower=True), name
        # No sentence may claim the step or cost budget raises RoutePlanningError.
        for sentence in _lower_sentences(text):
            if "routeplanningererror" in sentence:
                assert "max_steps" not in sentence, (name, sentence)
                assert "max_cost" not in sentence, (name, sentence)
        assert "a `max_steps`, `max_cost`, or `max_expansions` limit" not in lowered, name


def test_pipeline_guide_documents_transform_resources_and_generic_packaging():
    text = _doc("pipelines.md")
    flat = _flat(text)
    lowered = _lower(text)
    for token in (
        "resources = { stylesheet = ",
        "input.resources",
        "compose_xhtml",
        "resource-package",
        "PipelineResource",
    ):
        assert token in flat, token
    assert _has_sentence(text, "transform", "resources", "policy", lower=True)
    assert _has_sentence(text, "compose_xhtml", "stylesheet", lower=True)
    assert _has_sentence(text, "self-contained", lower=True)
    assert _has_sentence(text, "package", "members", "resourcebag", lower=True)
    # compose_xhtml's stylesheet is required, keyword-only, and appended when
    # the document has no matching link; the catalog default is an asset record.
    assert "optional default stylesheet" not in lowered
    assert _has_sentence(text, "stylesheet", "pipelineresource", lower=True)
    assert _has_sentence(text, "stylesheet", "keyword-only", lower=True)
    assert _has_sentence(text, "stylesheet", "relative link", lower=True)
    assert _has_sentence(text, "stylesheet", "package-embedded asset", lower=True)
    # Generic packaging is a core seam; no vocabulary owns it.
    for accidental in ("xrechnung", "invoice.css", "ubl", "weasyprint"):
        assert not re.search(rf"\b{re.escape(accidental)}\b", lowered), accidental


def test_guides_carry_no_task_number_working_notes():
    for page in ("catalog.md", "pipelines.md"):
        text = _doc(page)
        assert not re.search(r"\bT\d{1,2}\b", text), (page, re.search(r"\bT\d{1,2}\b", text))
        assert "task " not in _lower(text)


def test_guides_document_bounded_presentation_omissions():
    text = _doc("pipelines.md")
    lowered = _lower(text)
    assert "presentation" in lowered and "omission" in lowered
    assert _has_sentence(text, "truncation", "exhaustion", lower=True)
    assert _has_sentence(text, "interactive", "32", lower=True)
