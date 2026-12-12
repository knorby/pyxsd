"""Pin the supported pipeline imports and their API reference."""

import ast
import inspect
import re
from importlib import import_module
from io import StringIO
from pathlib import Path
from typing import get_type_hints

import pytest

import pyxsd.pipeline as pipeline

PUBLIC_EXPORTS = {
    "ActionAdapterRegistry",
    "ActionResult",
    "ActionStatus",
    "AdapterContext",
    "AdapterExecutionError",
    "AdapterInput",
    "AssociationPlanCompiler",
    "BinaryFileSink",
    "BindNode",
    "BindingAdapter",
    "BindingView",
    "CallableTransform",
    "CapabilityFallbackNode",
    "CapabilityUnavailable",
    "Destination",
    "DestinationError",
    "DetectionEvidence",
    "DocumentProvenance",
    "ExecutableProviderAdapter",
    "FallbackAttempt",
    "FileDestination",
    "FormatCandidate",
    "FormatInspection",
    "FormatRef",
    "FormatRegistry",
    "FormatSelection",
    "GateNode",
    "GroupMode",
    "GroupNode",
    "ImportAdapter",
    "ImportNode",
    "ImportOutcome",
    "ImportedOccurrence",
    "Inspection",
    "JsonSchemaValidator",
    "JsonTextImporter",
    "Occurrence",
    "OccurrenceSet",
    "OutputArtifact",
    "Pipeline",
    "PipelineDocument",
    "PipelineExecutionError",
    "PipelineResource",
    "PipelineResult",
    "PlanBuilder",
    "PlanDefinitionError",
    "PolicyResourceFetcher",
    "ProcessingPlan",
    "ProfileCompiler",
    "RelaxNgBinding",
    "RelaxNgValidator",
    "Remediation",
    "ResourceBag",
    "ResourceBagLimits",
    "ResourceFormatError",
    "ResourceLimitError",
    "ResourceUriError",
    "RouteCandidate",
    "RoutePlanner",
    "RoutePlanningError",
    "RoutePreferences",
    "RouteSet",
    "RouteStep",
    "RunProvenance",
    "SchematronValidator",
    "SectionProvenance",
    "SelectNode",
    "SelectionError",
    "SinkAdapter",
    "SinkNode",
    "SinkReceipt",
    "SourceRef",
    "TransformAdapter",
    "TransformInput",
    "TransformNode",
    "ValidateNode",
    "ValidatedXdmView",
    "ValidationIssue",
    "ValidationLocation",
    "ValidationOutcome",
    "ValidationReport",
    "ValidatorAdapter",
    "Validity",
    "WeasyPrintProvider",
    "WeasyPrintTransform",
    "XPathSelector",
    "XmlFileSink",
    "XsdBinding",
    "XsdValidator",
    "XsltProvider",
}
PUBLIC_MODULES = (
    "pyxsd.pipeline",
    "pyxsd.pipeline.adapters",
    "pyxsd.pipeline.documents",
    "pyxsd.pipeline.errors",
    "pyxsd.pipeline.executor",
    "pyxsd.pipeline.facade",
    "pyxsd.pipeline.native",
    "pyxsd.pipeline.plans",
    "pyxsd.pipeline.resources",
    "pyxsd.pipeline.results",
    "pyxsd.pipeline.selectors",
    "pyxsd.pipeline.sinks",
    "pyxsd.pipeline.values",
)


def test_pipeline_root_exports_are_exact():
    assert set(pipeline.__all__) == PUBLIC_EXPORTS
    assert len(pipeline.__all__) == len(PUBLIC_EXPORTS)
    executor = import_module("pyxsd.pipeline.executor")
    assert inspect.isfunction(executor.execute_plan)
    assert "execute_plan" not in dir(pipeline)


def _assert_summary(member):
    docstring = inspect.cleandoc(member.__doc__ or "")
    assert docstring, member
    summary = docstring.splitlines()[0]
    # Qualified Python names can contain periods; sentence breaks include whitespace.
    assert summary.endswith(".") and not re.search(r"[.!?]\s", summary), member


@pytest.mark.parametrize("name", sorted(PUBLIC_EXPORTS))
def test_exported_class_or_function_has_summary_and_resolvable_type_hints(name):
    member = getattr(pipeline, name)
    assert inspect.isclass(member) or inspect.isfunction(member), name
    assert member.__module__.startswith("pyxsd.pipeline"), name
    _assert_summary(member)
    get_type_hints(member)


def test_supported_modules_are_registered_and_have_summaries():
    conf = Path(__file__).resolve().parents[2] / "docs" / "conf.py"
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
    assert set(PUBLIC_MODULES) <= ast.literal_eval(registered.args[0])
    for name in PUBLIC_MODULES:
        _assert_summary(import_module(name))


def _assert_rst_publishes(objects):
    from docutils.core import publish_doctree
    from docutils.nodes import literal, system_message
    from docutils.parsers.rst import roles

    # Docutils has no Sphinx Python domain. Parse role syntax with Docutils;
    # the strict Sphinx build checks that the actual references resolve.
    with pytest.MonkeyPatch.context() as patch:
        for role in ("attr", "class", "exc", "func", "meth", "mod"):
            patch.setitem(roles._roles, role, roles.GenericRole(role, literal))
        for obj in objects:
            warnings = StringIO()
            tree = publish_doctree(
                inspect.getdoc(obj),
                settings_overrides={
                    "warning_stream": warnings,
                    "report_level": 1,
                    "halt_level": 5,
                },
            )
            assert not list(tree.findall(system_message)), (obj, warnings.getvalue())


def test_export_docstrings_publish_as_rst():
    pytest.importorskip(
        "docutils", reason="docstrings are checked where the docs group is installed"
    )
    _assert_rst_publishes(getattr(pipeline, name) for name in sorted(PUBLIC_EXPORTS))


def test_module_docstrings_publish_as_rst():
    pytest.importorskip(
        "docutils", reason="docstrings are checked where the docs group is installed"
    )
    _assert_rst_publishes(import_module(name) for name in PUBLIC_MODULES)


def test_supported_namespaces_expose_no_future_stubs():
    forbidden = re.compile(r"catalog|nvdl|association|route|provider|cli|mcp", re.IGNORECASE)
    # Importing the implemented seam sets a submodule attribute on its package.
    # It is not an export from the pipeline facade.
    provider_module = import_module("pyxsd.pipeline.providers")
    assert pipeline.providers is provider_module
    routes_module = import_module("pyxsd.pipeline.routes")
    assert pipeline.routes is routes_module
    # The D6 route and provider seams are implemented, not future stubs.
    implemented_exports = {
        name
        for name in PUBLIC_EXPORTS
        if forbidden.search(name)
        and name
        in {
            "AssociationPlanCompiler",
            "ExecutableProviderAdapter",
            "PolicyResourceFetcher",
            "RouteCandidate",
            "RoutePlanner",
            "RoutePlanningError",
            "RoutePreferences",
            "RouteSet",
            "RouteStep",
            "WeasyPrintProvider",
            "XsltProvider",
        }
    }
    namespaces = [*map(import_module, PUBLIC_MODULES), pipeline.Pipeline]
    for namespace in namespaces:
        assert not {
            name
            for name in dir(namespace)
            if not name.startswith("_")
            and forbidden.search(name)
            and name not in implemented_exports
            and (namespace is not pipeline or name not in ("providers", "routes"))
            and (namespace is not pipeline.Pipeline or name not in ("routes", "run_route"))
        }
    assert not {
        name
        for name in PUBLIC_EXPORTS
        if forbidden.search(name) and name not in implemented_exports
    }
    assert {
        name
        for name, member in inspect.getmembers(pipeline.Pipeline, inspect.isfunction)
        if name == "__init__" or not name.startswith("_")
    } == {
        "__init__",
        "builder",
        "compile",
        "inspect",
        "routes",
        "run",
        "run_route",
        "run_transforms",
    }
