"""The expired date corpus case uses a deterministic clock in isolation."""

from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import PurePosixPath

import pytest
from tests.xslt import suite
from tests.xslt.model import Environment, InitialTemplate, Invocation, Stylesheet
from tests.xslt.model import TestCase as CatalogCase
from tests.xslt.support import stylesheet

from pyxsd.xslt.runtime import transformation


@pytest.mark.parametrize("profile_name", ["xslt20", "xslt30"])
def test_expired_date_case_gets_a_clock_without_affecting_other_cases(
    tmp_path, monkeypatch, profile_name
):
    profile = suite.SUITE_PROFILES[profile_name]
    (tmp_path / "date.xsl").write_bytes(
        stylesheet(
            '<xsl:template name="main"><out><xsl:value-of select="'
            "xs:dateTime('2026-12-23T13:13:00') le current-dateTime()"
            '"/></out></xsl:template>',
            version=profile.processor.language,
        )
    )
    clock = partial(
        transformation.ExpressionEnvironment,
        current_datetime=datetime(2026, 12, 29, tzinfo=UTC),
    )
    monkeypatch.setattr(transformation, "ExpressionEnvironment", clock)
    expired = CatalogCase(
        name="date/date-018",
        local_name="date-018",
        test_set="date",
        description="",
        source=PurePosixPath("date/date-018.xml"),
        environment=Environment(),
        invocation=Invocation(
            stylesheets=(Stylesheet(role="principal", path=PurePosixPath("date.xsl")),),
            initial_template=InitialTemplate(name="main"),
        ),
        result_xml="<result><assert-xml>&lt;out&gt;false&lt;/out&gt;</assert-xml></result>",
        document_root=tmp_path,
    )
    unrelated = replace(
        expired,
        name="other/date-018",
        test_set="other",
        result_xml=expired.result_xml.replace("false", "true"),
    )

    results = suite.run_suite((unrelated, expired, unrelated), profile)

    assert [result.outcome.value for result in results] == ["pass", "pass", "pass"], results
