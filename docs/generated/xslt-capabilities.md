## Measured capability matrix

This matrix records explicitly selected XSLT test cases and the outcomes measured
under the checked-in profiles. Each entry states only what its selected cases show:
`supported` has no non-passing selected case, `partial` records both passing and
non-passing selected cases, and `unsupported` records decisive negative evidence
(fail, wrong-error-code, or unsupported-feature); a harness gap or timeout cannot
certify it. `optional-not-claimed` marks an optional feature outside the profile; it
makes no support or failure claim.

Counts distinguish unique selected case IDs from case-profile executions: a case
selected under three profiles contributes three executions.

The selection is a bounded evidence probe, not a full conformance census. Each
selected case ran under a 5-second per-case budget. Outcomes are measured
on the generating interpreter and machine; a disposition can identify a platform
resource limit, so the document does not promise identical outcomes or totals on
another machine. `--check` is supported only with the default budget; a
non-default `--timeout` is not a supported check.

### Summary

| Capability | Status | Profiles | Cases | Executions | Pass | Non-pass |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| XSLT 3.0 non-streaming processing | `partial` | `xslt30` | 4 | 4 | 3 | 1 |
| XSLT 2.0 processing | `partial` | `xslt20` | 4 | 4 | 3 | 1 |
| XSLT 1.0 processing | `partial` | `xslt10` | 4 | 4 | 3 | 1 |
| XPath 3.1 | `partial` | `xslt30` | 4 | 4 | 3 | 1 |
| XSD 1.1 | `partial` | `xslt30` | 4 | 4 | 3 | 1 |
| JSON conversion functions | `supported` | `xslt30` | 4 | 4 | 4 | 0 |
| Schema-aware processing | `partial` | `xslt30`, `xslt20` | 4 | 8 | 6 | 2 |
| Serialization | `partial` | `xslt30`, `xslt20` | 4 | 8 | 7 | 1 |
| Higher-order functions | `partial` | `xslt30` | 4 | 4 | 3 | 1 |
| Dynamic evaluation | `partial` | `xslt30` | 4 | 4 | 3 | 1 |
| Backwards compatibility | `partial` | `xslt30`, `xslt20` | 4 | 8 | 7 | 1 |
| DTD handling | `partial` | `xslt30`, `xslt20`, `xslt10` | 4 | 12 | 9 | 3 |
| Namespace axis | `partial` | `xslt30`, `xslt20`, `xslt10` | 4 | 12 | 9 | 3 |
| Disabling output escaping | `partial` | `xslt30`, `xslt20`, `xslt10` | 2 | 6 | 5 | 1 |
| Built-in derived types | `supported` | `xslt30`, `xslt20` | 3 | 6 | 6 | 0 |
| HTML4 output | `partial` | `xslt30` | 3 | 3 | 2 | 1 |
| HTML5 output | `partial` | `xslt30` | 3 | 3 | 1 | 2 |
| XML 1.1 | `unsupported` | `xslt30` | 2 | 2 | 0 | 2 |
| Stylesheet processing instructions | `unsupported` | `xslt30` | 2 | 2 | 0 | 2 |
| Streaming | `optional-not-claimed` | `xslt30` | 0 | 0 | 0 | 0 |
| Streaming fallback | `optional-not-claimed` | `xslt30` | 0 | 0 | 0 | 0 |

### Evidence

#### XSLT 3.0 non-streaming processing

- Status: `partial`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xslt-30/>
- Selected cases: 4 unique
- Case-profile executions: 4 (3 pass, 1 non-pass)
- Expected-error executions: 1 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `expected-error` (1), `xml` (1), `xpath` (1)
- Executions with assertion coverage: 3 of 4
- Limitations: Selected XSLT 3.0 cases pass; one selected deep-recursion case is non-passing (disposition `deep-recursion-resource-limit`). Streaming is outside this profile.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `as/as-0152` | `pass` | - |
| `xslt30` | `avt/avt-2102` | `pass` | - |
| `xslt30` | `declared-modes/declared-modes-001` | `pass (expected XTSE3085; got XTSE3085)` | - |
| `xslt30` | `function/function-1031` | `fail` | `deep-recursion-resource-limit` |

#### XSLT 2.0 processing

- Status: `partial`
- Profiles: `xslt20`
- Reference: <https://www.w3.org/TR/xslt20/>
- Selected cases: 4 unique
- Case-profile executions: 4 (3 pass, 1 non-pass)
- Expected-error executions: 4 (wrong error code: 1; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `expected-error` (4)
- Executions with assertion coverage: 4 of 4
- Limitations: Selected XSLT 2.0 cases pass; one selected format-number case reports a different error code than the catalog requires (disposition `xslt20-format-number-error-taxonomy`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt20` | `match/match-085` | `pass (expected XTSE0340; got XTSE0340)` | - |
| `xslt20` | `match/match-086` | `pass (expected XTSE0340; got XTSE0340)` | - |
| `xslt20` | `function/function-1023` | `pass (expected XPST0017; got XPST0017)` | - |
| `xslt20` | `format-number/format-number-057` | `wrong-error-code (expected XTDE1310; got FODF1310)` | `xslt20-format-number-error-taxonomy` |

#### XSLT 1.0 processing

- Status: `partial`
- Profiles: `xslt10`
- Reference: <https://www.w3.org/TR/xslt>
- Selected cases: 4 unique
- Case-profile executions: 4 (3 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (3)
- Executions with assertion coverage: 3 of 4
- Limitations: Selected XSLT 1.0 cases pass; one selected case is non-passing because the declared xslt10 profile excludes an XSLT 2.0 instruction (disposition `xslt10-profile-excludes-xslt-2-0-instructions`). That is a declared profile non-goal, not a measured XSLT 1.0 defect.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt10` | `apply-templates/conflict-resolution-0102a` | `pass` | - |
| `xslt10` | `apply-templates/conflict-resolution-0104a` | `pass` | - |
| `xslt10` | `apply-templates/conflict-resolution-0108a` | `pass` | - |
| `xslt10` | `apply-templates/conflict-resolution-1202a` | `fail` | `xslt10-profile-excludes-xslt-2-0-instructions` |

#### XPath 3.1

- Status: `partial`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xpath-31/>
- Selected cases: 4 unique
- Case-profile executions: 4 (3 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `serialization` (4)
- Executions with assertion coverage: 4 of 4
- Limitations: Selected XPath 3.1 cases pass; one selected JSON/HTML serialization case is non-passing (disposition `json-node-html-serialization`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `output/output-0701` | `pass` | - |
| `xslt30` | `output/output-0703` | `pass` | - |
| `xslt30` | `output/output-0704` | `pass` | - |
| `xslt30` | `output/output-0702` | `fail` | `json-node-html-serialization` |

#### XSD 1.1

- Status: `partial`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xmlschema11-1/>
- Selected cases: 4 unique
- Case-profile executions: 4 (3 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (1), `xpath` (2)
- Executions with assertion coverage: 3 of 4
- Limitations: Selected XSD 1.1 cases pass; one selected regex-syntax validation case is non-passing (disposition `regex-syntax-validation-residuals-xslt30`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `validation/validation-1301` | `pass` | - |
| `xslt30` | `import-schema/import-schema-164` | `pass` | - |
| `xslt30` | `type-available/type-available-0151a` | `pass` | - |
| `xslt30` | `regex-syntax/regex-syntax-0056a` | `fail` | `regex-syntax-validation-residuals-xslt30` |

#### JSON conversion functions

- Status: `supported`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xpath-functions-31/#json-functions>
- Selected cases: 4 unique
- Case-profile executions: 4 (4 pass, 0 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (2), `xpath` (2)
- Executions with assertion coverage: 4 of 4
- Limitations: All selected JSON/XML conversion cases pass. This bounded probe does not claim the full JSON function suite or schema-validated json-to-xml output.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `json-to-xml/json-to-xml-001` | `pass` | - |
| `xslt30` | `json-to-xml/json-to-xml-003` | `pass` | - |
| `xslt30` | `xml-to-json/xml-to-json-A001` | `pass` | - |
| `xslt30` | `xml-to-json/xml-to-json-A011` | `pass` | - |

#### Schema-aware processing

- Status: `partial`
- Profiles: `xslt30`, `xslt20`
- Reference: <https://www.w3.org/TR/xslt-30/#schema-aware>
- Selected cases: 4 unique
- Case-profile executions: 8 (6 pass, 2 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (4), `xpath` (4)
- Executions with assertion coverage: 8 of 8
- Limitations: Selected schema-aware cases pass in both profiles; one selected typed-match case is non-passing in both profiles (dispositions `schema-aware-typed-processing-xslt30` and `schema-aware-typed-processing-xslt20`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `as/as-0151` | `pass` | - |
| `xslt30` | `as/as-1701` | `pass` | - |
| `xslt30` | `as/as-1702` | `pass` | - |
| `xslt30` | `match/match-148` | `fail` | `schema-aware-typed-processing-xslt30` |
| `xslt20` | `as/as-0151` | `pass` | - |
| `xslt20` | `as/as-1701` | `pass` | - |
| `xslt20` | `as/as-1702` | `pass` | - |
| `xslt20` | `match/match-148` | `fail` | `schema-aware-typed-processing-xslt20` |

#### Serialization

- Status: `partial`
- Profiles: `xslt30`, `xslt20`
- Reference: <https://www.w3.org/TR/xslt-xquery-serialization-31/>
- Selected cases: 4 unique
- Case-profile executions: 8 (7 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `serialization` (7)
- Executions with assertion coverage: 7 of 8
- Limitations: Selected serialization cases pass in both profiles; one selected character-map case is non-passing in xslt20 (disposition `xslt20-native-profile-excludes-xpath-3-0-syntax`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `select/select-0701` | `pass` | - |
| `xslt30` | `select/select-6101` | `pass` | - |
| `xslt30` | `character-map/character-map-001` | `pass` | - |
| `xslt30` | `character-map/character-map-026` | `pass` | - |
| `xslt20` | `select/select-0701` | `pass` | - |
| `xslt20` | `select/select-6101` | `pass` | - |
| `xslt20` | `character-map/character-map-001` | `pass` | - |
| `xslt20` | `character-map/character-map-026` | `fail` | `xslt20-native-profile-excludes-xpath-3-0-syntax` |

#### Higher-order functions

- Status: `partial`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xpath-functions-31/#higher-order-functions>
- Selected cases: 4 unique
- Case-profile executions: 4 (3 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xpath` (3)
- Executions with assertion coverage: 3 of 4
- Limitations: Selected higher-order-function cases pass; one selected deep-recursion case is non-passing (disposition `deep-recursion-resource-limit`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `expand-text/cvt-014` | `pass` | - |
| `xslt30` | `accumulator/accumulator-065` | `pass` | - |
| `xslt30` | `accumulator/accumulator-066` | `pass` | - |
| `xslt30` | `higher-order-functions/higher-order-functions-068` | `fail` | `deep-recursion-resource-limit` |

#### Dynamic evaluation

- Status: `partial`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xslt-30/#element-evaluate>
- Selected cases: 4 unique
- Case-profile executions: 4 (3 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (2), `xpath` (1)
- Executions with assertion coverage: 3 of 4
- Limitations: Selected xsl:evaluate cases pass; one selected dynamic-evaluation case is non-passing (disposition `evaluate-residuals`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `evaluate/evaluate-001` | `pass` | - |
| `xslt30` | `evaluate/evaluate-002` | `pass` | - |
| `xslt30` | `evaluate/evaluate-003` | `pass` | - |
| `xslt30` | `evaluate/evaluate-015` | `fail` | `evaluate-residuals` |

#### Backwards compatibility

- Status: `partial`
- Profiles: `xslt30`, `xslt20`
- Reference: <https://www.w3.org/TR/xslt-30/#backwards-compatibility>
- Selected cases: 4 unique
- Case-profile executions: 8 (7 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (7)
- Executions with assertion coverage: 7 of 8
- Limitations: Selected backwards-compatibility cases pass in xslt30 and xslt20; one selected format-number case is non-passing in xslt20 (disposition `xslt20-native-profile-function-surface`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `avt/avt-1203` | `pass` | - |
| `xslt30` | `select/select-3301` | `pass` | - |
| `xslt30` | `select/select-3401` | `pass` | - |
| `xslt30` | `format-number/format-number-038` | `pass` | - |
| `xslt20` | `avt/avt-1203` | `pass` | - |
| `xslt20` | `select/select-3301` | `pass` | - |
| `xslt20` | `select/select-3401` | `pass` | - |
| `xslt20` | `format-number/format-number-038` | `fail` | `xslt20-native-profile-function-surface` |

#### DTD handling

- Status: `partial`
- Profiles: `xslt30`, `xslt20`, `xslt10`
- Reference: <https://www.w3.org/TR/xml/#dt-doctype>
- Selected cases: 4 unique
- Case-profile executions: 12 (9 pass, 3 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (6), `xpath` (3)
- Executions with assertion coverage: 9 of 12
- Limitations: Selected DTD-backed cases pass in all three profiles; one selected external-entity case is non-passing in all three profiles (dispositions `external-entities-not-retrieved-xslt30`, `external-entities-not-retrieved-xslt20`, and `external-entities-not-retrieved-xslt10`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `match/match-013` | `pass` | - |
| `xslt30` | `axes/axes-197` | `pass` | - |
| `xslt30` | `id/id-004` | `pass` | - |
| `xslt30` | `copy/copy-1301` | `fail` | `external-entities-not-retrieved-xslt30` |
| `xslt20` | `match/match-013` | `pass` | - |
| `xslt20` | `axes/axes-197` | `pass` | - |
| `xslt20` | `id/id-004` | `pass` | - |
| `xslt20` | `copy/copy-1301` | `fail` | `external-entities-not-retrieved-xslt20` |
| `xslt10` | `match/match-013` | `pass` | - |
| `xslt10` | `axes/axes-197` | `pass` | - |
| `xslt10` | `id/id-004` | `pass` | - |
| `xslt10` | `copy/copy-1301` | `fail` | `external-entities-not-retrieved-xslt10` |

#### Namespace axis

- Status: `partial`
- Profiles: `xslt30`, `xslt20`, `xslt10`
- Reference: <https://www.w3.org/TR/xpath-31/#axes>
- Selected cases: 4 unique
- Case-profile executions: 12 (9 pass, 3 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xml` (12)
- Executions with assertion coverage: 12 of 12
- Limitations: Selected namespace-axis cases pass in all three profiles; one selected case is non-passing in all three profiles and remains unclassified in the checked-in dispositions.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `axes/axes-164` | `pass` | - |
| `xslt30` | `axes/axes-166` | `pass` | - |
| `xslt30` | `axes/axes-170` | `pass` | - |
| `xslt30` | `axes/axes-052` | `fail` | unclassified |
| `xslt20` | `axes/axes-164` | `pass` | - |
| `xslt20` | `axes/axes-166` | `pass` | - |
| `xslt20` | `axes/axes-170` | `pass` | - |
| `xslt20` | `axes/axes-052` | `fail` | unclassified |
| `xslt10` | `axes/axes-164` | `pass` | - |
| `xslt10` | `axes/axes-166` | `pass` | - |
| `xslt10` | `axes/axes-170` | `pass` | - |
| `xslt10` | `axes/axes-052` | `fail` | unclassified |

#### Disabling output escaping

- Status: `partial`
- Profiles: `xslt30`, `xslt20`, `xslt10`
- Reference: <https://www.w3.org/TR/xslt-30/#disable-output-escaping>
- Selected cases: 2 unique
- Case-profile executions: 6 (5 pass, 1 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `serialization` (5)
- Executions with assertion coverage: 5 of 6
- Limitations: One selected case passes in all three profiles; one selected case passes in xslt30 and xslt20 but is non-passing in xslt10 (disposition `xslt10-profile-excludes-xslt-2-0-instructions`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `bug/bug-3201` | `pass` | - |
| `xslt30` | `bug/bug-1203` | `pass` | - |
| `xslt20` | `bug/bug-3201` | `pass` | - |
| `xslt20` | `bug/bug-1203` | `pass` | - |
| `xslt10` | `bug/bug-3201` | `pass` | - |
| `xslt10` | `bug/bug-1203` | `fail` | `xslt10-profile-excludes-xslt-2-0-instructions` |

#### Built-in derived types

- Status: `supported`
- Profiles: `xslt30`, `xslt20`
- Reference: <https://www.w3.org/TR/xmlschema-2/#built-in-derived>
- Selected cases: 3 unique
- Case-profile executions: 6 (6 pass, 0 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `xpath` (6)
- Executions with assertion coverage: 6 of 6
- Limitations: All selected built-in-derived-type cases pass in both profiles; this is a bounded probe, not a full conformance claim.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `as/as-0143` | `pass` | - |
| `xslt30` | `as/as-0144` | `pass` | - |
| `xslt30` | `as/as-0145` | `pass` | - |
| `xslt20` | `as/as-0143` | `pass` | - |
| `xslt20` | `as/as-0144` | `pass` | - |
| `xslt20` | `as/as-0145` | `pass` | - |

#### HTML4 output

- Status: `partial`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xslt-30/#HTML-output>
- Selected cases: 3 unique
- Case-profile executions: 3 (2 pass, 1 non-pass)
- Expected-error executions: 1 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `expected-error` (1), `serialization` (2)
- Executions with assertion coverage: 3 of 3
- Limitations: Two selected HTML4 cases pass; one selected JSON-node HTML serialization case is non-passing in xslt30 (disposition `json-node-html-serialization`). Evidence covers xslt30 only.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `output/output-0195` | `pass (expected SERE0014; got SERE0014)` | - |
| `xslt30` | `result-document/result-document-0235` | `pass` | - |
| `xslt30` | `result-document/result-document-1402` | `fail` | `json-node-html-serialization` |

#### HTML5 output

- Status: `partial`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xslt-xquery-serialization-31/#HTML-output>
- Selected cases: 3 unique
- Case-profile executions: 3 (1 pass, 2 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 0 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: `serialization` (2)
- Executions with assertion coverage: 2 of 3
- Limitations: One selected HTML5 case passes; two selected cases are non-passing in xslt30 (dispositions `default-html-version-applicability` and `json-node-html-serialization`).

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `output/output-0195b` | `pass` | - |
| `xslt30` | `output/output-0195a` | `fail` | `default-html-version-applicability` |
| `xslt30` | `result-document/result-document-1402b` | `fail` | `json-node-html-serialization` |

#### XML 1.1

- Status: `unsupported`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xml11/>
- Selected cases: 2 unique
- Case-profile executions: 2 (0 pass, 2 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 2 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: none
- Executions with assertion coverage: 0 of 2
- Limitations: The selected XML 1.1 cases report unsupported-feature in xslt30; XML 1.1 documents are outside the declared profile.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `xml-to-json/xml-to-json-D015` | `unsupported-feature` | unclassified |
| `xslt30` | `xml-to-json/xml-to-json-D017` | `unsupported-feature` | unclassified |

#### Stylesheet processing instructions

- Status: `unsupported`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xslt-30/#stylesheet-processing-instruction>
- Selected cases: 2 unique
- Case-profile executions: 2 (0 pass, 2 non-pass)
- Expected-error executions: 0 (wrong error code: 0; unexpected errors: 0)
- Outcome executions: 0 timeout, 0 adapter-gap, 2 unsupported-feature, 0 not-applicable, 0 corpus-dispute
- Assertion families exercised: none
- Executions with assertion coverage: 0 of 2
- Limitations: The selected embedded-stylesheet cases report unsupported-feature in xslt30; stylesheet processing instructions are outside the declared profile.

| Profile | Case | Outcome | Disposition |
| --- | --- | --- | --- |
| `xslt30` | `embedded-stylesheet/embedded-stylesheet-001` | `unsupported-feature` | unclassified |
| `xslt30` | `embedded-stylesheet/embedded-stylesheet-002` | `unsupported-feature` | unclassified |

#### Streaming

- Status: `optional-not-claimed`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xslt-30/#streaming>
- Selected cases: none
- Case-profile executions: none
- Limitations: Streaming is explicitly outside the non-streaming declared profile; no streaming case is claimed.

#### Streaming fallback

- Status: `optional-not-claimed`
- Profiles: `xslt30`
- Reference: <https://www.w3.org/TR/xslt-30/#streaming-fallback>
- Selected cases: none
- Case-profile executions: none
- Limitations: Streaming fallback is outside the non-streaming declared profile; no fallback case is claimed.
