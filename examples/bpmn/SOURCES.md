# BPMN example sources

The BPMN examples use the installed `pyxsd-catalog` distribution's verified resources.
[`sources.toml`](sources.toml) selects the schema closure and sample
records; the catalog manifest (`src/pyxsd_catalog/bpmn/manifests/schema.toml` in the `pyxsd-catalog` repository)
supplies the origin URLs, revisions, SHA-256 digests, licenses, and roles.
`download_sources.py` fetches the pinned files into the catalog cache, which
defaults to the same location as the `pyxsd` CLI cache and can be selected
through catalog settings or the family `CACHE_ROOT` override. Subsequent
example runs reuse verified content offline.

## Attribution and redistribution stance

| Section | Origin | License | Redistributed by this repo? |
| --- | --- | --- | --- |
| `bpmn-schema` | OMG BPMN 2.0 XSDs via the [Camunda mirror](https://github.com/camunda/camunda-bpm-platform) @ `ee4826e5e76c2348a1510ef46a2f4ccd3b080e48` | Apache-2.0 (mirror); schemas © Object Management Group | No — download-only |
| `bpmn-data` | [bpmn-js-examples](https://github.com/bpmn-io/bpmn-js-examples) @ `e6a99f5c6741599476859c65c6c05a17e2186ae5`, [bpmn-js](https://github.com/bpmn-io/bpmn-js) @ `e7b7435ed60f662b3d80caaefe5dccba5d3a4c75` | MIT | No — download-only |

## Verbatim license evidence

### bpmn.io (BPMN diagrams)

`bpmn-js` ships an MIT `LICENSE`; `bpmn-js-examples` states MIT in its
README. The Camunda schema mirror is Apache-2.0; the BPMN 2.0 XSDs
themselves are © Object Management Group — OMG's own site terms do not
clearly permit redistribution, which is why the mirror (where Apache-2.0
applies to the repository contents) is the pinned origin and the files
are still never committed.

## Data hygiene

- Instance documents are real upstream content: the bpmn.io diagrams
  are demo fixtures, not personal data.
- The catalog verifies downloaded and cached bytes against the same pins.
  A digest mismatch stops the operation.
