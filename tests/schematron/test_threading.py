"""One compiled Schematron schema validates distinct documents concurrently.

The compiled host and every compiled query are immutable and shared, while a
validation owns its session, variables, key indexes, documents, and budget.
Workers release together on a barrier; a failing worker aborts it so peers do
not hang.  Each report must describe only its own document: outcomes, message
values from ``current()``, and ``key()`` lookups never cross documents.
"""

from __future__ import annotations

from threading import Barrier

from tests.xslt.support import run_workers

from pyxsd.schematron import compile as compile_schematron
from pyxsd.xdm.nodes import XdmDocument

NS = "http://purl.oclc.org/dsdl/schematron"
XSLT = "http://www.w3.org/1999/XSL/Transform"

SCHEMA = (
    f"""<schema xmlns="{NS}" xmlns:xsl="{XSLT}" queryBinding="xslt2">
  <xsl:key name="byCode" match="item" use="@code"/>
  <pattern id="p">
    <let name="wanted" value="/root/@wanted"/>
    <rule context="/root/item">
      <assert id="match" test="@code = $wanted">not the wanted code</assert>
      <assert id="keyed" test="key('byCode', @code)[1] is current()">key crossed documents</assert>
      <report id="seen" test="true()"><value-of select="current()/@code"/></report>
    </rule>
  </pattern>
</schema>"""
).encode()

WORKERS = 8
ROUNDS = 3


def _document(index: int) -> tuple[XdmDocument, str, str]:
    wanted = f"code-{index}"
    other = f"other-{index}"
    uri = f"urn:instance:{index}"
    document = XdmDocument.parse(
        f'<root wanted="{wanted}"><item code="{wanted}"/><item code="{other}"/></root>'.encode(),
        document_uri=uri,
    )
    return document, wanted, other


def test_one_schema_validates_documents_concurrently() -> None:
    schema = compile_schematron(SCHEMA)

    for _ in range(ROUNDS):
        barrier = Barrier(WORKERS, timeout=60)

        def work(index: int, _barrier: Barrier = barrier) -> tuple[str, str, str, list[str]]:
            document, wanted, other = _document(index)
            _barrier.wait()
            report = schema.validate(document)
            # A second validation in the same worker proves each call opens
            # fresh state rather than reusing the first validation's session.
            again = schema.validate(document)
            failed = [outcome for outcome in report.outcomes if outcome.kind == "failed_assert"]
            messages = [
                outcome.message.text
                for outcome in report.outcomes
                if outcome.kind == "successful_report" and outcome.message is not None
            ]
            assert [outcome.check_id for outcome in failed] == ["match"]
            assert failed[0].context is document.root_element.children[1]
            assert failed[0].document_uri == f"urn:instance:{index}"
            assert all(
                outcome.document_uri == f"urn:instance:{index}" for outcome in report.outcomes
            )
            assert [(outcome.kind, outcome.check_id) for outcome in again.outcomes] == [
                (outcome.kind, outcome.check_id) for outcome in report.outcomes
            ]
            return wanted, other, f"urn:instance:{index}", messages

        results = run_workers(barrier, work)

        for index, (wanted, other, uri, messages) in enumerate(results):
            assert uri == f"urn:instance:{index}"
            assert sorted(messages) == sorted([wanted, other])
            assert all(message in {wanted, other} for message in messages)


PARAMETER_SCHEMA = (
    f"""<schema xmlns="{NS}" xmlns:xsl="{XSLT}" queryBinding="xslt2">
  <param name="wanted" value="'default'"/>
  <pattern id="p">
    <let name="n" value="string-length($wanted)" as="xs:integer"/>
    <rule context="/root">
      <assert id="match" test="@value = $wanted">not the wanted value</assert>
      <report id="seen" test="true()"><value-of select="concat($wanted, ':', $n)"/></report>
    </rule>
  </pattern>
</schema>"""
).encode()


def test_schema_parameters_are_isolated_per_validation() -> None:
    schema = compile_schematron(PARAMETER_SCHEMA)

    for _ in range(ROUNDS):
        barrier = Barrier(WORKERS, timeout=60)

        def work(index: int, _barrier: Barrier = barrier) -> tuple[str, str]:
            wanted = f"value-{index}"
            document = XdmDocument.parse(
                f'<root value="{wanted}"/>'.encode(), document_uri=f"urn:parameter:{index}"
            )
            _barrier.wait()
            report = schema.validate(document, parameters={"wanted": wanted})
            default = schema.validate(document)
            assert report.is_valid is True
            assert report.outcomes[0].message is not None
            assert report.outcomes[0].message.text == f"{wanted}:{len(wanted)}"
            assert default.is_valid is False
            return report.outcomes[0].message.text, document.document_uri or ""

        results = run_workers(barrier, work)

        for index, (message, uri) in enumerate(results):
            wanted = f"value-{index}"
            assert message == f"{wanted}:{len(wanted)}"
            assert uri == f"urn:parameter:{index}"


DYNAMIC_PHASE_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <phase id="a" when="/root/@kind = 'a'" from="/root/a"><active pattern="pa"/></phase>
  <phase id="b" when="/root/@kind = 'b'" from="/root/b"><active pattern="pb"/></phase>
  <pattern id="pa">
    <rule context="a">
      <report id="ra" test="true()"><value-of select="string(.)"/></report>
    </rule>
  </pattern>
  <pattern id="pb">
    <rule context="b">
      <report id="rb" test="true()"><value-of select="string(.)"/></report>
    </rule>
  </pattern>
</schema>"""
).encode()


def test_dynamic_phase_and_root_selection_are_isolated_per_validation() -> None:
    schema = compile_schematron(DYNAMIC_PHASE_SCHEMA)

    for _ in range(ROUNDS):
        barrier = Barrier(WORKERS, timeout=60)

        def work(index: int, _barrier: Barrier = barrier) -> tuple[str, str, str]:
            kind = "a" if index % 2 == 0 else "b"
            value = f"{kind}-{index}"
            document = XdmDocument.parse(
                f'<root kind="{kind}"><a>{value}</a><b>{value}</b></root>'.encode(),
                document_uri=f"urn:dynamic-phase:{index}",
            )
            _barrier.wait()
            report = schema.validate(document, phase="#ANY")
            again = schema.validate(document, phase="#ANY")
            for current in (report, again):
                assert [outcome.check_id for outcome in current.outcomes] == [f"r{kind}"]
                assert current.outcomes[0].message is not None
                assert current.outcomes[0].message.text == value
                active = current.active_patterns
                assert [pattern.pattern_id for pattern in active] == [f"p{kind}"]
                assert active[0].roots is not None
                assert len(active[0].roots) == 1
                assert active[0].roots[0] is document.root_element.children[0 if kind == "a" else 1]
                assert active[0].roots[0].document is document
            return kind, value, document.document_uri or ""

        results = run_workers(barrier, work)

        for index, (kind, value, uri) in enumerate(results):
            assert kind == ("a" if index % 2 == 0 else "b")
            assert value == f"{kind}-{index}"
            assert uri == f"urn:dynamic-phase:{index}"
