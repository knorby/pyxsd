"""The public entry point delegates checked processing runs."""

import pytest

from pyxsd.pipeline import (
    FileDestination,
    Pipeline,
    PipelineExecutionError,
    PlanBuilder,
    XmlFileSink,
)
from pyxsd.resource_policy import ResourcePolicyError


class RefusingPolicy:
    def read(self, *args, **kwargs):
        raise ResourcePolicyError("resource refused")

    def parse(self, *args, **kwargs):
        pytest.fail("read must be attempted first")


class ReadOnlyPolicy:
    def read(self, *args, **kwargs):
        pytest.fail("constructor must not read")


def test_facade_exposes_only_builder_and_run():
    pipeline = Pipeline()
    assert {name for name in dir(pipeline) if not name.startswith("_")} == {"builder", "run"}
    first = pipeline.builder()
    assert type(first) is PlanBuilder
    assert pipeline.builder() is not first
    with pytest.raises(AttributeError):
        pipeline.extra = 1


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
