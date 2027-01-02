# Offline XInclude inputs

- `xinclude-1.0.tar.gz`: [W3C XInclude Test Suite, 2006-09-27][suite10].
- `xinclude-1.1.tar.gz`: [W3C XInclude repository at
  `1c1e2e3f3763ecef4732d46ae8c1e5ef83f13415`][suite11].
- `docbook.rng.gz` and `docbookxi.rng.gz`: [DocBook 5.2 RELAX NG grammars][docbook],
  compressed without modifying the upstream XML or embedded license.

The archives retain the original suite layout, XML descriptors, DTD, and
attribution. See the [W3C test suite process][process] for contribution
terms and the [W3C document license][license]. The test checks digests
before reading the inputs; it neither extracts archive members to disk nor
resolves the descriptor's external DTD. The DocBook digests refer to the
uncompressed bytes served by the CDN.

The 1.0 slice includes 12 conformance cases and one host-policy control:
`harold-55` cannot reach its expected result because a transitive resource
has an external `DOCTYPE`, which the XInclude parser floor rejects.

The 1.1 slice includes four specification cases, the explicit-endian
`imaq-pex6-04` case, and six annotation cases (`ndw-01`–`06`).
The annotation suite's expected documents omit generated
`xml:base`; the test compares the other Infoset properties and asserts the
imported chapter's effective base separately. `ndw-08` and `ndw-09` name
the short `chap1.xml`, while their expected text comes from `data.txt`
with different range conventions. Separate controls check the original
clipped range and the bundled poem with zero-based half-open offsets.
`ndw-07` uses a CSV-specific processor and is outside the supported profile.
These slices do not establish a pass rate for either full suite.

[suite10]: https://www.w3.org/XML/Test/XInclude/XIncl20060927.tar.gz
[suite11]: https://github.com/w3c/xinclude/tree/1c1e2e3f3763ecef4732d46ae8c1e5ef83f13415
[docbook]: https://cdn.docbook.org/schema/5.2/rng/
[process]: https://www.w3.org/XML/Test/XInclude/Conformance-Process.html
[license]: https://www.w3.org/copyright/document-license/
