"""The built-in XSLT provider is a core catalog record."""

from typing import get_type_hints

import pyxsd.catalog as catalog_api
from pyxsd.catalog import Catalog, PackageCatalogSource, ProviderRecord

CORE_XSLT_ID = "catalog:pyxsd/provider/xslt@1"
CORE_XSLT_ENTRY_POINT = "pyxsd.pipeline.xslt:XsltProvider"


def test_core_catalog_source_is_public_and_explicit():
    assert "core_catalog_source" in catalog_api.__all__
    factory = catalog_api.core_catalog_source
    assert get_type_hints(factory)["return"] is PackageCatalogSource
    source = factory()
    assert source.package.anchor == "pyxsd"
    assert source.recursive
    assert not Catalog.load(()).records
    (record,) = Catalog.load((source,)).records.values()
    assert isinstance(record, ProviderRecord)
    assert str(record.id) == CORE_XSLT_ID
    assert record.distribution == "pyxsd"
    assert record.entry_point == CORE_XSLT_ENTRY_POINT
    assert record.capabilities == ("transform.xslt",)
