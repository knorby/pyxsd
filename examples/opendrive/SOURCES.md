# OpenDRIVE example sources

The OpenDRIVE examples use the installed `pyxsd-catalog` distribution's verified resources.
[`sources.toml`](sources.toml) selects the schema closure and sample
network records; the catalog manifest
(`src/pyxsd_catalog/opendrive/manifests/schema.toml` in the `pyxsd-catalog` repository) supplies the origin
URLs, revisions, SHA-256 digests, licenses, and roles. `download_sources.py`
fetches the pinned files into the catalog cache, which defaults to the same
location as the `pyxsd` CLI cache and can be selected through catalog settings
or the family `CACHE_ROOT` override. Subsequent example runs reuse verified
content offline. The upstream files are not committed to this repository.

## Attribution and redistribution stance

| Section | Origin | License | Redistributed by this repo? |
| --- | --- | --- | --- |
| `opendrive-schema` | ASAM OpenDRIVE XSDs via [asam-ev/qc-opendrive](https://github.com/asam-ev/qc-opendrive) @ `8baf0a5ccd8d7867427d66c874d713af1d8e3491` | MPL-2.0; © ASAM e.V. | No — download-only |
| `opendrive-data` | [carla-simulator/opendrive-test-files](https://github.com/carla-simulator/opendrive-test-files) @ `5929b67cc414b611b701ad251fe1e6d30f465bba` (MIT), [esmini](https://github.com/esmini/esmini) `resources/xodr` @ `d1d4423bf1104473840f59855a3b12bd6618a170` (MPL-2.0) | MIT / MPL-2.0 | No — download-only |

## Verbatim license evidence

### ASAM (OpenDRIVE schemas)

From `asam-ev/qc-opendrive` `LICENSE`:

> Mozilla Public License Version 2.0
> Copyright (C) 2024 ASAM e.V.

ASAM's own repository redistributes the per-version OpenDRIVE XSDs under
MPL-2.0; pulling from there means ASAM is the redistributor. MPL-2.0 is
file-level copyleft — another reason these files are fetched, not
committed.

### CARLA (OpenDRIVE sample networks)

From `opendrive-test-files` `LICENSE`:

> MIT License
> Copyright (c) 2019 Computer Vision Center (CVC) at the Universitat
> Autonoma de Barcelona (UAB).

### esmini (OpenDRIVE sample networks)

Repository license: Mozilla Public License 2.0 (GitHub API
`"spdx_id": "MPL-2.0"`). The specific `.xodr` files used here are fetched
from the pinned revision with their digests recorded.

## Data hygiene

- Instance documents are real upstream content: the CARLA and esmini
  networks are simulator test roads, not personal data.
- The catalog verifies downloaded and cached bytes against the same pinned
  digests on every fetch and read. A digest mismatch stops the operation
  rather than proceeding with unverified content.
