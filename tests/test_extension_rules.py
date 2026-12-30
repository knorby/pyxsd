from dataclasses import FrozenInstanceError, replace
from io import StringIO
from xml.etree import ElementTree as ET

import pytest

from pyxsd import (
    ExtensionPolicy,
    ExtensionRule,
    Extensions,
    ExtensionValidation,
    ExtensionValidationIncompleteError,
    Schema,
    ValidationError,
    operation,
    validation_rule,
)
from pyxsd.locations import ConstraintInfo, IssueLocation, PathStep
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.schemaless import (
    from_data,
    from_json,
    from_toml,
    from_toml_data,
    from_yaml,
    from_yaml_stream,
    parse_xml,
)
from pyxsd.validation import IssueSeverity, ValidationIssue

XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="root" type="xs:integer"/>
</xs:schema>"""
RNG = """<element xmlns="http://relaxng.org/ns/structure/1.0" name="root">
  <text/>
</element>"""


def _verdicts(doc):
    result = doc.validation
    return result.base_valid, result.rules_valid, result.effective_valid


@pytest.mark.parametrize(
    ("scenario", "verdicts"),
    [
        ("violation", ((True, None, True), (True, False, True), (True, False, False))),
        ("warning", ((True, None, True), (True, True, True), (True, True, True))),
        ("invalid-lexical", ((False, None, False), (False, False, False), (False, False, False))),
        ("no-schema", ((None, None, None), (None, True, None), (None, True, True))),
        ("blocked-typed", ((True, None, True), (True, None, None), (True, None, None))),
        ("missing-mandatory", ((True, None, True), (True, None, None), (True, None, None))),
    ],
)
@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
def test_same_base_three_policies(scenario, verdicts, mode):
    extensions = Extensions()
    checks = []
    mandatory = scenario in ("blocked-typed", "missing-mandatory") and mode != "off"
    policy = ExtensionPolicy("off", mode, rule_ids=("range",) if mandatory else ())

    if scenario in ("no-schema", "missing-mandatory"):
        address = "" if scenario == "no-schema" else "/missing"

        @extensions.for_pointer(address)
        class Checks:
            @operation
            def count(self) -> int:
                return 0

            @validation_rule("range", requires="lexical")
            def _check(self):
                checks.append(self.pointer)
                return [ValidationIssue(IssueSeverity.WARNING, "range", "Check native input")]

        doc = from_json(
            "{}",
            json_schema=True if scenario == "missing-mandatory" else None,
            extensions=extensions,
            extension_policy=policy,
        )
        assert doc.methods_at("").operations == ()
        if scenario == "no-schema":
            assert doc.view_at("").count() == 0
    elif scenario == "blocked-typed":

        @extensions.for_occurrence("/root")
        class NeedsTyped:
            @validation_rule("range")
            def _check(self):
                pytest.fail("typed prerequisite was not satisfied")

        doc = RelaxNGSchema.compile(
            StringIO(RNG), extensions=extensions, extension_policy=policy
        ).parse(StringIO("<root/>"), typed=False)
        if mandatory:
            (issue,) = doc.validation.report.issues
            assert issue.location.path == (PathStep("root", 1),)
            assert issue.code == "extension-rule-blocked"
            assert doc.validation.matched_count == 1
    else:
        severity = IssueSeverity.WARNING if scenario == "warning" else IssueSeverity.ERROR

        @extensions.for_document
        @validation_rule("range", requires="lexical")
        def check(doc):
            checks.append(doc)
            return [ValidationIssue(severity, "range", "Check lexical input")]

        schema = Schema.compile(StringIO(XSD), extensions=extensions, extension_policy=policy)
        doc = schema.parse(
            StringIO("<root>bad</root>" if scenario == "invalid-lexical" else "<root>5</root>")
        )
    expected = verdicts[("off", "report", "enforce").index(mode)]
    assert _verdicts(doc) == expected
    assert bool(checks) is (
        mode != "off" and scenario not in ("blocked-typed", "missing-mandatory")
    )
    if expected[0] is not False:
        doc.require_valid()
    if expected[-1] is False:
        with pytest.raises(ValidationError):
            doc.validation.require_valid()
    elif mandatory:
        with pytest.raises(ExtensionValidationIncompleteError):
            doc.validation.require_valid()
    else:
        doc.validation.require_valid()


def test_typed_prerequisite_preserves_failed_base_and_lexical_rules():
    extensions = Extensions()
    calls = []

    @extensions.for_document
    @validation_rule("typed")
    def typed(doc):
        calls.append("typed")
        return []

    @extensions.for_document
    @validation_rule("lexical", requires="lexical")
    def lexical(doc):
        calls.append("lexical")
        return [ValidationIssue(IssueSeverity.WARNING, "lexical", "Review spelling")]

    policy = ExtensionPolicy(extension_validation="enforce")
    schema = Schema.compile(StringIO(XSD), extensions=extensions, extension_policy=policy)
    invalid = schema.parse(StringIO("<root>bad</root>"))
    assert calls == ["lexical"]
    assert _verdicts(invalid) == (False, None, False)
    with pytest.raises(ValidationError) as failure:
        invalid.validation.require_valid()
    assert failure.value.report is invalid.report
    valid = schema.parse(StringIO("<root>8</root>"))
    assert calls == ["lexical", "typed", "lexical"]
    assert _verdicts(valid) == (True, True, True)
    assert valid.validation.report.warning_count == 1


def test_required_unmatched_is_operational_failure():
    extensions = Extensions()

    @extensions.for_pointer("/missing")
    class Checks:
        @validation_rule("present", requires="lexical")
        def check(self):
            pytest.fail("missing target must not execute")

    optional = from_data({}, extensions=extensions)
    assert _verdicts(optional) == (None, True, None)
    assert optional.validation.complete
    assert optional.validation.matched_count == 0
    assert optional.validation.evaluated_count == 0
    required = from_data(
        {},
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce", rule_ids=("present",)),
    )
    assert _verdicts(required) == (None, None, None)
    assert not required.validation.complete
    with pytest.raises(ExtensionValidationIncompleteError, match="incomplete") as failure:
        required.validation.require_valid()
    assert not isinstance(failure.value, ValidationError)


def test_operations_off_does_not_disable_rules_or_direct_calls():
    extensions = Extensions()
    calls = []

    @extensions.for_pointer("")
    class Checks:
        @operation
        def size(self) -> int:
            return len(self.value())

        @validation_rule("check", requires="lexical")
        def check(self):
            calls.append(self.pointer)
            return []

    policy = ExtensionPolicy(operations="off")
    doc = from_json("[]", extensions=extensions, extension_policy=policy)
    assert doc.view_at("").size() == 0
    assert doc.methods_at("").operations == ()
    assert calls == [""]
    assert not policy.allows_operation("size")


def test_same_named_rules_are_independent_and_run_once_in_order():
    extensions = Extensions()
    calls = []

    @extensions.for_occurrence("/root/child")
    class First:
        @validation_rule("first", requires="lexical")
        def _check(self):
            calls.append(("first", self.location.path[-1].index))
            return []

    @extensions.for_occurrence("/root/child")
    class Second:
        @validation_rule("second", requires="lexical")
        def _check(self):
            calls.append(("second", self.location.path[-1].index))
            return []

    extensions.for_occurrence("/root[1]/child[2]", mixin=First)

    @extensions.for_document
    @validation_rule("last", requires="lexical")
    def last(doc):
        calls.append(("last", 0))
        return []

    doc = parse_xml(b"<root><child/><child/></root>", extensions=extensions)
    expected = [("first", 1), ("second", 1), ("first", 2), ("second", 2), ("last", 0)]
    doc.view_at("/root/child[2]")
    doc.methods_at("/root/child[2]")
    assert doc.validation.report.to_dict()["issues"] == []
    assert doc.validation.evaluated_count == 5
    assert calls == expected
    assert doc.revalidate().validation.complete
    assert calls == expected * 2


def test_duplicate_rule_ids_require_explicit_replacement():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("same", requires="lexical")
    def first(doc):
        pytest.fail("the replaced implementation must not execute")

    @validation_rule("same", requires="lexical")
    def second(doc):
        return [ValidationIssue(IssueSeverity.WARNING, "new", "Replacement ran")]

    with pytest.raises(ValueError, match="duplicate"):
        extensions.for_document(second)
    extensions.for_document(second, replace=True)
    doc = from_toml_data({}, extensions=extensions)
    assert [issue.code for issue in doc.validation.report.issues] == ["new"]


def test_related_attribute_locations_and_execution_errors():
    extensions = Extensions()
    xml = b'<root><item href="#b"/><item href="#a"/></root>'
    foreign_doc = parse_xml(xml)
    foreign = foreign_doc.view_at("/root/item[1]").node.source_location

    @extensions.for_document
    @validation_rule("foreign", requires="lexical")
    def wrong_document(doc):
        return [ValidationIssue(IssueSeverity.ERROR, "bad", "Foreign", location=foreign)]

    @extensions.for_document
    @validation_rule("cycle", requires="lexical")
    def cycle(doc):
        first = doc.view_at("/root/item[1]").location
        second = replace(doc.view_at("/root/item[2]").location, attribute="href")
        return [
            ValidationIssue(
                IssueSeverity.ERROR,
                "references",
                "Reference loop",
                location=second,
                related_locations=(first,),
                details={
                    "expected": "acyclic",
                    "observed": ["#a", "#b", "#a"],
                    "link": "https://example.org/spec",
                    "guidance": "Change a reference",
                },
            )
        ]

    doc = parse_xml(xml, extensions=extensions)
    execution, issue = doc.validation.report.issues
    assert execution.code == "extension-rule-error"
    assert "foreign" in execution.message
    assert not doc.validation.complete
    assert issue.location.path[-1].index == 2
    assert doc.locate(issue.location).bound == "#a"
    assert issue.related_locations[0].path[-1].index == 1
    assert issue.location_precision == "exact"
    assert issue.details["rule"] == "cycle"
    assert issue.details["policy"] == "report"
    assert issue.details["expected"] == "acyclic"
    assert issue.details["observed"] == ["#a", "#b", "#a"]
    assert issue.details["link"] == "https://example.org/spec"
    assert issue.details["guidance"] == "Change a reference"
    assert issue.details["source_byte_spans"] == [None, [6, 23]]
    assert doc.validation.report.to_dict()["issues"][1]["related_locations"][0]["path"][-1] == {
        "name": "item",
        "index": 1,
    }


@pytest.mark.parametrize(
    ("load", "base"),
    [
        (lambda ext: parse_xml(b"<root/>", extensions=ext), None),
        (lambda ext: from_data({}, extensions=ext), None),
        (lambda ext: from_json("{}", json_schema=True, extensions=ext), True),
        (lambda ext: from_toml("", extensions=ext), None),
        (lambda ext: from_toml_data({}, extensions=ext), None),
        (lambda ext: from_yaml("{}", extensions=ext), None),
        (lambda ext: next(iter(from_yaml_stream("--- {}", extensions=ext))), None),
        (
            lambda ext: RelaxNGSchema.compile(StringIO(RNG), extensions=ext).parse(
                StringIO("<root/>")
            ),
            True,
        ),
    ],
)
def test_each_binding_and_no_registration_path(load, base):
    extensions = Extensions()
    calls = []

    @extensions.for_document
    @validation_rule("found", requires="lexical")
    def check(doc):
        calls.append(doc)
        return []

    assert _verdicts(load(None)) == (base, None, base)
    doc = load(extensions)
    assert _verdicts(doc) == (base, True, base)
    assert calls == [doc]


def test_native_stream_pointers_and_member_identity():
    extensions = Extensions()

    @extensions.for_pointer("/a~1~0")
    class Escaped:
        @validation_rule("escaped", requires="lexical")
        def check(self):
            return [ValidationIssue(IssueSeverity.WARNING, "here", "Found escaped key")]

    first, second = from_yaml_stream('--- {"a/~": 1}\n--- {"a/~": 2}', extensions=extensions)
    for index, doc in enumerate((first, second)):
        (issue,) = doc.validation.report.issues
        assert issue.location.pointer == "/a~1~0"
        assert issue.location.document_index == index
        assert doc.validation.report.to_dict()["issues"][0]["location"]["document_index"] == index


def test_policy_freezes_choices():
    values = ["one"]
    policy = ExtensionPolicy("selected", "report", ["sample@1"], operation_ids=values)
    values.append("two")
    assert policy.collections == ("sample@1",)
    assert policy.operation_ids == ("one",)
    assert policy.allows_operation("one")
    assert not policy.allows_operation("two")
    with pytest.raises(FrozenInstanceError):
        policy.operations = "off"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"operations": "report"},
        {"extension_validation": "auto"},
        {"collections": "one"},
        {"collections": ("",)},
        {"operation_ids": ("two words",)},
        {"rule_ids": ("same", "same")},
        {"exclude": ("selected",), "operation_ids": ("selected",)},
        {"exclude": ("selected",), "rule_ids": ("selected",)},
        {"operations": "off", "operation_ids": ("selected",)},
        {"extension_validation": "off", "rule_ids": ("selected",)},
    ],
)
def test_invalid_policy_choices_are_rejected(kwargs):
    with pytest.raises((ValueError, TypeError)):
        ExtensionPolicy(**kwargs)


def test_invalid_policy_and_rule_declarations():
    with pytest.raises(TypeError, match="extension_policy"):
        from_json("null", extension_policy="report")
    with pytest.raises(ValueError, match="extension IDs"):
        validation_rule(" ")
    with pytest.raises(ValueError, match="requires"):
        validation_rule("ok", requires="none")
    with pytest.raises(TypeError, match="Python function"):
        validation_rule("ok")(str)
    with pytest.raises(TypeError, match="for_document"):
        Extensions().for_document(lambda doc: [])


def test_selected_operations_and_revisioned_rules_are_independent():
    def make_collection(revision):
        extensions = Extensions(collection="sample:package", revision=revision)

        @extensions.for_pointer("")
        class Mix:
            @validation_rule("quality", requires="lexical")
            def _quality(self):
                return [ValidationIssue(IssueSeverity.WARNING, revision, "Finding")]

            @operation
            def read(self) -> int:
                return self.value()

            @operation
            def also_read(self) -> int:
                return self.value()

        @extensions.for_document
        @validation_rule("document", requires="lexical")
        def document(doc):
            return [ValidationIssue(IssueSeverity.WARNING, "document", "Finding")]

        extensions.for_document(document)
        return extensions

    one, two = make_collection("1"), make_collection("2")
    all_extensions = Extensions()
    all_extensions.include(one)
    all_extensions.include(two)
    described = all_extensions.describe()
    assert described.prerequisites == ("lexical",)
    assert len(described.rules) == 4
    assert isinstance(described.rules[0], ExtensionRule)
    assert described.rules[0].qualified_id == "sample:package@1#quality"
    assert described.rules[2].selector is None
    assert [(op.name, op.registration) for op in described.operations] == [
        ("also_read", 1),
        ("read", 1),
    ]
    bare = from_json(
        "12",
        extensions=all_extensions,
        extension_policy=ExtensionPolicy(operation_ids=("read",)),
    )
    assert [op.name for op in bare.methods_at("").operations] == ["also_read", "read"]
    doc = from_json(
        "12",
        extensions=all_extensions,
        extension_policy=ExtensionPolicy(
            "off",
            "enforce",
            ("sample:package@1",),
            rule_ids=("sample:package@1#quality",),
        ),
    )
    assert _verdicts(doc) == (None, True, True)
    assert [issue.code for issue in doc.validation.report.issues] == ["1", "document"]
    assert doc.methods_at("").operations == ()
    assert doc.view_at("").also_read() == 12
    assert [rule.qualified_id for rule in doc.methods_at("").rules] == ["sample:package@1#quality"]
    doc.validation.require_valid()
    excluded = from_json(
        "12",
        extensions=one,
        extension_policy=ExtensionPolicy(exclude=("quality", "read")),
    )
    assert [issue.code for issue in excluded.validation.report.issues] == ["document"]
    assert [op.name for op in excluded.methods_at("").operations] == ["also_read"]
    assert excluded.methods_at("").rules == ()
    kept = from_json(
        "12",
        extensions=all_extensions,
        extension_policy=ExtensionPolicy(
            "selected", "off", ("sample:package@2",), operation_ids=("sample:package@2#read",)
        ),
    )
    assert [op.name for op in kept.methods_at("").operations] == ["read"]
    assert kept.methods_at("").rules == ()
    unavailable = from_json(
        "12", extensions=two, extension_policy=ExtensionPolicy(exclude=("sample:package@2",))
    )
    assert unavailable.methods_at("").operations == ()
    assert unavailable.validation.evaluated_count == 0
    with pytest.raises(ValueError, match="cannot be excluded"):
        from_json(
            "12",
            extensions=one,
            extension_policy=ExtensionPolicy(
                rule_ids=("quality",), exclude=("sample:package@1#quality",)
            ),
        )


def test_mixin_replacement_must_name_a_registered_definition():
    extensions = Extensions()

    @extensions.for_pointer("")
    class First:
        @validation_rule("local", requires="lexical")
        def check(self):
            pytest.fail("shadowed definition ran")

    @extensions.for_pointer("")
    class Second:
        @validation_rule("local", requires="lexical")
        def check(self):
            return []

    with pytest.raises(ValueError, match="duplicate validation rule"):
        extensions.snapshot("json")

    @validation_rule("local", requires="lexical")
    def unregistered(doc):
        return []

    extensions.replace_rule(unregistered)
    with pytest.raises(ValueError, match="unregistered replacement"):
        extensions.snapshot("json")
    extensions.replace_rule(Second.check)
    assert from_data(0, extensions=extensions).validation.evaluated_count == 1


@pytest.mark.parametrize(
    "bad",
    [
        None,
        7,
        ValidationIssue("error", "code", "bad severity"),
        ValidationIssue(IssueSeverity.ERROR, "", "bad code"),
        ValidationIssue(IssueSeverity.ERROR, "code", 7),
        ValidationIssue(IssueSeverity.ERROR, "code", "bad element", element=7),
        ValidationIssue(IssueSeverity.ERROR, "code", "bad precision", location_precision="none"),
        ValidationIssue(IssueSeverity.ERROR, "code", "bad details", details=[]),
        ValidationIssue(IssueSeverity.ERROR, "code", "bad link", details={"link": 7}),
        ValidationIssue(
            IssueSeverity.ERROR, "code", "bad evidence", details={"expected": object()}
        ),
        ValidationIssue(IssueSeverity.ERROR, "code", "bad constraint", constraint=7),
        ValidationIssue(IssueSeverity.ERROR, "code", "bad path", location=IssueLocation(None, ())),
        ValidationIssue(IssueSeverity.ERROR, "code", "bad related", related_locations=("any",)),
    ],
)
def test_malformed_findings_are_operational_errors(bad):
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("broken", requires="lexical")
    def broken(doc):
        return [bad]

    @extensions.for_document
    @validation_rule("independent", requires="lexical")
    def independent(doc):
        return [ValidationIssue(IssueSeverity.WARNING, "other", "Keep going")]

    doc = from_json(
        "null",
        json_schema=True,
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce", rule_ids=("broken",)),
    )
    assert _verdicts(doc) == (True, None, None)
    assert doc.validation.matched_count == 2
    assert doc.validation.evaluated_count == 1
    assert [i.code for i in doc.validation.report.issues] == ["extension-rule-error", "other"]
    doc.require_valid()
    with pytest.raises(ExtensionValidationIncompleteError):
        doc.validation.require_valid()


def test_bounded_evidence_does_not_erase_counts_or_violations():
    extensions = Extensions()
    calls = []

    @extensions.for_document
    @validation_rule("many", requires="lexical")
    def many(doc):
        calls.append(doc)
        location = doc.view_at("").location
        for i in range(110):
            yield ValidationIssue(
                IssueSeverity.ERROR if i == 109 else IssueSeverity.WARNING,
                "counted",
                "x" * 5000,
                constraint=ConstraintInfo("test", "expected", "y" * 5000),
                location=location,
                related_locations=(location,) * 33,
                details={"observed": "z" * 5000, "auxiliary": "a" * 5000, "guidance": "Review"},
            )

    doc = from_json(
        "{}",
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce"),
    )
    result = doc.validation
    report = result.report
    assert result.complete and report.diagnostics_complete is False
    assert result.violation_count == 1
    assert _verdicts(doc) == (None, False, False)
    assert (report.warning_count, report.error_count, report.suppressed_count) == (109, 1, 10)
    items = report.to_dict()["issues"]
    for start in range(0, len(items), 13):
        assert items[start : start + 13]
    assert calls == [doc]
    first = report.issues[0]
    assert len(first.message) == 4096
    assert first.constraint.actual == {"truncated": True}
    assert first.details["truncated"]
    assert first.details["observed"] == {"truncated": True}
    assert first.details["guidance"] == "Review"
    assert first.details["related_locations_total"] == 33
    assert len(first.related_locations) == 32


def test_mutation_makes_held_results_stale_and_revalidation_runs_once():
    extensions = Extensions()
    calls = []

    @extensions.for_document
    @validation_rule("call", requires="lexical")
    def check(doc):
        calls.append(doc)
        return []

    rng_schema = RelaxNGSchema.compile(StringIO(RNG), extensions=extensions)
    for doc in (
        Schema.compile(StringIO(XSD), extensions=extensions).parse(StringIO("<root>5</root>")),
        rng_schema.parse(StringIO("<root>5</root>")),
        parse_xml(ET.fromstring("<root>5</root>"), extensions=extensions),
    ):
        result = doc.validation
        assert result.status == "complete"
        if hasattr(doc.root, "set_text"):
            doc.root.set_text("6")
        else:
            doc.root._value_ = "6"
        assert result.status == "stale"
        assert result.rules_valid is None
        assert result.effective_valid is None
        with pytest.raises(ExtensionValidationIncompleteError, match="stale"):
            result.require_valid()
        refreshed = doc.revalidate()
        assert refreshed.validation.status == "complete"
        assert calls.count(doc) == calls.count(refreshed) == 1


def test_xml_locations_reject_wrong_source_and_missing_attribute():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("no-attr", requires="lexical")
    def attr(doc):
        assert doc.locate(doc.view_at("/root").location).status == "bound"
        return [
            ValidationIssue(
                IssueSeverity.WARNING,
                "attribute",
                "Missing",
                location=replace(doc.view_at("/root").location, attribute="missing"),
            )
        ]

    @extensions.for_document
    @validation_rule("no-source", requires="lexical")
    def source(doc):
        return [
            ValidationIssue(
                IssueSeverity.WARNING,
                "source",
                "Wrong source",
                location=IssueLocation("other.xml", (PathStep("root", 1),)),
            )
        ]

    @extensions.for_document
    @validation_rule("no-path", requires="lexical")
    def path(doc):
        assert doc.locate(IssueLocation("<memory>", (PathStep("unknown", 1),))).status == "missing"
        return ()

    doc = parse_xml(b"<root/>", extensions=extensions)
    assert doc.validation.status == "incomplete"
    assert [i.code for i in doc.validation.report.issues] == ["extension-rule-error"] * 2


def test_schema_rule_matches_applications_and_reports_unavailable_guidance():
    extensions = Extensions()
    calls = []

    @extensions.for_schema(None, "/items")
    @extensions.for_pointer("/0")
    class Checks:
        @validation_rule("shared")
        def check(self):
            calls.append(self.pointer)
            return []

    valid = from_json(
        "[1, 2]",
        json_schema={"type": "array", "items": {"type": "integer"}},
        extensions=extensions,
    )
    assert calls == ["/0", "/1"]
    assert valid.validation.evaluated_count == 2
    invalid = from_json(
        "[false]",
        json_schema={"type": "array", "items": {"type": "integer"}},
        extensions=extensions,
    )
    assert calls == ["/0", "/1"]
    assert _verdicts(invalid) == (False, None, False)
    assert [issue.code for issue in invalid.validation.report.issues] == [
        "extension-rule-blocked",
    ]
    assert invalid.validation.report.issues[0].location.pointer == "/0"
    assert isinstance(valid.validation, ExtensionValidation)


def test_relaxng_validation_only_cannot_prove_required_direct_rule_and_runs_lexical_views():
    extensions = Extensions()
    calls = []

    @extensions.for_element("root")
    class Direct:
        __slots__ = ()

        @validation_rule("direct")
        def _rule(self):
            calls.append("direct")
            return []

    @extensions.for_occurrence("/root")
    class Occurrence:
        @validation_rule("lexical", requires="lexical")
        def _rule(self):
            calls.append("lexical")
            return []

    schema = RelaxNGSchema.compile(
        StringIO(RNG),
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce", rule_ids=("direct",)),
    )
    lexical = schema.parse(StringIO("<root/>"), typed=False)
    assert _verdicts(lexical) == (True, None, None)
    assert calls == ["lexical"]
    (issue,) = lexical.validation.report.issues
    assert issue.code == "extension-rule-unavailable"
    assert issue.location is None
    assert issue.details["rule"] == "direct"
    with pytest.raises(ExtensionValidationIncompleteError):
        lexical.validation.require_valid()
    typed = schema.parse(StringIO("<root/>"))
    assert _verdicts(typed) == (True, True, True)
    assert calls == ["lexical", "direct", "lexical"]


def test_rule_violations_remain_visible_when_a_generator_raises():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("generator", requires="lexical")
    def generator(doc):
        yield ValidationIssue(IssueSeverity.ERROR, "observed", "A proved violation")
        raise OSError("dependency failed")

    doc = from_json("{}", extensions=extensions)
    assert _verdicts(doc) == (None, False, None)
    assert doc.validation.status == "incomplete"
    assert [i.code for i in doc.validation.report.issues] == ["observed", "extension-rule-error"]
    assert doc.validation.report.issues[1].message == "OSError: dependency failed"


def test_xsd_attribute_rule_gets_converted_value_and_original_occurrence():
    xsd = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
      <xs:simpleType name="Amount"><xs:restriction base="xs:integer"/></xs:simpleType>
      <xs:element name="root"><xs:complexType>
        <xs:attribute name="amount" type="Amount"/>
        <xs:attribute name="planned" type="Amount" default="7"/>
        <xs:attribute name="other" type="xs:integer"/>
      </xs:complexType></xs:element>
    </xs:schema>"""
    extensions = Extensions()
    legacy = []

    @extensions.for_type("Amount")
    class Checks:
        @validation_rule("amount")
        def _amount(self):
            assert self == 4
            return [ValidationIssue(IssueSeverity.WARNING, "amount", "Review amount")]

        def __pyxsd_validate__(self):
            legacy.append(int(self))
            return ()

    doc = Schema.compile(StringIO(xsd), extensions=extensions).parse(
        StringIO('<root amount="4" other="1"/>')
    )
    (issue,) = doc.validation.report.issues
    assert issue.location.attribute == "amount"
    assert doc.locate(issue.location).bound == "4"
    assert legacy == [4, 7]

    disabled = Schema.compile(StringIO(xsd), extensions=extensions, extension_policy="off").parse(
        StringIO('<root amount="4" other="1"/>')
    )
    assert disabled.validation.status == "disabled"
    assert legacy == [4, 7, 4, 7]


def test_unbound_xsd_root_does_not_invent_exact_location():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("lexical", requires="lexical")
    def check(doc):
        return [
            ValidationIssue(
                IssueSeverity.WARNING,
                "partial",
                "Check incomplete input",
                location_precision="exact",
            )
        ]

    doc = Schema.compile(StringIO(XSD), extensions=extensions).parse(StringIO("<unknown/>"))
    assert _verdicts(doc) == (False, True, False)
    (issue,) = doc.validation.report.issues
    assert issue.location is None
    assert issue.location_precision == "unknown"


def test_stale_xsd_cycle_blocks_held_gate():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("valid")
    def check(doc):
        return []

    doc = Schema.compile(StringIO(XSD), extensions=extensions).parse(StringIO("<root>5</root>"))
    doc.root._children_.append(doc.root)
    assert doc.validation.status == "stale"


def test_schemaless_locate_rejects_wrong_source_and_stale_tree():
    doc = parse_xml(b"<root/>")
    current = doc.view_at("/root").location
    assert doc.locate(replace(current, source="other")).status == "missing"
    doc.root.set_text("changed")
    assert doc.locate(current).status == "missing"


def test_yaml_finding_rejects_fabricated_stream_index():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("stream", requires="lexical")
    def check(doc):
        location = replace(doc.view_at("").location, document_index=2)
        return [ValidationIssue(IssueSeverity.ERROR, "index", "Member", location=location)]

    doc = from_yaml("1", extensions=extensions)
    assert doc.validation.status == "incomplete"
    assert doc.validation.report.issues[0].code == "extension-rule-error"


def test_pointer_rules_follow_mapping_order_without_alias_expansion():
    extensions = Extensions()
    calls = []

    @extensions.for_pointer("/list/0")
    @extensions.for_pointer("/z")
    @extensions.for_pointer("/a")
    class Checks:
        @validation_rule("order", requires="lexical")
        def _order(self):
            calls.append((self.pointer, self.value()))
            return []

    doc = from_yaml("a: &ref 5\nz: *ref\nlist: [*ref]", extensions=extensions)
    assert calls == [("/a", 5), ("/z", 5), ("/list/0", 5)]
    assert doc.validation.matched_count == 3


def test_native_type_pin_invalidates_evidence():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("value", requires="lexical")
    def value(doc):
        return []

    toml = from_toml('value = "42"', extensions=extensions)
    json = from_json('{"value": "42"}', extensions=extensions)
    for doc in (toml, json):
        result = doc.validation
        assert result.current
        assert not doc.pin_type("/value", "xs:integer").has_errors
        assert result.status == "stale"


def test_transformed_wrapper_keeps_stale_gate_and_can_refresh():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("whole", requires="lexical")
    def whole(doc):
        return []

    policy = ExtensionPolicy(extension_validation="enforce")
    complex_xsd = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
        <xs:element name="root"><xs:complexType/></xs:element></xs:schema>"""
    for doc in (
        Schema.compile(StringIO(complex_xsd), extensions=extensions, extension_policy=policy).parse(
            StringIO("<root/>")
        ),
        RelaxNGSchema.compile(StringIO(RNG), extensions=extensions, extension_policy=policy).parse(
            StringIO("<root/>")
        ),
        parse_xml(b"<root/>", extensions=extensions, extension_policy=policy),
    ):
        wrapped = doc.transform(lambda root: root)
        assert wrapped.validation.status == "stale"
        assert wrapped.validation.policy == policy
        with pytest.raises(ExtensionValidationIncompleteError):
            wrapped.validation.require_valid()
        wrapped.revalidate().validation.require_valid()


def test_enforce_ignores_optional_unproven_relaxng_route():
    extensions = Extensions()

    @extensions.for_element("nonexistent")
    class Absent:
        __slots__ = ()

        @validation_rule("absent")
        def _check(self):
            pytest.fail("a nonexistent route must not run")

    doc = RelaxNGSchema.compile(
        StringIO(RNG),
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce"),
    ).parse(StringIO("<root/>"), typed=False)
    assert doc.validation.complete
    assert doc.validation.matched_count == 0
    assert doc.validation.report.issues == []
    doc.validation.require_valid()


@pytest.mark.parametrize("guided", [False, True])
def test_schema_rules_only_run_at_proven_applications(guided):
    extensions = Extensions()
    calls = []

    @extensions.for_schema(None, "/properties/known~1~0/items")
    class Proven:
        @validation_rule("proven", requires="lexical")
        def _check(self):
            calls.append(self.pointer)
            return []

    schema = {
        "properties": {
            "unknown": {"anyOf": [True, {"$ref": "https://example.test/unavailable"}]},
            "known/~": {"items": True},
        }
    }
    doc = from_json(
        '{"unknown":null,"known/~":[null]}',
        json_schema=schema if guided else None,
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce"),
    )
    assert calls == (["/known~1~0/0"] if guided else [])
    assert doc.validation.matched_count == int(guided)
    assert doc.validation.complete
    assert doc.validation.report.issues == []
    doc.validation.require_valid()


@pytest.mark.parametrize("mode", ["report", "enforce"])
@pytest.mark.parametrize("present", [False, True])
def test_rule_includes_are_additive_and_mandatory(mode, present):
    extensions = Extensions()
    calls = []

    @extensions.for_pointer("/target")
    class Required:
        @validation_rule("target", requires="lexical")
        def _check(self):
            calls.append("target")
            return []

    @extensions.for_document
    @validation_rule("default", requires="lexical")
    def default(doc):
        calls.append("default")
        return []

    doc = from_json(
        '{"target":null}' if present else "{}",
        json_schema=True,
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation=mode, rule_ids=("target",)),
    )
    assert calls == (["target", "default"] if present else ["default"])
    if present:
        assert _verdicts(doc) == (True, True, True)
        doc.validation.require_valid()
    else:
        assert _verdicts(doc) == (True, None, None)
        (issue,) = doc.validation.report.issues
        assert (issue.code, issue.location) == ("extension-rule-unavailable", None)
        with pytest.raises(ExtensionValidationIncompleteError) as error:
            doc.validation.require_valid()
        assert error.value.validation is doc.validation
        assert error.value.report is doc.validation.report


def test_unknown_required_rule_without_registration_blocks_report_gate():
    doc = from_json("{}", json_schema=True, extension_policy=ExtensionPolicy(rule_ids=("nope",)))
    assert _verdicts(doc) == (True, None, None)
    assert "Unknown required rule 'nope'" in doc.validation.report.issues[0].message
    with pytest.raises(ExtensionValidationIncompleteError):
        doc.validation.require_valid()


def test_ambiguous_rule_include_requires_provenance():
    primary = Extensions(collection="sample", revision="1")
    secondary = Extensions(collection="sample", revision="2")

    @validation_rule("same", requires="lexical")
    def same(doc):
        return []

    primary.for_document(same)
    secondary.for_document(same)
    primary.include(secondary)
    with pytest.raises(ValueError, match=r"ambiguous.*same.*sample@1#same.*sample@2#same"):
        from_json("null", extensions=primary, extension_policy=ExtensionPolicy(rule_ids=("same",)))


@pytest.mark.parametrize(
    "load",
    [
        lambda ext, policy: Schema.compile(
            StringIO(XSD), extensions=ext, extension_policy=policy
        ).parse(StringIO("<root>1</root>")),
        lambda ext, policy: RelaxNGSchema.compile(
            StringIO(RNG), extensions=ext, extension_policy=policy
        ).parse(StringIO("<root/>")),
        lambda ext, policy: parse_xml(b"<root/>", extensions=ext, extension_policy=policy),
        lambda ext, policy: from_data({}, extensions=ext, extension_policy=policy),
        lambda ext, policy: from_json("{}", extensions=ext, extension_policy=policy),
        lambda ext, policy: from_toml("", extensions=ext, extension_policy=policy),
        lambda ext, policy: from_toml_data({}, extensions=ext, extension_policy=policy),
        lambda ext, policy: from_yaml("{}", extensions=ext, extension_policy=policy),
        lambda ext, policy: next(
            iter(from_yaml_stream("{}", extensions=ext, extension_policy=policy))
        ),
    ],
)
def test_builder_policy_is_carried_to_each_binding(load):
    floor = ExtensionPolicy(
        operations="off", extension_validation="enforce", rule_ids=("required",)
    )
    extensions = Extensions(extension_policy=floor)

    @extensions.for_document
    @validation_rule("required", requires="lexical")
    def required(doc):
        return []

    assert extensions.extension_policy is floor
    assert load(extensions, None).validation.policy is floor
    with pytest.raises(ValueError, match="operations"):
        load(extensions, ExtensionPolicy())
    with pytest.raises(ValueError, match="enforcement"):
        load(extensions, "off")
    narrowed = load(extensions, ExtensionPolicy("off", "enforce"))
    assert narrowed.validation.policy.rule_ids == ("required",)
    assert narrowed.validation.evaluated_count == 1


def test_auto_operation_includes_validate_without_removing_defaults():
    extensions = Extensions(collection="library", revision="1")

    @extensions.for_pointer("")
    class Available:
        @operation
        def first(self) -> int:
            return 1

        @operation
        def second(self) -> int:
            return 2

    doc = from_json(
        "{}",
        extensions=extensions,
        extension_policy=ExtensionPolicy(operation_ids=("library@1#first",)),
    )
    assert {op.name for op in doc.methods_at("").operations} == {"first", "second"}
    with pytest.raises(ValueError, match=r"unknown.*missing"):
        from_json(
            "{}",
            extensions=extensions,
            extension_policy=ExtensionPolicy(operation_ids=("missing",)),
        )
    with pytest.raises(ValueError, match="excluded"):
        from_json(
            "{}",
            extensions=extensions,
            extension_policy=ExtensionPolicy(
                operation_ids=("library@1#first",), exclude=("first",)
            ),
        )


@pytest.mark.parametrize("only", [False, True])
def test_include_drops_replacement_when_its_winner_is_filtered(only):
    source = Extensions()
    calls = []

    @source.for_pointer("")
    class Losing:
        @validation_rule("same", requires="lexical")
        def _check(self):
            calls.append("losing")
            return []

    @source.for_pointer("")
    class Winning:
        @validation_rule("same", requires="lexical")
        def _check(self):
            calls.append("winning")
            return []

    @source.for_document
    @validation_rule("document", requires="lexical")
    def document(doc):
        calls.append("document")
        return []

    source.replace_rule(Winning._check)
    chosen = Extensions()
    filters = {"only": (Losing,)} if only else {"exclude": (Winning,)}
    chosen.include(source, **filters)
    assert from_json("null", extensions=chosen).validation.evaluated_count == 2
    assert calls == ["losing", "document"]


def test_include_rejects_duplicate_document_rules_atomically():
    source = Extensions()
    target = Extensions()

    @source.for_document
    @validation_rule("same", requires="lexical")
    def first(doc):
        pytest.fail("rejected source rule executed")

    @source.for_pointer("")
    class Included:
        def member(self):
            return 1

    @target.for_document
    @validation_rule("same", requires="lexical")
    def second(doc):
        return []

    with pytest.raises(ValueError, match="duplicate"):
        target.include(source)
    doc = from_json("null", extensions=target)
    assert doc.methods_at("").members == ()
    assert doc.validation.evaluated_count == 1


@pytest.mark.parametrize("collection,revision", [("a@1", "2"), ("a", "1@2"), ("a#b", "1")])
def test_rule_identity_components_cannot_contain_delimiters(collection, revision):
    with pytest.raises(ValueError, match="reserved"):
        Extensions(collection=collection, revision=revision)
    with pytest.raises(ValueError, match="reserved"):
        validation_rule("a#b")


def test_operation_includes_reject_ambiguous_published_definitions():
    class First:
        @operation
        def shared(self) -> int:
            return 1

    class Second:
        @operation
        def shared(self) -> int:
            return 2

    primary = Extensions(collection="c1", revision="1")
    primary.for_pointer("", mixin=First)
    secondary = Extensions(collection="c2", revision="1")
    secondary.for_pointer("/other", mixin=Second)
    combined = Extensions()
    combined.include(primary)
    combined.include(secondary)
    assert len(combined.describe().operations) == 2
    with pytest.raises(ValueError, match=r"ambiguous published operation 'shared'"):
        from_json(
            "{}",
            extensions=combined,
            extension_policy=ExtensionPolicy(operation_ids=("shared",)),
        )


def test_operation_includes_ignore_undecorated_overrides():
    class Base:
        @operation
        def foo(self) -> int:
            return 1

    class Sub(Base):
        def foo(self):
            return 2

    extensions = Extensions(collection="c2", revision="1")
    extensions.for_pointer("", mixin=Sub)
    assert extensions.describe().operations == ()
    with pytest.raises(ValueError, match=r"unknown published operation 'c2@1#foo'"):
        from_json(
            "{}",
            extensions=extensions,
            extension_policy=ExtensionPolicy(operation_ids=("c2@1#foo",)),
        )


def test_operation_includes_resolve_only_published_overrides():
    class Base:
        @operation
        def foo(self) -> int:
            return 1

    class Sub(Base):
        def foo(self):
            return 2

    primary = Extensions(collection="c1", revision="1")
    primary.for_pointer("", mixin=Base)
    secondary = Extensions(collection="c2", revision="1")
    secondary.for_pointer("/sub", mixin=Sub)
    combined = Extensions()
    combined.include(primary)
    combined.include(secondary)
    described = combined.describe()
    assert [(op.name, op.registration) for op in described.operations] == [("foo", 0)]
    doc = from_json(
        '{"sub":{}}',
        extensions=combined,
        extension_policy=ExtensionPolicy("auto", "off", operation_ids=("foo",)),
    )
    assert [op.name for op in doc.methods_at("").operations] == ["foo"]


def test_floor_limits_selected_operations_collections_and_exclusions():
    floor = ExtensionPolicy(
        "selected", "off", ("example@1",), operation_ids=("example@1#first",), exclude=("second",)
    )
    extensions = Extensions(collection="example", revision="1", extension_policy=floor)

    @extensions.for_pointer("")
    class Available:
        @operation
        def first(self) -> int:
            return 1

        @operation
        def second(self) -> int:
            return 2

    accepted = from_json(
        "{}",
        extensions=extensions,
        extension_policy=ExtensionPolicy("selected", "off", operation_ids=("example@1#first",)),
    )
    assert [op.name for op in accepted.methods_at("").operations] == ["first"]
    assert accepted.validation.policy.collections == ("example@1",)
    assert accepted.validation.policy.exclude == ("second",)
    exact = from_json(
        "{}",
        extensions=extensions,
        extension_policy=ExtensionPolicy(
            "selected",
            "off",
            ("example@1",),
            operation_ids=("example@1#first",),
        ),
    )
    assert [op.name for op in exact.methods_at("").operations] == ["first"]
    assert (
        from_json("{}", extensions=extensions, extension_policy="off").methods_at("").operations
        == ()
    )
    for requested in (
        ExtensionPolicy("auto", "off"),
        ExtensionPolicy("selected", "off", operation_ids=("example@1#second",)),
    ):
        with pytest.raises(ValueError, match="operations exceed"):
            from_json("{}", extensions=extensions, extension_policy=requested)
    with pytest.raises(ValueError, match="collections exceed"):
        from_json(
            "{}",
            extensions=extensions,
            extension_policy=ExtensionPolicy(
                "off",
                "off",
                ("example@1", "ungranted@1"),
            ),
        )
    with pytest.raises(ValueError, match="prohibits extension validation"):
        from_json("{}", extensions=extensions, extension_policy=ExtensionPolicy("off", "report"))


def test_builder_report_default_can_be_disabled_when_no_check_is_required():
    extensions = Extensions(extension_policy=ExtensionPolicy())

    @extensions.for_document
    @validation_rule("optional", requires="lexical")
    def optional(doc):
        pytest.fail("the caller disabled optional rule evaluation")

    assert (
        from_json("null", extensions=extensions, extension_policy="off").validation.status
        == "disabled"
    )
    with pytest.raises(TypeError, match="registry extension_policy"):
        Extensions(extension_policy="off")
    with pytest.raises(ValueError, match="without an extension registry"):
        from_json("null", extension_policy=ExtensionPolicy(operation_ids=("missing",)))


def test_methods_report_additive_rule_includes_and_hide_excluded_rules():
    extensions = Extensions()

    @extensions.for_pointer("")
    class Methods:
        @validation_rule("included", requires="lexical")
        def _included(self):
            return []

        @validation_rule("default", requires="lexical")
        def _default(self):
            return []

        @validation_rule("excluded", requires="lexical")
        def _excluded(self):
            pytest.fail("excluded rule ran")

    policy = ExtensionPolicy(rule_ids=("included",), exclude=("excluded",))
    doc = from_json("null", extensions=extensions, extension_policy=policy)
    assert [rule.local_id for rule in doc.methods_at("").rules] == ["included", "default"]
    assert doc.validation.evaluated_count == 2
    assert (
        from_json("null", extensions=extensions, extension_policy="off").methods_at("").rules == ()
    )


def test_required_selector_blocks_only_at_proven_occurrence():
    extensions = Extensions()

    @extensions.for_pointer("/present", required=True)
    class Required:
        @validation_rule("typed")
        def _rule(self):
            pytest.fail("untyped input must not run typed checks")

    required = from_json('{"present":null}', extensions=extensions)
    assert required.validation.required_incomplete
    (issue,) = required.validation.report.issues
    assert issue.location.pointer == "/present"
    with pytest.raises(ExtensionValidationIncompleteError):
        required.validation.require_valid()
    empty = ExtensionValidationIncompleteError()
    assert empty.validation is None and empty.report is None


def test_optional_matched_prerequisite_loss_reports_without_blocking_enforce():
    extensions = Extensions()

    @extensions.for_occurrence("/root")
    class Optional:
        @validation_rule("typed")
        def _check(self):
            pytest.fail("untyped input must not run typed checks")

    doc = RelaxNGSchema.compile(
        StringIO(RNG),
        extensions=extensions,
        extension_policy=ExtensionPolicy(extension_validation="enforce"),
    ).parse(StringIO("<root/>"), typed=False)
    assert _verdicts(doc) == (True, None, True)
    assert doc.validation.status == "incomplete"
    assert doc.validation.matched_count == 1
    assert doc.validation.report.issues[0].location.path == (PathStep("root", 1),)
    doc.validation.require_valid()


def test_container_precision_survives_normalization_at_a_proven_location():
    extensions = Extensions()

    @extensions.for_document
    @validation_rule("container", requires="lexical")
    def check(doc):
        return [
            ValidationIssue(
                IssueSeverity.WARNING,
                "container",
                "Inspect this container",
                location=doc.view_at("/items").location,
                location_precision="container",
            )
        ]

    (issue,) = from_json('{"items":[]}', extensions=extensions).validation.report.issues
    assert issue.location.pointer == "/items"
    assert issue.location_precision == "container"


def test_report_floor_keeps_mandatory_rules_when_caller_overrides():
    extensions = Extensions(extension_policy=ExtensionPolicy(rule_ids=("needed",)))

    @extensions.for_document
    @validation_rule("needed", requires="lexical")
    def needed(doc):
        return []

    with pytest.raises(ValueError, match="rule IDs conflict"):
        from_json("{}", extensions=extensions, extension_policy="off")
    with pytest.raises(ValueError, match="cannot be excluded"):
        from_json(
            "{}",
            extensions=extensions,
            extension_policy=ExtensionPolicy(exclude=("python@unversioned#needed",)),
        )


def test_one_rule_across_multiple_direct_selectors_runs_once_per_occurrence():
    ext = Extensions()
    seen = []

    @validation_rule("size-check", requires="lexical")
    def size_check(self):
        node = self.node if hasattr(self, "node") else self
        seen.append(node)
        return [ValidationIssue(IssueSeverity.ERROR, "size-check", "flagged")]

    class FirstRule:
        __slots__ = ()
        _check = size_check

    class SecondRule:
        __slots__ = ()
        _check = size_check

    ext.for_element("item", mixin=FirstRule)
    ext.for_occurrence("/root/item", mixin=SecondRule)
    doc = parse_xml(
        b"<root><item/><item/></root>",
        extensions=ext,
        extension_policy=ExtensionPolicy(rule_ids=("size-check",)),
    )
    assert len(doc.validation.report.issues) == 2
    assert doc.validation.violation_count == 2
    assert len(seen) == 2
    assert doc.validation.required_incomplete is False

    # Receiver-specific mandatory include for view variant does not create false ambiguity.
    seen.clear()
    view_only = parse_xml(
        b"<root><item/></root>",
        extensions=ext,
        extension_policy=ExtensionPolicy(rule_ids=("rule:view:size-check",)),
    )
    assert view_only.validation.violation_count == 1
    assert len(seen) == 1

    # Receiver-specific exclusion of view variant leaves direct variant running.
    seen.clear()
    direct_only = parse_xml(
        b"<root><item/></root>",
        extensions=ext,
        extension_policy=ExtensionPolicy(exclude=("rule:view:size-check",)),
    )
    assert direct_only.validation.violation_count == 1
    assert len(seen) == 1
