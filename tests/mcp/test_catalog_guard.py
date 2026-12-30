"""Provider trust at the MCP boundary."""

from dataclasses import replace

import pytest
from tests.catalog.test_distribution import (
    BASE_SOURCE_ID,
    PROVIDER_ID,
    discover_base_and_external,
    drop_packages,
)

pytest.importorskip("pydantic")

from pyxsd.catalog import Catalog, FileCatalogSource
from pyxsd.mcp.catalog_guard import is_installed_provider_record


def test_installed_provider_record_requires_logical_source_identity(monkeypatch, tmp_path):
    try:
        installed = discover_base_and_external(monkeypatch, tmp_path).get(PROVIDER_ID)
    finally:
        drop_packages("base_catalog", "acme_catalog")

    assert installed.provenance.source_id == BASE_SOURCE_ID
    assert is_installed_provider_record(installed)
    forged = replace(
        installed,
        provenance=replace(
            installed.provenance, source_id="installed:forged-catalog:forged:base/schema"
        ),
    )
    assert not is_installed_provider_record(forged)


def test_workspace_provider_record_is_not_trusted(tmp_path):
    local = tmp_path / "local-provider.toml"
    local.write_text(
        """\
catalog_version = 1
manifest_id = "local/provider"
namespace = "pyxsd-catalog"
manifest_revision = "1"

[providers.example]
revision = "1"
kind = "python"
distribution = "local"
entry_point = "local:provider"
capabilities = ["render"]
""",
        encoding="utf-8",
    )
    workspace = Catalog.load([FileCatalogSource(local)])
    assert not is_installed_provider_record(workspace.get(PROVIDER_ID))
