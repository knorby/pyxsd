# pyxsd-catalog

Declarative TOML catalog manifests for [pyxsd](https://github.com/knorby/pyxsd).

This distribution ships catalog manifest data only. It contains no processing
engine, provider adapter, executable domain code, or upstream resource
archives.

## Entry point

A consumer discovers these manifests through the `pyxsd.catalog` entry point
group:

- group: `pyxsd.catalog`
- name: `official`
- value: `pyxsd_catalog.manifests`

The value names the package that holds the manifests; every immediate `*.toml`
resource in that package is one manifest.

## Compatibility contract

`catalog_version`, `namespace`, and `manifest_revision` in each manifest are
the compatibility contract. The distribution version is informational
provenance only and does not version the manifest contract.
