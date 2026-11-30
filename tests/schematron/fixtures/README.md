# SVRL conformance fixture

`svrl.rnc` is the official ISO/IEC 19757-3 SVRL RELAX NG compact grammar,
copied verbatim (including its ISO/IEC 2019 permission notice) from:

- Repository: `https://github.com/Schematron/schema`
- Path: `svrl.rnc`
- Commit: `755d9af4c3f7e3948caa1649dd095186f1f94433`
- SHA-256: `ce96eaed89ec4894a5966a7cc2fc5382adf0dd9ecefc15bb3da18f708a9295d7`
- Retrieved: 2026-11-29

The file is used offline by `tests/schematron/test_svrl.py` to validate
emitted SVRL with pyxsd's native RELAX NG support. It is not modified.

`svrl-2025.rnc` is the corresponding ISO/IEC 19757-3:2025 SVRL grammar from
commit `f12483d056f97feac7630dea1949449d72741271`, with its permission notice
in `svrl-2025.LICENSE` and full provenance in `svrl-2025.SOURCE.md`. The
tests validate every report against that 2025 fixture, reports built from
2016 constructs only against `svrl.rnc` as well, and explicit-error output
(`svrl:error`, a 2025 element) against the 2025 fixture only.
