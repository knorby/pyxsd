"""Public D6 pipeline exports are exact and loading stays lazy."""

import subprocess
import sys
from textwrap import dedent

import pyxsd.pipeline as pipeline
from pyxsd.pipeline import (
    ActionAdapterRegistry,
    AssociationPlanCompiler,
    DetectionEvidence,
    ExecutableProviderAdapter,
    FormatCandidate,
    FormatInspection,
    FormatRegistry,
    FormatSelection,
    Inspection,
    PolicyResourceFetcher,
    ProfileCompiler,
    RouteCandidate,
    RoutePlanner,
    RoutePlanningError,
    RoutePreferences,
    RouteSet,
    RouteStep,
    WeasyPrintProvider,
    WeasyPrintTransform,
    XsltProvider,
)
from pyxsd.pipeline import actions as actions_module
from pyxsd.pipeline import formats as formats_module
from pyxsd.pipeline import providers as providers_module
from pyxsd.pipeline import routes as routes_module
from pyxsd.pipeline import weasyprint as weasyprint_module
from pyxsd.pipeline import xslt as xslt_module

D6_EXPORTS = {
    "ActionAdapterRegistry",
    "AssociationPlanCompiler",
    "DetectionEvidence",
    "ExecutableProviderAdapter",
    "FormatCandidate",
    "FormatInspection",
    "FormatRegistry",
    "FormatSelection",
    "Inspection",
    "PolicyResourceFetcher",
    "ProfileCompiler",
    "RouteCandidate",
    "RoutePlanner",
    "RoutePlanningError",
    "RoutePreferences",
    "RouteSet",
    "RouteStep",
    "WeasyPrintProvider",
    "WeasyPrintTransform",
    "XsltProvider",
}


def test_d6_exports_are_the_submodule_objects():
    pairs = (
        (DetectionEvidence, formats_module.DetectionEvidence),
        (FormatCandidate, formats_module.FormatCandidate),
        (FormatInspection, formats_module.FormatInspection),
        (FormatRegistry, formats_module.FormatRegistry),
        (FormatSelection, formats_module.FormatSelection),
        (Inspection, formats_module.Inspection),
        (ActionAdapterRegistry, actions_module.ActionAdapterRegistry),
        (AssociationPlanCompiler, actions_module.AssociationPlanCompiler),
        (ProfileCompiler, actions_module.ProfileCompiler),
        (ExecutableProviderAdapter, providers_module.ExecutableProviderAdapter),
        (PolicyResourceFetcher, providers_module.PolicyResourceFetcher),
        (RouteCandidate, routes_module.RouteCandidate),
        (RoutePlanner, routes_module.RoutePlanner),
        (RoutePlanningError, routes_module.RoutePlanningError),
        (RoutePreferences, routes_module.RoutePreferences),
        (RouteSet, routes_module.RouteSet),
        (RouteStep, routes_module.RouteStep),
        (XsltProvider, xslt_module.XsltProvider),
        (WeasyPrintProvider, weasyprint_module.WeasyPrintProvider),
        (WeasyPrintTransform, weasyprint_module.WeasyPrintTransform),
    )
    for exported, origin in pairs:
        assert exported is origin
    assert set(pipeline.__all__) >= D6_EXPORTS
    assert len(pipeline.__all__) == len(set(pipeline.__all__))


def test_pipeline_facade_operations_are_callable():
    facade = pipeline.Pipeline()
    for name in ("builder", "compile", "inspect", "routes", "run", "run_route", "run_transforms"):
        assert callable(getattr(facade, name))


def test_root_import_loads_no_execution_engines():
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent(
                """
                import sys
                import pyxsd.pipeline as pipeline
                assert "pyxsd.pipeline.facade" not in sys.modules
                facade = pipeline.Pipeline
                provider = pipeline.XsltProvider
                renderer = pipeline.WeasyPrintProvider
                assert facade is not None and provider is not None and renderer is not None
                assert "weasyprint" not in sys.modules
                assert "pyxsd.xslt" not in sys.modules
                """
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
