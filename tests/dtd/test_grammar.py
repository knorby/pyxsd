from io import BytesIO

from pyxsd.dtd.grammar import validate_declarations
from pyxsd.dtd.limits import DTDLimits, _Budget, new_dtd_report
from pyxsd.dtd.reader import DTDReader


def test_grammar_preserves_first_declaration_and_reports_semantic_faults():
    source = BytesIO(
        b"<!ELEMENT doc ((a,b)|(a,c))><!ELEMENT doc ANY>"
        b"<!ELEMENT a EMPTY><!ELEMENT b EMPTY><!ELEMENT c EMPTY>"
        b'<!NOTATION media SYSTEM "one"><!NOTATION media SYSTEM "two">'
        b'<!ATTLIST doc first ID "id" second ID #IMPLIED>'
    )
    result = DTDReader().read_external(source)
    limits = DTDLimits()
    report = new_dtd_report(limits)
    declarations = validate_declarations(
        result.declarations.events, report=report, budget=_Budget(limits, "grammar")
    )

    assert declarations.elements["doc"].content.kind == "choice"
    assert declarations.notations["media"].system_id == "one"
    assert {issue.code for issue in report.errors} == {
        "dtd-duplicate-element",
        "dtd-duplicate-notation",
        "dtd-multiple-id-attributes",
        "dtd-id-default",
        "dtd-nondeterministic-content",
    }
    assert all(issue.phase == "schema" for issue in report.errors)


def test_grammar_checks_notation_references_and_attribute_tokens():
    source = BytesIO(
        b"<!ELEMENT doc EMPTY><!ELEMENT mixed (#PCDATA|doc|doc)*>"
        b"<!ELEMENT normal ANY>"
        b'<!NOTATION media SYSTEM "unused">'
        b'<!ENTITY asset SYSTEM "unused" NDATA media>'
        b'<!ENTITY broken SYSTEM "unused" NDATA missing>'
        b"<!ATTLIST doc first NOTATION (media|missing) #IMPLIED>"
        b"<!ATTLIST doc second NOTATION (media) #IMPLIED>"
        b"<!ATTLIST absent other NOTATION (media) #IMPLIED>"
        b'<!ATTLIST normal kind (a|a) "b" optional ID #REQUIRED>'
        b'<!ATTLIST normal good (yes|no) "yes">'
        b"<!ATTLIST normal real NOTATION (media) #IMPLIED>"
    )
    limits = DTDLimits()
    report = new_dtd_report(limits)
    validate_declarations(
        DTDReader().read_external(source).declarations.events,
        report=report,
        budget=_Budget(limits, "grammar"),
    )
    assert sorted(issue.code for issue in report.errors) == sorted(
        [
            "dtd-multiple-notation-attributes",
            "dtd-notation-on-empty",
            "dtd-notation-on-empty",
            "dtd-undeclared-notation",
            "dtd-undeclared-notation",
            "dtd-nondeterministic-content",
            "dtd-duplicate-token",
            "dtd-attribute-default",
        ]
    )
