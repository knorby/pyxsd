# SVRL conformance fixture

`svrl.rnc` is the official ISO/IEC 19757-3 SVRL RELAX NG compact grammar,
copied verbatim (including its ISO/IEC 2019 permission notice) from:

- Repository: `https://github.com/Schematron/schema`
- Path: `svrl.rnc`
- Commit: `755d9af4c3f7e3948caa1649dd095186f1f94433`
- Retrieved: 2026-11-29

The file is used offline by `tests/schematron/test_svrl.py` to validate
emitted SVRL with pyxsd's native RELAX NG support. It is not modified.
