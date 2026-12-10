"""Nested NVDL candidate validation and sequential schema reuse (Task 8)."""

from __future__ import annotations

import io
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import cast
from xml.sax.saxutils import escape

import pytest

import pyxsd.nvdl as nvdl
from pyxsd.nvdl import NvdlLimits
from pyxsd.nvdl.adapters import (
    CandidateAdapterRegistry,
    NestedNvdlCandidateAdapter,
    PredefinedSchemaAdapter,
    RelaxNgCandidateAdapter,
    SchematronCandidateAdapter,
    XsdCandidateAdapter,
)
from pyxsd.nvdl.candidates import CandidateKind
from pyxsd.nvdl.compiler import NvdlProgram
from pyxsd.nvdl.errors import NvdlLimitError, NvdlSchemaError, NvdlScriptError
from pyxsd.nvdl.model import SchemaReference
from pyxsd.nvdl.schemas import (
    CandidateContext,
    NvdlSchemaLoader,
    SchemaContext,
    SchemaResourceIdentity,
)
from pyxsd.pipeline import (
    AdapterExecutionError,
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    PipelineExecutionError,
    PipelineResult,
    SourceRef,
    Validity,
)
from pyxsd.pipeline.errors import CapabilityUnavailable
from pyxsd.xdm.nodes import NodeKind, XdmDocument

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
RNG_NS = "http://relaxng.org/ns/structure/1.0"

XSD_ROOT_ITEM = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root"><xs:complexType>'
    '<xs:sequence><xs:element name="item" type="xs:string"/></xs:sequence>'
    "</xs:complexType></xs:element></xs:schema>"
)

CHILD_ELEMENT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
    '<anyNamespace match="elements"><validate schema="schema.xsd" useMode="c"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

PARENT_ELEMENT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><validate schema="child.nvdl" useMode="m"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

RNG_ATTRIBUTE = (
    f'<grammar xmlns="{RNG_NS}"><start>'
    '<attribute name="code"><data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" '
    'type="int"/></attribute></start></grammar>'
)

# The child deliberately has no element rule: simplification adds a default
# element reject, so only the attribute wrapper can permit the virtual owner.
CHILD_ATTRIBUTE_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
    '<anyNamespace match="attributes"><validate schema="attr.rng" useMode="c"/></anyNamespace>'
    "</mode></rules>"
)

PARENT_ATTRIBUTE_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><attach/></anyNamespace>'
    '<anyNamespace match="attributes"><validate schema="child-attr.nvdl" useMode="m"/>'
    "</anyNamespace></mode></rules>"
)

CHILD_NAMESPACE_ATTRIBUTE_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
    '<namespace ns="urn:a" match="attributes"><validate schema="a.rng" useMode="c"/></namespace>'
    '<namespace ns="urn:b" match="attributes"><validate schema="b.rng" useMode="c"/></namespace>'
    "</mode></rules>"
)

EXPLICIT_ATTACH_ATTRIBUTE_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
    '<namespace ns="urn:a" match="attributes"><validate schema="a.rng" useMode="c"/></namespace>'
    '<namespace ns="urn:b" match="attributes"><validate schema="b.rng" useMode="c"/></namespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

NAMESPACE_ATTRIBUTE_SCHEMAS = {
    "a.rng": (
        f'<grammar xmlns="{RNG_NS}" xmlns:a="urn:a"><start>'
        '<attribute name="a:att"><text/></attribute></start></grammar>'
    ),
    "b.rng": (
        f'<grammar xmlns="{RNG_NS}" xmlns:b="urn:b"><start>'
        '<attribute name="b:att"><text/></attribute></start></grammar>'
    ),
}


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def write(tmp_path: Path, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def element_tree(tmp_path: Path) -> Path:
    write(tmp_path, "schema.xsd", XSD_ROOT_ITEM)
    write(tmp_path, "child.nvdl", CHILD_ELEMENT_SCRIPT)
    return write(tmp_path, "parent.nvdl", PARENT_ELEMENT_SCRIPT)


class DepthCounter:
    def __init__(self) -> None:
        self.active = 0
        self.maximum = 0
        self.compile_calls: list[str] = []
        self.validate_calls = 0
        self.nested_entry_depths: list[int] = []


class CountingXsdAdapter(XsdCandidateAdapter):
    def __init__(self, counter: DepthCounter) -> None:
        self.counter = counter

    def compile(self, schema, context):
        self.counter.compile_calls.append(schema.identity.location)
        return super().compile(schema, context)

    def validate(self, candidate, context):
        self.counter.active += 1
        self.counter.maximum = max(self.counter.maximum, self.counter.active)
        self.counter.validate_calls += 1
        try:
            return super().validate(candidate, context)
        finally:
            self.counter.active -= 1


class CountingNestedAdapter(NestedNvdlCandidateAdapter):
    def __init__(self, counter: DepthCounter) -> None:
        self.counter = counter

    def validate(self, candidate, context):
        self.counter.nested_entry_depths.append(self.counter.active)
        return super().validate(candidate, context)


class FailingXsdAdapter(XsdCandidateAdapter):
    def validate(self, candidate, context):
        raise RuntimeError("xsd validate boom")


# -- element nesting --------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml,expected",
    [
        ("<root><item>x</item></root>", Validity.VALID),
        ("<root><bad/></root>", Validity.INVALID),
    ],
)
def test_nested_element_validity_wraps_native_child_result(tmp_path, xml, expected):
    program = nvdl.compile(str(element_tree(tmp_path)))
    document = pipeline_document(xml)
    dispatch = program.dispatch(document)
    assert len(dispatch.candidates) == 1
    candidate = dispatch.candidates[0]
    assert candidate.kind is CandidateKind.ELEMENT
    plan = program.compile_plan(document, dispatch=dispatch)
    assert set(plan.nodes) == {f"nvdl/{candidate.candidate_id}", "group"}

    result = Pipeline().run(plan, document)
    assert result.validity is expected
    assert result.original_document is document
    assert result.final_document is document
    assert dict(result.bindings) == {}
    parent_action = result.actions[f"nvdl/{candidate.candidate_id}"]
    assert parent_action.binding is None
    assert parent_action.bindings == ()
    assert parent_action.views == (None,)

    native = result.native_reports[f"nvdl/{candidate.candidate_id}"][0]
    assert type(native) is PipelineResult
    assert native.validity is expected
    assert native.report.issues == result.report.issues
    assert native.original_document is not document
    native_tree = native.original_document.tree
    assert isinstance(native_tree, XdmDocument)
    assert native_tree.root_element.local_name == "root"
    assert native.final_document is native.original_document
    assert dict(native.bindings) == {}
    assert "group" in native.actions
    assert len(native.actions) == 2
    child_node_id = next(node_id for node_id in native.actions if node_id.startswith("nvdl/"))
    assert native.views[child_node_id][0] is not None
    if expected is Validity.INVALID:
        assert result.report.issues
        assert {issue.code for issue in result.report.issues} == {"xsd-invalid"}
    else:
        assert result.report.issues == ()


def test_nested_inline_child_script(tmp_path):
    # Inline NVDL reaches the loader as schema text: an NVDL-namespace
    # element is not foreign schema content, so the child script is text.
    child_script = (
        f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
        '<anyNamespace match="elements"><validate useMode="c"><schema>'
        f"{XSD_ROOT_ITEM}"
        "</schema></validate></anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    script = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements"><validate schemaType="application/xml" useMode="m">'
        f"<schema>{escape(child_script)}</schema></validate></anyNamespace>"
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    program = nvdl.compile(io.BytesIO(script.encode()))
    document = pipeline_document("<root><item>x</item></root>")
    result = Pipeline().run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID


# -- attribute nesting ------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml,expected",
    [
        ('<root code="7"/>', Validity.VALID),
        ('<root code="bad"/>', Validity.INVALID),
    ],
)
def test_nested_attribute_applies_child_start_mode_to_virtual_owner(tmp_path, xml, expected):
    write(tmp_path, "attr.rng", RNG_ATTRIBUTE)
    write(tmp_path, "child-attr.nvdl", CHILD_ATTRIBUTE_SCRIPT)
    parent = write(tmp_path, "parent.nvdl", PARENT_ATTRIBUTE_SCRIPT)
    program = nvdl.compile(str(parent))
    document = pipeline_document(xml)
    dispatch = program.dispatch(document)
    assert len(dispatch.candidates) == 1
    candidate = dispatch.candidates[0]
    assert candidate.kind is CandidateKind.ATTRIBUTE
    assert candidate.root.local_name == "virtualElement"

    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is expected
    assert result.original_document is document
    assert result.final_document is document
    native = result.native_reports[f"nvdl/{candidate.candidate_id}"][0]
    assert type(native) is PipelineResult
    assert native.validity is expected
    native_tree = native.original_document.tree
    assert isinstance(native_tree, XdmDocument)
    assert native_tree.root_element.local_name == "virtualElement"
    assert "group" in native.actions
    assert set(native.actions) == {
        node_id for node_id in native.actions if node_id == "group" or node_id.startswith("nvdl/")
    }
    assert len(native.actions) == 2


@pytest.mark.parametrize(
    "xml,expected",
    [
        ('<root xmlns:a="urn:a" a:att="x"/>', Validity.VALID),
        ('<root xmlns:c="urn:c" c:att="x"/>', Validity.INVALID),
        ('<root att="x"/>', Validity.INVALID),
    ],
)
def test_nested_attribute_default_rejects_unmatched_attributes(tmp_path, xml, expected):
    for name, content in NAMESPACE_ATTRIBUTE_SCHEMAS.items():
        write(tmp_path, name, content)
    write(tmp_path, "child-attr.nvdl", CHILD_NAMESPACE_ATTRIBUTE_SCRIPT)
    parent = write(tmp_path, "parent.nvdl", PARENT_ATTRIBUTE_SCRIPT)
    program = nvdl.compile(str(parent))
    document = pipeline_document(xml)
    dispatch = program.dispatch(document)
    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is expected
    native = result.native_reports[f"nvdl/{dispatch.candidates[0].candidate_id}"][0]
    assert type(native) is PipelineResult
    assert native.validity is expected
    if expected is Validity.INVALID:
        assert native.report.issues
        assert all(issue.code == "nvdl-predefined-reject" for issue in native.report.issues)
        assert set(native.actions) != {"nvdl/no-duties"}


@pytest.mark.parametrize(
    "xml",
    ['<root xmlns:c="urn:c" c:att="x"/>', '<root att="x"/>'],
)
def test_nested_attribute_explicit_attach_remains_attach(tmp_path, xml):
    for name, content in NAMESPACE_ATTRIBUTE_SCHEMAS.items():
        write(tmp_path, name, content)
    write(tmp_path, "child-attr.nvdl", EXPLICIT_ATTACH_ATTRIBUTE_SCRIPT)
    parent = write(tmp_path, "parent.nvdl", PARENT_ATTRIBUTE_SCRIPT)
    program = nvdl.compile(str(parent))
    document = pipeline_document(xml)
    dispatch = program.dispatch(document)
    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is Validity.VALID
    native = result.native_reports[f"nvdl/{dispatch.candidates[0].candidate_id}"][0]
    assert type(native) is PipelineResult
    assert native.validity is Validity.VALID
    assert set(native.actions) == {"nvdl/no-duties"}


# -- cycles, depth, capabilities ---------------------------------------------------------


def _cycle_script(target: str) -> str:
    return (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        f'<anyNamespace match="elements"><validate schema="{target}" useMode="m"/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )


def test_nested_direct_cycle_is_operational_with_chain(tmp_path):
    write(tmp_path, "schema.xsd", XSD_ROOT_ITEM)
    write(tmp_path, "a.nvdl", _cycle_script("a.nvdl"))
    program_script = write(tmp_path, "top.nvdl", _cycle_script("a.nvdl"))
    with pytest.raises(NvdlSchemaError) as caught:
        nvdl.compile(str(program_script))
    assert caught.value.code == "nvdl-schema-cycle"
    locations = [identity.location for identity in caught.value.chain]
    assert len(locations) == 2
    assert locations[0] == locations[1]
    assert locations[0].endswith("a.nvdl")


def test_nested_indirect_cycle_chain_and_no_partial_cache(tmp_path):
    write(tmp_path, "schema.xsd", XSD_ROOT_ITEM)
    path_a = write(tmp_path, "a.nvdl", _cycle_script("b.nvdl"))
    write(tmp_path, "b.nvdl", _cycle_script("a.nvdl"))
    top = write(tmp_path, "top.nvdl", _cycle_script("a.nvdl"))

    with pytest.raises(NvdlSchemaError) as caught:
        nvdl.compile(str(top))
    assert caught.value.code == "nvdl-schema-cycle"
    basenames = [Path(identity.location).name for identity in caught.value.chain]
    assert basenames == ["a.nvdl", "b.nvdl", "a.nvdl"]

    loader = NvdlSchemaLoader()
    with pytest.raises(NvdlSchemaError):
        loader.load(SchemaReference(uri=str(path_a)))
    assert loader.closure == ()
    assert loader.cache_size == 0

    write(tmp_path, "b.nvdl", _cycle_script("schema.xsd"))
    entry = loader.load(SchemaReference(uri=str(path_a)))
    assert entry.language == "nvdl"
    assert hasattr(entry.native, "dispatch")
    closure = cast("tuple[SchemaResourceIdentity, ...]", loader.closure)
    languages: set[str] = {closed.language for closed in closure}
    assert languages == {"nvdl", "xsd"}


def test_nested_max_schema_depth_is_operational(tmp_path):
    write(tmp_path, "schema.xsd", XSD_ROOT_ITEM)
    write(tmp_path, "c.nvdl", _cycle_script("schema.xsd"))
    write(tmp_path, "b.nvdl", _cycle_script("c.nvdl"))
    top = write(tmp_path, "top.nvdl", _cycle_script("b.nvdl"))
    with pytest.raises(NvdlLimitError) as caught:
        nvdl.compile(str(top), limits=NvdlLimits(max_schema_depth=2))
    assert caught.value.budget == "max_schema_depth"
    assert caught.value.stage == "schema-load"
    assert caught.value.configured == 2
    assert caught.value.observed == 3


def _registry_without_nested() -> CandidateAdapterRegistry:
    return CandidateAdapterRegistry(
        [
            PredefinedSchemaAdapter(),
            XsdCandidateAdapter(),
            RelaxNgCandidateAdapter(),
            SchematronCandidateAdapter(),
        ]
    )


def test_nested_missing_capability_is_operational(tmp_path):
    parent = element_tree(tmp_path)
    with pytest.raises(CapabilityUnavailable) as caught:
        nvdl.compile(str(parent), adapters=_registry_without_nested())
    assert caught.value.code == "nvdl-unknown-schema-language"
    assert caught.value.capabilities == ("nvdl",)
    assert caught.value.remediation is not None
    assert "pyxsd.nvdl.nested" not in caught.value.remediation.alternatives
    assert "pyxsd.nvdl.xsd" in caught.value.remediation.alternatives


def test_nested_required_option_is_operational(tmp_path):
    write(tmp_path, "schema.xsd", XSD_ROOT_ITEM)
    write(tmp_path, "child.nvdl", CHILD_ELEMENT_SCRIPT)
    script = PARENT_ELEMENT_SCRIPT.replace(
        '<validate schema="child.nvdl" useMode="m"/>',
        '<validate schema="child.nvdl" useMode="m">'
        '<option name="https://example.test/required" mustSupport="true"/></validate>',
    )
    parent = write(tmp_path, "parent.nvdl", script)
    with pytest.raises(CapabilityUnavailable) as caught:
        nvdl.compile(str(parent))
    assert caught.value.code == "nvdl-option-unsupported"
    assert caught.value.capabilities == ("https://example.test/required",)
    assert caught.value.remediation is not None


def test_nested_optional_option_warns_but_runs(tmp_path):
    write(tmp_path, "schema.xsd", XSD_ROOT_ITEM)
    write(tmp_path, "child.nvdl", CHILD_ELEMENT_SCRIPT)
    script = PARENT_ELEMENT_SCRIPT.replace(
        '<validate schema="child.nvdl" useMode="m"/>',
        '<validate schema="child.nvdl" useMode="m">'
        '<option name="https://example.test/optional"/></validate>',
    )
    parent = write(tmp_path, "parent.nvdl", script)
    program = nvdl.compile(str(parent))
    assert [diagnostic.code for diagnostic in program.diagnostics] == ["nvdl-option-ignored"]
    document = pipeline_document("<root><item>x</item></root>")
    result = Pipeline().run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID
    assert result.report.issues == ()


def test_nested_malformed_child_script_is_script_error(tmp_path):
    write(tmp_path, "child.nvdl", f'<rules xmlns="{NVDL_NS}"><bogus/></rules>')
    parent = write(tmp_path, "parent.nvdl", PARENT_ELEMENT_SCRIPT)
    with pytest.raises(NvdlScriptError) as caught:
        nvdl.compile(str(parent))
    assert "bogus" in str(caught.value)


# -- per-program schema closure ------------------------------------------------------------


UNRELATED_XSD = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="outer"><xs:complexType>'
    "<xs:sequence/></xs:complexType></xs:element></xs:schema>"
)

CLOSURE_CHILD_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
    '<anyNamespace match="elements"><validate schema="child.xsd" useMode="c"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

# The start mode's unrelated validate loads before the nested child in
# program-compilation (mode) order, so a loader-global snapshot taken at
# child construction would wrongly include unrelated.xsd in the child.
CLOSURE_PARENT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m">'
    '<trigger ns="" nameList="inner"/>'
    '<mode name="m">'
    '<anyNamespace match="elements"><validate schema="unrelated.xsd" useMode="inner"/>'
    "</anyNamespace>"
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode>"
    '<mode name="inner">'
    '<anyNamespace match="elements"><validate schema="child.nvdl" useMode="inner"/>'
    "</anyNamespace>"
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)


def _closure_tree(tmp_path: Path) -> tuple[Path, Path, bytes]:
    write(tmp_path, "unrelated.xsd", UNRELATED_XSD)
    child_xsd = XSD_ROOT_ITEM.encode()
    write(tmp_path, "child.xsd", XSD_ROOT_ITEM)
    child_path = write(tmp_path, "child.nvdl", CLOSURE_CHILD_SCRIPT)
    parent_path = write(tmp_path, "parent.nvdl", CLOSURE_PARENT_SCRIPT)
    return parent_path, child_path, child_xsd


def _basenames(closure) -> list[str]:
    return [Path(identity.location).name for identity in closure]


def test_child_schema_closure_excludes_unrelated_earlier_loads(tmp_path):
    parent_path, child_path, child_xsd = _closure_tree(tmp_path)
    program = nvdl.compile(str(parent_path))
    assert _basenames(program.schema_closure) == [
        "unrelated.xsd",
        "child.xsd",
        "child.nvdl",
    ]

    child_entry = program._compiled["inner/rule1/validate-1"]
    child_program = child_entry.native
    assert isinstance(child_program, NvdlProgram)
    assert _basenames(child_program.schema_closure) == ["child.xsd"]
    assert child_program.schema_closure[0].digest == sha256(child_xsd).hexdigest()
    # The active parent is provenance on the child identity, not a closure entry.
    assert [Path(parent.location).name for parent in child_program.schema_closure[0].parents] == [
        "child.nvdl"
    ]

    # Repeat through the same loader: the child load is a cache hit and must
    # return the identical program with the identical closure.
    loader = program._loader
    again_entry = loader.load(SchemaReference(uri=str(child_path)))
    assert again_entry is child_entry
    assert again_entry.native is child_program
    assert isinstance(again_entry.native, NvdlProgram)
    assert again_entry.native.schema_closure == child_program.schema_closure

    # Rebuilding the parent from its simple script also hits every cache
    # entry; identities and closures are unchanged.
    rebuilt = NvdlProgram._from_simple(
        program._simple,
        loader=loader,
        limits=program._limits,
    )
    assert rebuilt.schema_closure == program.schema_closure
    assert rebuilt.identity == program.identity
    assert rebuilt._compiled["inner/rule1/validate-1"].native is child_program


def test_nested_parent_program_closure_excludes_active_ancestors(tmp_path):
    parent_path, _child_path, _child_xsd = _closure_tree(tmp_path)
    loader = NvdlSchemaLoader()
    parent_entry = loader.load(SchemaReference(uri=str(parent_path)))
    parent_program = parent_entry.native
    assert isinstance(parent_program, NvdlProgram)
    assert _basenames(parent_program.schema_closure) == [
        "unrelated.xsd",
        "child.xsd",
        "child.nvdl",
    ]
    child_program = parent_program._compiled["inner/rule1/validate-1"].native
    assert isinstance(child_program, NvdlProgram)
    assert _basenames(child_program.schema_closure) == ["child.xsd"]
    assert "parent.nvdl" not in _basenames(child_program.schema_closure)
    assert [Path(parent.location).name for parent in child_program.schema_closure[0].parents] == [
        "parent.nvdl",
        "child.nvdl",
    ]

    again_entry = loader.load(SchemaReference(uri=str(parent_path)))
    assert again_entry is parent_entry
    assert again_entry.native is parent_program
    assert isinstance(again_entry.native, NvdlProgram)
    assert again_entry.native.schema_closure == parent_program.schema_closure


# -- sequential reuse of one compiled schema --------------------------------------------


SHARED_XSD = (
    f'<xs:schema xmlns:xs="{XSD_NS}">'
    '<xs:element name="outer"><xs:complexType><xs:sequence/></xs:complexType></xs:element>'
    '<xs:element name="inner" type="xs:string"/>'
    "</xs:schema>"
)

SHARED_CHILD_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
    '<anyNamespace match="elements"><validate schema="shared.xsd" useMode="c"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

SHARED_PARENT_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m">'
    '<trigger ns="" nameList="inner"/>'
    '<mode name="m">'
    '<anyNamespace match="elements"><validate schema="child.nvdl" useMode="inner"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode>"
    '<mode name="inner">'
    '<anyNamespace match="elements"><validate schema="shared.xsd" useMode="inner"/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)


def test_shared_compiled_schema_reused_sequentially_with_depth_one(tmp_path):
    write(tmp_path, "shared.xsd", SHARED_XSD)
    write(tmp_path, "child.nvdl", SHARED_CHILD_SCRIPT)
    parent = write(tmp_path, "parent.nvdl", SHARED_PARENT_SCRIPT)
    counter = DepthCounter()
    registry = CandidateAdapterRegistry(
        [
            PredefinedSchemaAdapter(),
            CountingXsdAdapter(counter),
            RelaxNgCandidateAdapter(),
            SchematronCandidateAdapter(),
            CountingNestedAdapter(counter),
        ]
    )
    program = nvdl.compile(str(parent), adapters=registry)
    assert counter.validate_calls == 0
    assert len(counter.compile_calls) == 1
    xsd_identities = {
        (identity.location, identity.digest, identity.language)
        for identity in program.schema_closure
        if identity.language == "xsd"
    }
    assert len(xsd_identities) == 1

    document = pipeline_document("<outer><inner>text</inner></outer>")
    dispatch = program.dispatch(document)
    assert [candidate.root.local_name for candidate in dispatch.candidates] == ["outer", "inner"]
    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is Validity.VALID
    assert counter.validate_calls == 2
    assert counter.maximum == 1
    assert counter.active == 0
    assert counter.nested_entry_depths == [0]
    outer_node = f"nvdl/{dispatch.candidates[0].candidate_id}"
    native = result.native_reports[outer_node][0]
    assert type(native) is PipelineResult
    assert native.validity is Validity.VALID


def test_nested_operational_failure_unwraps_child_cause(tmp_path):
    parent = element_tree(tmp_path)
    registry = CandidateAdapterRegistry(
        [
            PredefinedSchemaAdapter(),
            FailingXsdAdapter(),
            RelaxNgCandidateAdapter(),
            SchematronCandidateAdapter(),
            NestedNvdlCandidateAdapter(),
        ]
    )
    program = nvdl.compile(str(parent), adapters=registry)
    document = pipeline_document("<root><item>x</item></root>")
    with pytest.raises(PipelineExecutionError) as caught:
        Pipeline().run(program.compile_plan(document), document)
    assert type(caught.value.cause) is RuntimeError
    assert str(caught.value.cause) == "xsd validate boom"
    node_id = caught.value.action_id
    assert caught.value.partial_result.actions[node_id].status.value == "failed"
    assert caught.value.partial_result.actions[node_id].cause is caught.value.cause


# -- nested adapter unit branches ---------------------------------------------------------


def test_nested_adapter_unit_operational_branches(tmp_path):
    loader = NvdlSchemaLoader()
    xsd_entry = loader.load(
        SchemaReference(
            text=XSD_ROOT_ITEM,
            schema_type="application/xml",
        )
    )
    adapter = NestedNvdlCandidateAdapter()
    with pytest.raises(CapabilityUnavailable):
        adapter.compile(xsd_entry.schema, SchemaContext(loader=loader))
    with pytest.raises(CapabilityUnavailable):
        adapter.rewrite_attributes(xsd_entry.schema)

    parent = element_tree(tmp_path)
    program = nvdl.compile(str(parent))
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    candidate = dispatch.candidates[0]
    nested_entry = program._compiled[candidate.action_id]
    assert adapter.rewrite_attributes(nested_entry.schema) is nested_entry.schema

    with pytest.raises(AdapterExecutionError) as caught:
        adapter.compile(nested_entry.schema, SchemaContext())
    assert caught.value.reason == "shape"

    wrong_language = replace(nested_entry, language="xsd")
    with pytest.raises(AdapterExecutionError) as caught:
        adapter.validate(
            candidate,
            CandidateContext(compiled=wrong_language, original_document=document),
        )
    assert caught.value.reason == "view"

    no_native = replace(nested_entry, native=None)
    with pytest.raises(AdapterExecutionError) as caught:
        adapter.validate(
            candidate, CandidateContext(compiled=no_native, original_document=document)
        )
    assert caught.value.reason == "view"

    with pytest.raises(AdapterExecutionError) as caught:
        adapter.validate(candidate, CandidateContext(compiled=nested_entry))
    assert caught.value.reason == "provenance"


def test_nested_no_duties_child_is_valid_with_empty_report(tmp_path):
    attach_child = (
        f'<rules xmlns="{NVDL_NS}" startMode="c"><mode name="c">'
        '<anyNamespace match="elements"><attach/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    write(tmp_path, "child.nvdl", attach_child)
    parent = write(
        tmp_path,
        "parent.nvdl",
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        '<anyNamespace match="elements"><validate schema="child.nvdl" useMode="m"/></anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>",
    )
    program = nvdl.compile(str(parent))
    document = pipeline_document("<root><item>x</item></root>")
    dispatch = program.dispatch(document)
    result = Pipeline().run(program.compile_plan(document, dispatch=dispatch), document)
    assert result.validity is Validity.VALID
    assert result.report.issues == ()
    native = result.native_reports[f"nvdl/{dispatch.candidates[0].candidate_id}"][0]
    assert type(native) is PipelineResult
    assert native.validity is Validity.VALID
    assert set(native.actions) == {"nvdl/no-duties"}


def test_candidate_tree_root_kinds_are_as_expected(tmp_path):
    # A document whose tree has text exercises marker branches in helpers that
    # walk candidate trees; the nested result remains the authoritative check.
    parent = element_tree(tmp_path)
    program = nvdl.compile(str(parent))
    document = pipeline_document("<root><item>x</item></root>")
    assert document.tree.kind is NodeKind.DOCUMENT
    result = Pipeline().run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID
