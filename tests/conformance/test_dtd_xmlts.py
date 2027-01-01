"""Run the pinned XML 1.0 Fifth Edition cases when locally available."""

import pytest
from tests.xmlts import support

from pyxsd.dtd.schema import DTDSchema


@pytest.mark.skipif(not (support.ROOT / "xmlconf.xml").exists(), reason="optional XMLTS corpus")
def test_selected_grammar():
    schema = DTDSchema.compile(support.ROOT / "sun/valid/sa.dtd")
    assert schema.parse(support.ROOT / "sun/valid/not-sa02.xml").is_valid


@pytest.mark.parametrize("case", support.cases(), ids=lambda case: getattr(case, "id", None))
def test_xmlts(case):
    actual, details = support.assess(case)
    assert actual == case.expected, f"{case.id}: {case.expected} != {actual}: {details}"
