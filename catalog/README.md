# pyxsd-catalog

Declarative TOML catalog manifests for [pyxsd](https://github.com/knorby/pyxsd).

This distribution ships catalog manifest data and the provider adapters that
implement its transforms. It contains no processing engine, executable domain
code, or upstream resource archives. Importing the base package loads only
the manifests; adapters and their optional renderer dependencies are loaded
lazily through provider discovery.

The `reportlab` and `weasyprint` extras (combined as `xrechnung`) provide
the optional PDF renderers used by the XRechnung adapters.

## Entry points

A consumer discovers these manifests through the `pyxsd.catalog` entry point
group:

- group: `pyxsd.catalog`
- name: `official`
- value: `pyxsd_catalog.manifests`

The value names the package that holds the manifests; every immediate `*.toml`
resource in that package is one manifest.

The provider adapters are discovered through the `pyxsd.providers` group
under the short names `xhtml-resources`, `weasyprint`, and
`xrechnung-reportlab`, matching the `entry_point` names recorded in
`providers.toml`.

## Compatibility contract

`catalog_version`, `namespace`, and `manifest_revision` in each manifest are
the compatibility contract. The distribution version is informational
provenance only and does not version the manifest contract.
