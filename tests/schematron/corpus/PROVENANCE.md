# Pinned SchXslt conformance suite

These files are vendored test inputs for the native ISO Schematron engine.
They are not part of the published package and are excluded from source
distributions and Ruff's source scan.

## Upstream source

- Repository: <https://github.com/rkottmann/schxslt-testsuite>
- Pinned commit: `4b695a611d2d82506295ef86878b7072909575c0`
- Suite manifest:
  <https://github.com/rkottmann/schxslt-testsuite/blob/4b695a611d2d82506295ef86878b7072909575c0/testsuite/testsuite.xml>
- Case files:
  <https://github.com/rkottmann/schxslt-testsuite/tree/4b695a611d2d82506295ef86878b7072909575c0/testsuite/tests>
- License source:
  <https://github.com/rkottmann/schxslt-testsuite/blob/4b695a611d2d82506295ef86878b7072909575c0/LICENSE>

`LICENSE` is a verbatim copy of the upstream MIT license,
Copyright (c) 2019, 2020 David Maus.

## Integrity

`SHA256SUMS` records the checksums of the manifest, the license, and every
canonical case file. Verify with:

```bash
cd tests/schematron/corpus
shasum -a 256 -c SHA256SUMS
```

The canonical files are never rewritten. The harness materializes derived
documents beneath the gitignored `.cases/` directory, one directory per case.

## Case format and inventory

The pinned manifest lists 27 `testcase` entries. Each case is one XML
document with an `expectValid` attribute, one primary instance document, any
secondary documents, one or more Schematron schema elements, and optional
SVRL XPath expectations. The harness selects the schema for its binding
(`xslt` by default), serializes the selected schema and every document under
`.cases/<case-id>/`, validates the primary document, and compares native
validity and the requested SVRL structure.

The case data was authored before the upstream Java runner was reworked. In
particular, six cases request SVRL structure and two of those expectations
(`svrl-value-of`, `svrl-name-path`) select nodes that the case's own document
does not contain under the rule context. Those expectations are adjudicated
explicitly in `dispositions.toml` against the ISO requirement that
`sch:value-of/@select` and `sch:name/@path` are evaluated with the rule
context as focus; the canonical case files stay untouched.

Twelve cases declare `expectValid="false"` while their selected schema
contains only `sch:report` checks. A report firing is not a failed assertion,
so ISO/IEC 19757-3:2025 clause 3.25 ("valid") makes those instances valid.
Each of those cases records that standards-based verdict in
`dispositions.toml`; none is silently accepted from upstream metadata.
