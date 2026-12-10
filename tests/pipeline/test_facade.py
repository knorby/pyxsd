"""The public entry point delegates checked processing runs."""

import io

import pytest

from pyxsd.pipeline import (
    FileDestination,
    Pipeline,
    PipelineExecutionError,
    PipelineResult,
    PlanBuilder,
    PlanDefinitionError,
    ProcessingPlan,
    XmlFileSink,
)
from pyxsd.resource_policy import ResourcePolicyError

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
ATTACH_ONLY_SCRIPT = (
    f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
    '<anyNamespace match="elements"><attach/></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)


class RefusingPolicy:
    def read(self, *args, **kwargs):
        raise ResourcePolicyError("resource refused")

    def parse(self, *args, **kwargs):
        pytest.fail("read must be attempted first")


class ReadOnlyPolicy:
    def read(self, *args, **kwargs):
        pytest.fail("constructor must not read")


def test_facade_exposes_only_builder_compile_and_run():
    pipeline = Pipeline()
    assert {name for name in dir(pipeline) if not name.startswith("_")} == {
        "builder",
        "compile",
        "run",
    }
    first = pipeline.builder()
    assert type(first) is PlanBuilder
    assert pipeline.builder() is not first
    with pytest.raises(AttributeError):
        pipeline.extra = 1


def _nvdl_program():
    from pyxsd.nvdl import compile as nvdl_compile

    return nvdl_compile(io.BytesIO(ATTACH_ONLY_SCRIPT.encode()))


def test_compile_nvdl_program_delegates_to_compile_plan(source_document):
    program = _nvdl_program()
    pipeline = Pipeline()
    plan = pipeline.compile(program, document=source_document)
    assert type(plan) is ProcessingPlan
    assert plan.terminal == "nvdl/no-duties"
    dispatch = program.dispatch(source_document)
    dispatched = pipeline.compile(program, document=source_document, dispatch=dispatch)
    assert dispatched.identity == plan.identity
    result = pipeline.run(dispatched, source_document)
    assert type(result) is PipelineResult
    assert result.original_document is source_document
    assert result.final_document is source_document


def test_compile_nvdl_program_without_document_is_definition_error():
    with pytest.raises(PlanDefinitionError, match="document"):
        Pipeline().compile(_nvdl_program())


def test_compile_nvdl_program_rejects_unknown_options(source_document):
    with pytest.raises(TypeError, match="bogus"):
        Pipeline().compile(_nvdl_program(), document=source_document, bogus=1)


def test_compile_processing_plan_returns_it_unchanged(source_document):
    pipeline = Pipeline()
    plan = pipeline.compile(_nvdl_program(), document=source_document)
    assert pipeline.compile(plan) is plan
    with pytest.raises(TypeError, match="document"):
        pipeline.compile(plan, document=source_document)
    with pytest.raises(TypeError, match="bogus"):
        pipeline.compile(plan, bogus=1)


def test_compile_builder_requires_terminal(xsd, source_document):
    from pyxsd.pipeline import XsdValidator

    builder = Pipeline().builder().validate("check", source="input", using=XsdValidator(xsd))
    with pytest.raises(PlanDefinitionError, match="terminal"):
        Pipeline().compile(builder)
    plan = Pipeline().compile(builder, terminal="check")
    assert type(plan) is ProcessingPlan
    assert plan.terminal == "check"
    with pytest.raises(TypeError, match="document"):
        Pipeline().compile(builder, document=source_document, terminal="check")
    with pytest.raises(TypeError, match="bogus"):
        Pipeline().compile(builder, terminal="check", bogus=1)


def test_compile_rejects_unsupported_sources():
    with pytest.raises(TypeError, match="unsupported"):
        Pipeline().compile(object())
    with pytest.raises(TypeError, match="unsupported"):
        Pipeline().compile("catalog:demo/profile")


def test_facade_checks_keyword_only_structural_policy():
    with pytest.raises(TypeError):
        Pipeline(RefusingPolicy())
    with pytest.raises(TypeError, match="read"):
        Pipeline(resource_policy=object())
    with pytest.raises(TypeError, match="parse"):
        Pipeline(resource_policy=ReadOnlyPolicy())


def test_facade_forwards_destinations(tmp_path, source_document):
    pipeline = Pipeline()
    plan = pipeline.builder().sink("save", source="input", using=XmlFileSink(), destination="out")
    path = tmp_path / "invoice.xml"
    result = pipeline.run(
        plan.build("save"), source_document, destinations={"out": FileDestination(path)}
    )
    assert b"<amount>2</amount>" in path.read_bytes()
    assert result.outputs["save"].receipt.path == str(path)


def test_facade_passes_policy_to_real_adapter(source_document, tmp_path):
    from pyxsd.pipeline import SchematronValidator
    from pyxsd.schematron import SchematronSchema
    from pyxsd.schematron.errors import SchematronEvaluationError
    from pyxsd.xdm.nodes import XdmDocument

    pipeline = Pipeline(resource_policy=RefusingPolicy())
    primary = tmp_path / "primary.xml"
    primary.write_text("<invoice><amount>primary</amount></invoice>", encoding="utf-8")
    document = source_document.replace_xdm((XdmDocument.parse(primary),), action_id="load")
    schema = SchematronSchema.compile(
        b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron" queryBinding="xslt2">
          <pattern documents="'subordinate.xml'">
            <rule context="amount"><assert test="false()"/></rule>
          </pattern>
        </schema>"""
    )
    plan = pipeline.builder().validate("rules", source="input", using=SchematronValidator(schema))
    with pytest.raises(PipelineExecutionError, match="resource refused") as caught:
        pipeline.run(plan.build("rules"), document)
    assert isinstance(caught.value.cause, SchematronEvaluationError)
    assert type(caught.value.cause.__cause__) is ResourcePolicyError
