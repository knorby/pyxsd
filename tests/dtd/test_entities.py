from io import StringIO
from pathlib import Path

import pytest

from pyxsd.dtd.errors import DTDIncompleteError, DTDLimitError, DTDSyntaxError
from pyxsd.dtd.limits import DTDLimits
from pyxsd.dtd.schema import DTDSchema
from pyxsd.resource_policy import ResourceData


class _LocalPolicy:
    def __init__(self, root):
        self.root = root
        self.reads = []

    def read(self, source, *, base, purpose):
        path = Path(source)
        if not path.is_absolute():
            path = Path(base).parent / path
        assert path.is_relative_to(self.root)
        self.reads.append((path.name, purpose))
        return ResourceData(str(path), path.read_bytes())


def test_external_general_entities_use_declaring_base_and_are_reauthorized(tmp_path):
    directory = tmp_path / "dtd"
    directory.mkdir()
    grammar = directory / "grammar.dtd"
    grammar.write_text(
        '<!ELEMENT r (#PCDATA|item)*><!ELEMENT item EMPTY><!ENTITY a SYSTEM "a.ent">'
        '<!ENTITY b SYSTEM "b.ent"><!NOTATION n SYSTEM "missing">'
        '<!ENTITY binary SYSTEM "never-read" NDATA n>'
    )
    (directory / "a.ent").write_text("one &b;<item/>")
    (directory / "b.ent").write_text('<?xml encoding="UTF-8"?>two')
    policy = _LocalPolicy(tmp_path)
    schema = DTDSchema.compile(grammar, resource_policy=policy)
    xml = StringIO("<r>&a;&b;</r>")
    result = schema.parse(xml, root="r")
    assert result.is_valid
    assert result.to_string() == "<r>one two<item/>two</r>"
    assert policy.reads == [
        ("grammar.dtd", "schema"),
        ("grammar.dtd", "schema"),
        ("a.ent", "instance"),
        ("b.ent", "instance"),
        ("b.ent", "instance"),
    ]
    with pytest.raises(DTDLimitError, match="max_entity_expansions"):
        schema.parse(StringIO("<r>&a;&b;</r>"), root="r", limits=DTDLimits(max_entity_expansions=2))
    with pytest.raises(DTDLimitError, match="max_entity_depth"):
        schema.parse(StringIO("<r>&a;</r>"), root="r", limits=DTDLimits(max_entity_depth=1))


def test_external_entity_cycle_through_two_names_for_same_resource(tmp_path):
    grammar = tmp_path / "grammar.dtd"
    grammar.write_text('<!ELEMENT r (#PCDATA)><!ENTITY a SYSTEM "a.ent"><!ENTITY b SYSTEM "a.ent">')
    (tmp_path / "a.ent").write_text("&b;")
    schema = DTDSchema.compile(grammar, resource_policy=_LocalPolicy(tmp_path))
    with pytest.raises(DTDIncompleteError, match="cycle"):
        schema.parse(StringIO("<r>&a;</r>"), root="r")


def test_unparsed_entities_are_checked_without_reading_payloads():
    schema = DTDSchema.compile(
        StringIO(
            "<!ELEMENT r EMPTY><!ATTLIST r item ENTITY #IMPLIED items ENTITIES #IMPLIED>"
            '<!NOTATION n SYSTEM "never-read"><!ENTITY raw SYSTEM "never-read" NDATA n>'
            '<!ENTITY parsed SYSTEM "never-read">'
        )
    )
    assert schema.parse(StringIO('<r item="raw" items="raw raw"/>'), root="r").is_valid
    result = schema.parse(StringIO('<r item="parsed" items="raw missing"/>'), root="r")
    assert [issue.code for issue in result.report.issues] == [
        "dtd-unparsed-entity",
        "dtd-unparsed-entity",
    ]
    assert all(edge.purpose == "schema" for edge in result.declarations.dependencies)


def test_internal_entity_parameter_overlay_is_fresh(tmp_path):
    grammar = tmp_path / "grammar.dtd"
    grammar.write_text(
        "<!ENTITY % decl '<!ATTLIST r a CDATA \"base\">'>%decl;"
        '<!ELEMENT r (#PCDATA)><!ENTITY general "base">'
    )
    schema = DTDSchema.compile(grammar)
    for value in ("one", "two"):
        xml = f"""<!DOCTYPE r [<!ENTITY % decl '<!ATTLIST r a CDATA "{value}">'>
        <!ENTITY general "{value}">]><r>&general;</r>"""
        result = schema.parse(StringIO(xml))
        assert result.is_valid
        assert result.to_string() == f'<r a="{value}">{value}</r>'
    assert (
        schema.parse(StringIO("<r>&general;</r>"), root="r").to_string() == '<r a="base">base</r>'
    )


def test_malformed_general_entity_names_the_actual_resource(tmp_path):
    grammar = tmp_path / "grammar.dtd"
    grammar.write_text('<!ELEMENT r ANY><!ENTITY a SYSTEM "a.ent">')
    payload = tmp_path / "a.ent"
    payload.write_text("<unclosed>")
    schema = DTDSchema.compile(grammar, resource_policy=_LocalPolicy(tmp_path))
    with pytest.raises(DTDSyntaxError) as failure:
        schema.parse(StringIO("<r>&a;</r>"), root="r")
    assert failure.value.location.source == str(payload)


def test_skipped_internal_parameter_entity_gives_no_verdict():
    schema = DTDSchema.compile(StringIO("<!ELEMENT r EMPTY>"))
    with pytest.raises(DTDIncompleteError, match="missing"):
        schema.parse(StringIO("<!DOCTYPE r [%missing;]><r/>"))
