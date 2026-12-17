"""Installed-package contract: discovery, entry points, extras, probes.

Renderer absence is proven in a clean subprocess (this suite's own process
imports the renderers for the formula proof). Renderer absence for the
probe checks is simulated with an import blocker, which exercises the
same unavailable-probe path a missing extra takes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

from pyxsd.catalog import Catalog

NS = "catalog:pyxsd.official"
PROVIDER_ENTRY_POINTS = {
    "html5lib": "pyxsd_catalog.adapters.html5lib:provider",
    "pandoc": "pyxsd_catalog.adapters.pandoc:provider",
    "xhtml-resources": "pyxsd_catalog.adapters.xhtml:provider",
    "weasyprint": "pyxsd_catalog.adapters.weasyprint:provider",
    "xrechnung-reportlab": "pyxsd_catalog.adapters.xrechnung_reportlab:provider",
}


def _run(script: str) -> dict:
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=os.getcwd(),
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_entry_points_and_distribution_metadata():
    import importlib.metadata as metadata

    points = {
        point.name: point.value
        for point in metadata.entry_points(group="pyxsd.providers")
        if point.dist is not None and point.dist.name == "pyxsd-catalog"
    }
    assert points == PROVIDER_ENTRY_POINTS

    distribution = metadata.distribution("pyxsd-catalog")
    assert distribution.metadata["Name"] == "pyxsd-catalog"
    extras = distribution.metadata.get_all("Provides-Extra") or []
    assert set(extras) == {"reportlab", "weasyprint", "xrechnung", "html5lib"}
    assert "html5lib" in extras
    requires = distribution.requires or []
    # Every requirement is behind an extra marker: the base is dependency-free.
    assert requires, "expected extra-gated requirements"
    assert all("extra ==" in requirement for requirement in requires)


def test_discover_loads_official_records_and_sentinel():
    catalog = Catalog.discover()
    record_ids = {str(record_id) for record_id in catalog.records}
    assert f"{NS}/formula/xrechnung-invoice-pdf@1" in record_ids
    assert f"{NS}/profile/xrechnung-invoice@1" in record_ids
    assert f"{NS}/format/html@1" in record_ids
    assert f"{NS}/requirement/html5lib-python@1" in record_ids
    assert f"{NS}/format/pandoc-ast@1" in record_ids
    assert f"{NS}/requirement/pandoc@1" in record_ids
    assert f"{NS}/schema/musicxml-4.0@1" in record_ids
    assert f"{NS}/schema/musicxml-container-4.0@1" in record_ids
    assert f"{NS}/schema/citygml-2.0@1" in record_ids
    assert f"{NS}/schema/opendrive-1.4@1" in record_ids
    assert f"{NS}/schema/opendrive-1.5@1" in record_ids
    assert f"{NS}/schema/opendrive-1.7@1" in record_ids
    assert f"{NS}/format/citygml@1" in record_ids
    assert f"{NS}/format/opendrive@1" in record_ids
    assert f"{NS}/format/musicxml@1" in record_ids
    assert f"{NS}/format/mxl@1" in record_ids
    assert f"{NS}/resource/citygml-oasis-catalog@1" in record_ids
    assert f"{NS}/resource/musicxml-oasis-catalog@1" in record_ids
    for name in PROVIDER_ENTRY_POINTS:
        assert any(
            str(record_id).startswith(f"{NS}/provider/{name}@") for record_id in record_ids
        ), name
    sentinel = catalog.get(f"{NS}/provider/xslt@builtin-1")
    assert sentinel.entry_point == "pyxsd.pipeline.xslt:XsltProvider"


def test_base_import_loads_no_renderer_and_probes_available():
    payload = _run(
        """
        import json
        import sys

        import pyxsd_catalog
        from pyxsd.catalog import Catalog
        from pyxsd.providers import ProviderRegistry

        before = (
            "reportlab" in sys.modules,
            "weasyprint" in sys.modules,
            "html5lib" in sys.modules,
        )
        catalog = Catalog.discover()
        registry = ProviderRegistry(catalog=catalog)
        probes = {}
        for provider_id in (
            "catalog:pyxsd.official/provider/html5lib@adapter-1",
            "catalog:pyxsd.official/provider/weasyprint@adapter-1",
            "catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1",
        ):
            probe = registry.probe(provider_id)
            probes[provider_id] = {
                "available": probe.available,
                "capabilities": sorted(probe.capabilities),
            }
        print(json.dumps({"before": before, "probes": probes}))
        """
    )
    assert payload["before"] == [False, False, False]
    html5lib = payload["probes"]["catalog:pyxsd.official/provider/html5lib@adapter-1"]
    weasy = payload["probes"]["catalog:pyxsd.official/provider/weasyprint@adapter-1"]
    reportlab = payload["probes"]["catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1"]
    assert html5lib["available"] is True and "parse.html5.xdm" in html5lib["capabilities"]
    assert weasy["available"] is True and "render.xhtml.pdf" in weasy["capabilities"]
    assert reportlab["available"] is True and "render.xrechnung.pdf" in reportlab["capabilities"]


def test_probes_unavailable_with_remediation_when_renderers_blocked():
    payload = _run(
        """
        import json
        import sys

        class _Blocker:
            def find_spec(self, fullname, path=None, target=None):
                if fullname.split(".")[0] in {"reportlab", "weasyprint", "html5lib"}:
                    raise ImportError(f"blocked: {fullname}")
                return None

        sys.meta_path.insert(0, _Blocker())
        from pyxsd.catalog import Catalog
        from pyxsd.providers import ProviderRegistry

        catalog = Catalog.discover()
        registry = ProviderRegistry(catalog=catalog)
        probes = {}
        for provider_id in (
            "catalog:pyxsd.official/provider/html5lib@adapter-1",
            "catalog:pyxsd.official/provider/weasyprint@adapter-1",
            "catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1",
        ):
            probe = registry.probe(provider_id)
            probes[provider_id] = {
                "available": probe.available,
                "remediation": probe.remediation.summary if probe.remediation else None,
            }
        print(json.dumps(probes))
        """
    )
    html5lib = payload["catalog:pyxsd.official/provider/html5lib@adapter-1"]
    weasy = payload["catalog:pyxsd.official/provider/weasyprint@adapter-1"]
    reportlab = payload["catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1"]
    assert html5lib["available"] is False
    assert "pyxsd-catalog[html5lib]" in html5lib["remediation"]
    assert weasy["available"] is False
    assert "WeasyPrint" in weasy["remediation"]
    assert reportlab["available"] is False
    assert "pyxsd-catalog[reportlab]" in reportlab["remediation"]


def test_package_import_does_not_load_optional_adapters():
    payload = _run(
        """
        import json
        import sys

        import pyxsd_catalog
        import pyxsd_catalog.adapters

        loaded = sorted(
            name
            for name in sys.modules
            if name.startswith("pyxsd_catalog.adapters.")
            or name.split(".")[0] in {"reportlab", "weasyprint", "html5lib"}
        )
        print(json.dumps({"loaded": loaded}))
        """
    )
    assert payload["loaded"] == []


def test_installed_html5lib_adapter_parses_html():
    from pyxsd_catalog.adapters.html5lib import HtmlImportAdapter

    from pyxsd.pipeline import AdapterContext, DocumentProvenance, Occurrence, SourceRef
    from pyxsd.xdm import as_xdm

    (item,) = as_xdm("<!DOCTYPE html><p>Installed <b>HTML<i>broken</b>")
    occurrence = Occurrence(
        item, "select", DocumentProvenance(SourceRef("page.html")), 0, None, None
    )
    result = HtmlImportAdapter().import_occurrence(occurrence, AdapterContext("import"))
    assert result.document.format.media_type == "text/html"
    assert result.document.tree.root_element.name == "{http://www.w3.org/1999/xhtml}html"
    assert "Installed" in result.document.tree.string_value
    assert result.native.encoding == "utf-8"
    assert result.native.issues
    assert result.native.parser_version
