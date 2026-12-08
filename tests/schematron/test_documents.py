"""Subordinate-document execution for ``pattern/@documents``.

The documents expression is evaluated at the original instance root.  Every
allowed subordinate document is loaded once through the validation session's
resource registry and the pattern is executed independently over the original
instance and each subordinate document.  Active patterns, fired rules, and
outcomes retain the document identity they came from, and a denied document or
failed expression aborts validation instead of returning earlier outcomes.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.errors import SchematronEvaluationError
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import SCHEMATRON_NS, CompiledSchema
from pyxsd.schematron.model import node_location_path
from pyxsd.schematron.resources import load_schema_source
from pyxsd.schematron.runtime import validate_xdm
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt.runtime.builder import _NodeFactory

NS = SCHEMATRON_NS


def _document(body: str, *, attrs: str = "") -> str:
    return f'<s:schema xmlns:s="{NS}" {attrs}>{body}</s:schema>'


def _compile(body: str, *, attrs: str = "") -> CompiledSchema:
    source = load_schema_source(io.StringIO(_document(body, attrs=attrs)))
    return compile_expanded(expand_abstract(source))


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_node_location_path_for_detached_element_and_its_child():
    factory = _NodeFactory()
    root = factory.element("root")
    child = factory.element("child")
    factory._append(root, child)
    factory.finalize_root(root)

    assert node_location_path(root) == "/root[1]"
    assert node_location_path(child) == "/root[1]/child[1]"


_PATTERN = """
<s:pattern id="p" documents="{documents}">
  <s:let name="rootname" value="/root/@name"/>
  <s:rule id="r" context="//item">
    <s:let name="here" value="string(.)"/>
    <s:assert id="a" test=". = $rootname" subject="."><s:value-of select="$here"/> in <s:value-of select="$rootname"/></s:assert>
  </s:rule>
</s:pattern>
<s:pattern id="other">
  <s:rule id="o" context="//item">
    <s:report id="rep" test="true()">other</s:report>
  </s:rule>
</s:pattern>
"""


def test_documents_runs_the_pattern_on_original_and_subordinate_documents(
    tmp_path: Path,
) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item>main</item></root>')
    sub = _write(tmp_path / "sub.xml", '<root name="sub"><item>sub</item></root>')
    instance = XdmDocument.parse(main)
    report = validate_xdm(
        _compile(_PATTERN.format(documents="'sub.xml'"), attrs='queryBinding="xslt2"'),
        instance,
    )

    sub_document = report.fired_rules[2].context.document
    sub_uri = sub_document.document_uri
    assert sub_uri == sub.resolve().as_uri()

    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p", "p", "other"]
    assert [pattern.document_uri for pattern in report.active_patterns] == [
        instance.document_uri,
        sub_uri,
        instance.document_uri,
    ]

    assert [(rule.pattern_id, rule.document_uri) for rule in report.fired_rules] == [
        ("p", instance.document_uri),
        ("other", instance.document_uri),
        ("p", sub_uri),
    ]
    assert report.fired_rules[2].context is sub_document.children[0].children[0]

    successful, failed = report.outcomes
    assert successful.kind == "successful_report"
    assert successful.document_uri == instance.document_uri
    assert successful.context is instance.children[0].children[0]

    assert failed.kind == "failed_assert"
    assert failed.document_uri == sub_uri
    assert failed.context is sub_document.children[0].children[0]
    assert failed.subjects == (failed.context,)
    assert failed.message.text == "sub in main"


def test_documents_query_uses_the_supplied_instance_root(tmp_path: Path) -> None:
    main = _write(
        tmp_path / "main.xml",
        '<root><section href="sub.xml"><item>main</item></section></root>',
    )
    sub = _write(tmp_path / "sub.xml", "<root><item>sub</item></root>")
    instance = XdmDocument.parse(main)
    section = instance.children[0].children[0]
    schema = _compile(
        """
        <s:pattern id="p" documents="@href">
          <s:rule id="r" context="item">
            <s:assert id="a" test="false()"><s:value-of select="."/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, section)

    assert [pattern.document_uri for pattern in report.active_patterns] == [
        instance.document_uri,
        sub.resolve().as_uri(),
    ]
    assert [rule.context.string_value for rule in report.fired_rules] == ["main", "sub"]
    assert [outcome.message.text for outcome in report.outcomes] == ["main", "sub"]


def test_documents_skips_the_original_and_duplicate_subordinates(tmp_path: Path) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    _write(tmp_path / "sub.xml", '<root name="sub"><item/></root>')
    instance = XdmDocument.parse(main)
    report = validate_xdm(
        _compile(
            """
            <s:pattern id="p" documents="('main.xml', 'sub.xml', 'sub.xml')">
              <s:rule id="r" context="item">
                <s:assert test="false()"/>
              </s:rule>
            </s:pattern>
            """,
            attrs='queryBinding="xslt2"',
        ),
        instance,
    )

    assert [pattern.document_uri for pattern in report.active_patterns] == [
        instance.document_uri,
        report.outcomes[1].document_uri,
    ]
    assert len(report.fired_rules) == 2
    assert len(report.outcomes) == 2


def test_documents_can_select_several_subordinate_documents(tmp_path: Path) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    first = _write(tmp_path / "first.xml", '<root name="first"><item/></root>')
    second = _write(tmp_path / "second.xml", '<root name="second"><item/></root>')
    instance = XdmDocument.parse(main)
    report = validate_xdm(
        _compile(
            """
            <s:pattern id="p" documents="('first.xml', 'second.xml')">
              <s:rule id="r" context="item">
                <s:report test="true()">found</s:report>
              </s:rule>
            </s:pattern>
            """,
            attrs='queryBinding="xslt2"',
        ),
        instance,
    )

    uris = [pattern.document_uri for pattern in report.active_patterns]
    assert uris == [
        instance.document_uri,
        first.resolve().as_uri(),
        second.resolve().as_uri(),
    ]
    assert [rule.document_uri for rule in report.fired_rules] == uris
    assert [outcome.document_uri for outcome in report.outcomes] == uris
    assert len(report.outcomes) == 3


def test_empty_documents_keeps_only_the_original(tmp_path: Path) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    instance = XdmDocument.parse(main)
    report = validate_xdm(
        _compile(
            """
            <s:pattern id="p" documents="()">
              <s:rule id="r" context="item">
                <s:report test="true()">found</s:report>
              </s:rule>
            </s:pattern>
            """,
            attrs='queryBinding="xslt2"',
        ),
        instance,
    )

    assert [pattern.document_uri for pattern in report.active_patterns] == [instance.document_uri]
    assert len(report.outcomes) == 1


def test_documents_expression_error_is_an_operational_error(tmp_path: Path) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    instance = XdmDocument.parse(main)
    schema = _compile(
        """
        <s:pattern id="p" documents="1 div 0">
          <s:rule context="item">
            <s:report test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "documents"
    assert error.code == "FOAR0001"
    assert error.pattern_id == "p"
    assert error.rule_id is None
    assert error.check_id is None
    # The documents query runs at the supplied root; the document node's real
    # (empty) path and owning URI now locate the failure.
    assert error.location is not None and error.location.path == ()
    assert error.document_uri == instance.document_uri
    assert error.schema_location is not None
    assert isinstance(error.__cause__, Exception)


def test_missing_subordinate_document_is_an_operational_error(tmp_path: Path) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    instance = XdmDocument.parse(main)
    schema = _compile(
        """
        <s:pattern id="p" documents="'missing.xml'">
          <s:rule context="item">
            <s:report test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "documents"
    assert error.code == "FODC0002"
    assert error.pattern_id == "p"
    assert error.schema_location is not None


class _DenyPolicy:
    """Refuse every subordinate read and record the attempted purpose."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: str):
        self.reads.append((source, base, purpose))
        raise ResourcePolicyError(f"the subordinate document {source!r} is denied")

    def parse(self, data, context):  # pragma: no cover - never reached
        raise AssertionError("a denied document is never parsed")


def test_denied_subordinate_document_is_an_operational_error(tmp_path: Path) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    _write(tmp_path / "sub.xml", '<root name="sub"><item/></root>')
    instance = XdmDocument.parse(main)
    policy = _DenyPolicy()
    schema = _compile(
        """
        <s:pattern id="p" documents="'sub.xml'">
          <s:rule context="item">
            <s:report test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance, resource_policy=policy)

    error = caught.value
    assert error.stage == "documents"
    assert error.code is None
    assert error.pattern_id == "p"
    assert error.schema_location is not None
    assert isinstance(error.__cause__, ResourcePolicyError)
    assert policy.reads


def test_a_refused_documents_expression_is_an_operational_error(tmp_path: Path) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    instance = XdmDocument.parse(main)
    schema = _compile(
        """
        <s:pattern id="p" documents="doc('https://example.test/denied.xml')//@href">
          <s:rule context="item">
            <s:report test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    policy = _DenyPolicy()
    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance, resource_policy=policy)

    error = caught.value
    # The query itself was refused before any document value existed.
    assert error.stage == "documents"
    assert error.code is None
    assert error.pattern_id == "p"
    assert error.schema_location is not None
    assert isinstance(error.__cause__, ResourcePolicyError)
    assert policy.reads == [("https://example.test/denied.xml", None, "instance")]


def test_documents_item_without_a_string_value_is_an_operational_error(
    tmp_path: Path,
) -> None:
    main = _write(tmp_path / "main.xml", '<root name="main"><item/></root>')
    instance = XdmDocument.parse(main)
    schema = _compile(
        """
        <s:pattern id="p" documents="map{}">
          <s:rule context="item">
            <s:report test="true()">found</s:report>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt3"',
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        validate_xdm(schema, instance)

    error = caught.value
    assert error.stage == "documents"
    assert error.code is None
    assert error.pattern_id == "p"
    assert error.schema_location is not None


def test_visit_each_runs_once_per_document_and_preserves_item_identity(
    tmp_path: Path,
) -> None:
    main = _write(
        tmp_path / "main.xml",
        "<root><item>main one</item><item>main two</item></root>",
    )
    sub = _write(tmp_path / "sub.xml", "<root><item>sub one</item></root>")
    schema = _compile(
        """
        <s:pattern id="p" documents="'sub.xml'">
          <s:rule id="r" context="/root" visit-each="item">
            <s:assert id="a" test="false()"><s:value-of select="string(.)"/></s:assert>
          </s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )

    report = validate_xdm(schema, XdmDocument.parse(main))

    sub_document = report.fired_rules[1].context.document
    sub_uri = sub.resolve().as_uri()
    assert sub_document.document_uri == sub_uri
    assert [pattern.document_uri for pattern in report.active_patterns] == [
        report.instance.document_uri,
        sub_uri,
    ]

    main_fired, sub_fired = report.fired_rules
    assert main_fired.document_uri == report.instance.document_uri
    assert sub_fired.document_uri == sub_uri
    assert main_fired.visited_count == 2
    assert [item.string_value for item in main_fired.visited_preview] == [
        "main one",
        "main two",
    ]
    assert sub_fired.visited_count == 1
    assert [item.string_value for item in sub_fired.visited_preview] == ["sub one"]
    assert {id(item) for item in main_fired.visited_preview} & {
        id(item) for item in sub_fired.visited_preview
    } == set()

    assert [outcome.document_uri for outcome in report.outcomes] == [
        report.instance.document_uri,
        report.instance.document_uri,
        sub_uri,
    ]
    assert [outcome.visited_ordinal for outcome in report.outcomes] == [0, 1, 0]
    assert [outcome.primary_subject.document.document_uri for outcome in report.outcomes] == [
        report.instance.document_uri,
        report.instance.document_uri,
        sub_uri,
    ]
    for outcome in report.outcomes:
        assert outcome.subjects == (outcome.visited,)
        assert outcome.primary_subject.source_span() is not None
        assert outcome.primary_subject.document is outcome.visited.document


def test_from_applies_only_to_the_primary_document(
    tmp_path: Path,
) -> None:
    main = _write(tmp_path / "main.xml", "<root><a><b>main</b></a></root>")
    sub = _write(tmp_path / "sub.xml", "<root><x/></root>")
    schema = _compile(
        """
        <s:phase id="ph" from="/root/a"><s:active pattern="p"/></s:phase>
        <s:pattern id="p" documents="'sub.xml'">
          <s:rule context="b"><s:report id="r" test="true()">seen</s:report></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(main)

    report = validate_xdm(schema, instance, phase="ph")

    sub_document = next(
        pattern
        for pattern in report.active_patterns
        if pattern.document_uri == sub.resolve().as_uri()
    )
    main_active, sub_active = report.active_patterns
    assert main_active.document_uri == instance.document_uri
    assert sub_active is sub_document
    assert main_active.roots == (instance.root_element.children[0],)
    assert sub_active.roots is None
    assert [(outcome.check_id, outcome.document_uri) for outcome in report.outcomes] == [
        ("r", instance.document_uri)
    ]
    assert [rule.document_uri for rule in report.fired_rules] == [instance.document_uri]


def test_from_root_variable_bounds_primary_while_subordinate_stays_full(
    tmp_path: Path,
) -> None:
    main = _write(tmp_path / "main.xml", "<root><a><b>main</b></a></root>")
    sub = _write(tmp_path / "sub.xml", "<root><b>sub</b></root>")
    schema = _compile(
        """
        <s:phase id="ph" from="$scope"><s:active pattern="p"/></s:phase>
        <s:let name="scope" value="/root/a"/>
        <s:pattern id="p" documents="'sub.xml'">
          <s:rule context="b"><s:report id="r" test="true()">seen</s:report></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(main)

    report = validate_xdm(schema, instance, phase="ph")

    main_active, sub_active = report.active_patterns
    assert main_active.roots == (instance.root_element.children[0],)
    assert sub_active.roots is None
    assert [(outcome.check_id, outcome.document_uri) for outcome in report.outcomes] == [
        ("r", instance.document_uri),
        ("r", sub.resolve().as_uri()),
    ]
    assert [outcome.context.document.document_uri for outcome in report.outcomes] == [
        instance.document_uri,
        sub.resolve().as_uri(),
    ]


def test_shared_subordinate_documents_stay_unrestricted_under_from(
    tmp_path: Path,
) -> None:
    main = _write(tmp_path / "main.xml", "<root><a><b>main</b></a></root>")
    sub = _write(tmp_path / "sub.xml", "<root><a><b>sub</b></a></root>")
    schema = _compile(
        """
        <s:phase id="ph" from="/root/a"><s:active pattern="p1"/><s:active pattern="p2"/></s:phase>
        <s:pattern id="p1" documents="'sub.xml'">
          <s:rule context="b"><s:report id="r1" test="true()"/></s:rule>
        </s:pattern>
        <s:pattern id="p2" documents="'sub.xml'">
          <s:rule context="b"><s:report id="r2" test="true()"/></s:rule>
        </s:pattern>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(main)

    report = validate_xdm(schema, instance, phase="ph")

    p1_main, p1_sub, p2_main, p2_sub = report.active_patterns
    assert p1_main.roots == p2_main.roots
    assert p1_main.roots is p2_main.roots
    assert p1_sub.roots is None
    assert p2_sub.roots is None
    assert [node_location_path(root) for root in p1_main.roots or ()] == ["/root[1]/a[1]"]
    assert [outcome.check_id for outcome in report.outcomes] == ["r1", "r2", "r1", "r2"]
    assert [outcome.document_uri for outcome in report.outcomes] == [
        instance.document_uri,
        instance.document_uri,
        sub.resolve().as_uri(),
        sub.resolve().as_uri(),
    ]


def test_any_from_empty_and_overlapping_roots_have_pinned_semantics(
    tmp_path: Path,
) -> None:
    main = _write(
        tmp_path / "main.xml",
        '<root select="yes"><a><b id="m1"/></a><d><b id="m2"/></d></root>',
    )
    sub = _write(
        tmp_path / "sub.xml",
        '<root select="yes"><a><b id="s1"/></a><c><b id="s2"/></c></root>',
    )
    schema = _compile(
        """
        <s:phase id="dynamic" when="/*/@select = 'yes'"
                 from="(/root/a | /root/a/b | /root/c)">
          <s:active pattern="g"/>
        </s:phase>
        <s:group id="g" documents="'sub.xml'">
          <s:rule id="r1" context="b"><s:report id="rep1" test="true()"/></s:rule>
          <s:rule id="r2" context="b"><s:report id="rep2" test="true()"/></s:rule>
        </s:group>
        """,
        attrs='queryBinding="xslt2"',
    )
    instance = XdmDocument.parse(main)

    dynamic = validate_xdm(schema, instance, phase="#ANY")
    everything = validate_xdm(schema, instance, phase="#ALL")

    sub_document = next(
        outcome.context.document
        for outcome in dynamic.outcomes
        if outcome.document_uri == sub.resolve().as_uri()
    )
    main_active, sub_active = dynamic.active_patterns
    assert (main_active.pattern_id, sub_active.pattern_id) == ("g", "g")
    assert main_active.document_uri == instance.document_uri
    assert sub_active.document_uri == sub_document.document_uri
    assert main_active.roots is not None
    assert sub_active.roots is None
    assert [root.document for root in main_active.roots] == [instance, instance]
    assert [node_location_path(root) for root in main_active.roots] == [
        "/root[1]/a[1]",
        "/root[1]/a[1]/b[1]",
    ]

    contexts = [outcome.context for outcome in dynamic.outcomes]
    assert len(contexts) == 6
    by_id = {id(context): context for context in contexts}
    assert [
        (outcome.document_uri, node_location_path(outcome.context)) for outcome in dynamic.outcomes
    ] == [
        (instance.document_uri, "/root[1]/a[1]/b[1]"),
        (instance.document_uri, "/root[1]/a[1]/b[1]"),
        (sub_document.document_uri, "/root[1]/a[1]/b[1]"),
        (sub_document.document_uri, "/root[1]/a[1]/b[1]"),
        (sub_document.document_uri, "/root[1]/c[1]/b[1]"),
        (sub_document.document_uri, "/root[1]/c[1]/b[1]"),
    ]
    assert [outcome.check_id for outcome in dynamic.outcomes] == [
        "rep1",
        "rep2",
        "rep1",
        "rep2",
        "rep1",
        "rep2",
    ]
    assert len(by_id) == 3
    assert all(
        node_location_path(outcome.context) != "/root[1]/d[1]/b[1]" for outcome in dynamic.outcomes
    )

    assert [pattern.pattern_id for pattern in everything.active_patterns] == ["g", "g"]
    assert [pattern.roots for pattern in everything.active_patterns] == [None, None]
    assert len(everything.outcomes) == 8
    all_contexts = [outcome.context for outcome in everything.outcomes]
    assert len({id(context) for context in all_contexts}) == 4
    assert any(node_location_path(context) == "/root[1]/d[1]/b[1]" for context in all_contexts)
