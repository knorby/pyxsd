# SVRL conformance fixture

`svrl.rnc` is the official ISO/IEC 19757-3 SVRL RELAX NG compact grammar,
copied verbatim (including its ISO/IEC 2019 permission notice) from:

- Repository: `https://github.com/Schematron/schema`
- Path: `svrl.rnc`
- Commit: `755d9af4c3f7e3948caa1649dd095186f1f94433`
- Retrieved: 2026-11-29

The file is used offline by `tests/schematron/test_svrl.py` to validate
emitted SVRL with pyxsd's native RELAX NG support. It is not modified.

`svrl-2025.rnc` is the corresponding ISO/IEC 19757-3:2025 SVRL grammar from
commit `f12483d056f97feac7630dea1949449d72741271`, with its permission notice
in `svrl-2025.LICENSE` and full provenance in `svrl-2025.SOURCE.md`. The
current tests validate normal and explicit-error output against that 2025
fixture; `svrl.rnc` remains as the 2016 reference copy.
