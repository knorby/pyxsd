"""Explicit installation of version-matched release bundles."""

from __future__ import annotations

import importlib.resources
import io
import json
import subprocess
from dataclasses import FrozenInstanceError, fields
from hashlib import sha256

import pytest
from tests.catalog.test_formula_bundles import (
    ALL_RESOURCE_IDS,
    FORMULA,
    MAIN_XSD,
    PROFILE_XSD,
    PROFILE_XSD_ID,
    ZIP_ID,
    allow,
    assert_sentinel_usable,
    cache_objects,
    fresh_store_with_sentinel,
    manifest_text,
    seed,
)
from tests.catalog.test_formula_bundles import (
    catalog as catalog,
)
from tests.catalog.test_formula_bundles import (
    store as store,
)
from tests.catalog.test_policy import Transport
from tests.test_remote_policy import Resolver, response
from tests.test_remote_policy import (
    _no_real_network as _no_real_network,
)

import pyxsd.catalog as api
from pyxsd import pipeline_cli
from pyxsd.catalog import (
    BundleError,
    Catalog,
    CatalogId,
    CatalogResourcePolicy,
    FetchMode,
    FormulaPreflight,
    FormulaRecord,
    ManifestProvenance,
    PackageCatalogSource,
    PackageLocator,
    ReleaseAsset,
    ReleaseIndex,
    ResourceCache,
    ResourceUnavailable,
    VerifiedResourceStore,
    build_bundle,
    import_bundle,
    install_bundle,
    load_release_index,
    release_url,
    resolve_formula,
)
from pyxsd.catalog import bundles as bundle_module
from pyxsd.catalog import release as release_module
from pyxsd.providers import ProviderRegistry
from pyxsd.remote import RemoteLimits, RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

ORIGIN = "https://a.example/releases"
TAG = "v1.2.3"
ASSET_NAME = "pyxsd-catalog-bundle-formula-1.2.3.tar.zst"
RELEASE_URL = f"{ORIGIN}/{TAG}/{ASSET_NAME}"
OTHER_URL = "https://b.example/stolen.tar.zst"
MAX_RELEASE_BYTES = 1024 * 1024


class FakeTree:
    """A package resource tree without a filesystem path (see test_sources)."""

    def __init__(self, name, data=None, children=()):
        self.name = name
        self._data = data
        self._children = {child.name: child for child in children}

    def joinpath(self, *parts):
        node = self
        for part in parts:
            node = node._children.get(part, FakeTree(part))
        return node

    def iterdir(self):
        return iter(self._children.values())

    def is_file(self):
        return self._data is not None

    def open(self, mode="r"):
        assert mode == "rb"
        return io.BytesIO(self._data)


def install_tree(monkeypatch, tree):
    def files(anchor):
        return tree

    monkeypatch.setattr(importlib.resources, "files", files)
    return tree


def release_tree(release_bytes):
    return FakeTree(
        "demo_pkg",
        children=[FakeTree("release.json", release_bytes)],
    )


def formula_record(*, distribution_version=None):
    provenance = ManifestProvenance(
        "package:demo_pkg:core.toml",
        sha256="0" * 64,
        manifest_revision="7",
        manifest_id="demo/core",
        package=PackageLocator("demo_pkg"),
        distribution_version=distribution_version,
    )
    return FormulaRecord(
        "demo",
        "bundle-formula",
        "1",
        input="format/bar-xml@1",
        output="format/foo@1",
        provenance=provenance,
    )


def asset_document(**overrides):
    asset = {"name": ASSET_NAME, "sha256": "a" * 64, "size": 123}
    asset.update(overrides)
    return asset


def release_document(**overrides):
    document = {
        "version": 1,
        "tag": TAG,
        "origin": ORIGIN,
        "assets": {FORMULA: asset_document()},
    }
    document.update(overrides)
    return document


def release_bytes(**overrides):
    return json.dumps(release_document(**overrides)).encode("utf-8")


def load_from(monkeypatch, raw, record=None):
    install_tree(monkeypatch, release_tree(raw))
    return load_release_index(record if record is not None else formula_record())


def bundle_manifest_text():
    text = (
        manifest_text()
        .replace(
            'guarantees = ["keeps-values"]\n\n[formulas.bundle-formula.resources]',
            'guarantees = ["keeps-values"]\nrequirements = ["requirement/bundle-data@1"]\n\n'
            "[formulas.bundle-formula.resources]",
        )
        .replace(
            "[formulas.bundle-formula.resources]",
            '[requirements.bundle-data]\nrevision = "1"\nlayer = "data"\nkind = "bundle"\n'
            'requires = { formula = "formula/bundle-formula@1" }\n'
            'setup = { summary = "Import the bundle." }\n\n'
            "[formulas.bundle-formula.resources]",
        )
    )
    assert text != manifest_text()
    return text


def package_catalog(
    monkeypatch,
    *,
    bundle_bytes=b"",
    tag=TAG,
    origin=ORIGIN,
    asset_overrides=None,
    include_asset=True,
    distribution_version=None,
    manifest=None,
):
    asset = {
        "name": ASSET_NAME,
        "sha256": sha256(bundle_bytes).hexdigest(),
        "size": len(bundle_bytes),
    }
    if asset_overrides is not None:
        asset.update(asset_overrides)
    document = {
        "version": 1,
        "tag": tag,
        "origin": origin,
        "assets": {FORMULA: asset} if include_asset else {},
    }
    tree = FakeTree(
        "demo_pkg",
        children=[
            FakeTree(
                "core.toml",
                manifest_text().encode("utf-8") if manifest is None else manifest,
            ),
            FakeTree("release.json", json.dumps(document).encode("utf-8")),
        ],
    )
    install_tree(monkeypatch, tree)
    kwargs = {}
    if distribution_version is not None:
        kwargs = {
            "distribution": "demo-dist",
            "distribution_version": distribution_version,
            "entry_point": "official",
        }
    return Catalog.load([PackageCatalogSource("demo_pkg", **kwargs)])


def make_bundle_bytes(tmp_path, catalog, store):
    seed(catalog, store)
    destination = tmp_path / "release-bundle.tar.zst"
    build_bundle(resolve_formula(catalog, FORMULA), store, destination, catalog=catalog)
    return destination.read_bytes()


def on_demand_policy(catalog, store, transport, **remote_kwargs):
    remote = RemoteResourcePolicy(transport=transport, resolver=Resolver(), **remote_kwargs)
    return CatalogResourcePolicy(catalog, remote, store=store, fetch_mode=FetchMode.ON_DEMAND)


def fresh_store(tmp_path, name="install-cache"):
    return VerifiedResourceStore(ResourceCache(tmp_path / name))


# -- release index parsing -----------------------------------------------------


def test_release_index_valid_sorted_and_immutable(monkeypatch):
    other = "catalog:demo/formula/aaa@1"
    document = release_document(
        assets={
            FORMULA: asset_document(),
            other: asset_document(name="aaa.tar.zst", sha256="b" * 64, size=1),
        }
    )
    raw = json.dumps(document).encode("utf-8")
    index = load_from(monkeypatch, raw)
    assert isinstance(index, ReleaseIndex)
    assert (index.version, index.tag, index.origin) == (1, TAG, ORIGIN)
    assert list(index.assets) == [other, FORMULA]
    assert index.assets[FORMULA] == ReleaseAsset(ASSET_NAME, "a" * 64, 123)
    assert index.assets[other].name == "aaa.tar.zst"
    with pytest.raises(TypeError):
        index.assets[FORMULA] = ReleaseAsset(ASSET_NAME, "c" * 64, 1)  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        index.tag = "v9"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        index.assets[FORMULA].size = 5  # type: ignore[misc]


@pytest.mark.parametrize(
    ("distribution_version", "tag"),
    [("1.2.3", "v1.2.3"), ("1.2.3", "1.2.3"), (None, "v1.2.3")],
)
def test_release_index_tag_matches_distribution_version(monkeypatch, distribution_version, tag):
    index = load_from(
        monkeypatch,
        release_bytes(tag=tag),
        formula_record(distribution_version=distribution_version),
    )
    assert index is not None and index.tag == tag


def test_release_index_tag_version_mismatch_names_both(monkeypatch):
    with pytest.raises(BundleError) as caught:
        load_from(
            monkeypatch,
            release_bytes(tag="v1.2.3"),
            formula_record(distribution_version="9.9.9"),
        )
    message = str(caught.value)
    assert "v1.2.3" in message and "9.9.9" in message


def _doc_without(key, **overrides):
    document = release_document(**overrides)
    del document[key]
    return json.dumps(document).encode("utf-8")


MALFORMED = [
    (
        "duplicate-root-key",
        b'{"version": 1, "version": 1, "tag": "v1.2.3",'
        b' "origin": "https://a.example/releases", "assets": {}}',
        "repeats key",
    ),
    (
        "duplicate-formula-id",
        (
            '{"version": 1, "tag": "v1.2.3", "origin": "https://a.example/releases",'
            f' "assets": {{"{FORMULA}": {{"name": "{ASSET_NAME}", "sha256": "{"a" * 64}",'
            f' "size": 1}}, "{FORMULA}": {{"name": "{ASSET_NAME}", "sha256": "{"b" * 64}",'
            ' "size": 2}}}}'
        ).encode(),
        "repeats key",
    ),
    ("root-array", b"[]", "must be a JSON object"),
    ("root-string", b'"release"', "must be a JSON object"),
    ("invalid-json", b"not json", "not valid JSON"),
    ("invalid-utf8", b"\xff\xfe{}", "not valid UTF-8"),
    (
        "json-constant",
        b'{"version": NaN, "tag": "v1", "origin": "https://a.example/r", "assets": {}}',
        "contains NaN",
    ),
    ("missing-origin", _doc_without("origin"), "keys"),
    ("extra-root-key", release_bytes(surprise=True), "keys"),
    ("version-two", release_bytes(version=2), "unsupported release index version"),
    ("version-string", release_bytes(version="1"), "unsupported release index version"),
    ("version-bool", release_bytes(version=True), "unsupported release index version"),
    ("tag-blank", release_bytes(tag=""), "release tag"),
    ("tag-space", release_bytes(tag="v1 2"), "release tag"),
    ("tag-slash", release_bytes(tag="v1/2"), "release tag"),
    ("tag-backslash", release_bytes(tag="v1\\2"), "release tag"),
    ("tag-dotdot", release_bytes(tag="v1..2"), "release tag"),
    ("tag-latest", release_bytes(tag="latest"), "release tag"),
    ("tag-nonstring", release_bytes(tag=7), "release tag"),
    ("origin-http", release_bytes(origin="http://a.example/releases"), "release origin"),
    ("origin-userinfo", release_bytes(origin="https://user@a.example/releases"), "release origin"),
    (
        "origin-query",
        release_bytes(origin="https://a.example/releases?x=1"),
        "release origin",
    ),
    (
        "origin-fragment",
        release_bytes(origin="https://a.example/releases#part"),
        "release origin",
    ),
    ("origin-no-host", release_bytes(origin="https:///releases"), "release origin"),
    (
        "origin-invalid-port",
        release_bytes(origin="https://a.example:99999/releases"),
        "release origin",
    ),
    ("origin-bad-ipv6", release_bytes(origin="https://[::1/releases"), "release origin"),
    ("origin-nonstring", release_bytes(origin=7), "release origin"),
    ("origin-blank", release_bytes(origin=" "), "release origin"),
    ("assets-list", release_bytes(assets=[]), "release assets must be a JSON object"),
    ("asset-entry-string", release_bytes(assets={FORMULA: "entry"}), "release asset for"),
    (
        "asset-extra-key",
        release_bytes(assets={FORMULA: asset_document(extra=1)}),
        "release asset for",
    ),
    (
        "asset-name-text",
        release_bytes(assets={FORMULA: asset_document(name="evil.txt")}),
        "asset name",
    ),
    (
        "asset-name-path",
        release_bytes(assets={FORMULA: asset_document(name="a/b.tar.zst")}),
        "asset name",
    ),
    (
        "asset-digest-upper",
        release_bytes(assets={FORMULA: asset_document(sha256="A" * 64)}),
        "sha256",
    ),
    (
        "asset-digest-short",
        release_bytes(assets={FORMULA: asset_document(sha256="abc")}),
        "sha256",
    ),
    (
        "asset-size-negative",
        release_bytes(assets={FORMULA: asset_document(size=-1)}),
        "size",
    ),
    (
        "asset-size-bool",
        release_bytes(assets={FORMULA: asset_document(size=True)}),
        "size",
    ),
    ("formula-malformed", release_bytes(assets={"bogus": asset_document()}), "canonical formula"),
    (
        "formula-wrong-kind",
        release_bytes(assets={"catalog:demo/resource/x@1": asset_document()}),
        "not a formula",
    ),
]


@pytest.mark.parametrize(
    ("case", "raw", "message"), MALFORMED, ids=[case for case, _, _ in MALFORMED]
)
def test_release_index_rejects_malformed_documents(monkeypatch, case, raw, message):
    with pytest.raises(BundleError, match=message):
        load_from(monkeypatch, raw)


def test_release_index_size_bound_boundary(monkeypatch):
    raw = release_bytes()
    padded = raw + b" " * (MAX_RELEASE_BYTES - len(raw))
    assert len(padded) == MAX_RELEASE_BYTES
    index = load_from(monkeypatch, padded)
    assert index is not None and index.tag == TAG
    with pytest.raises(BundleError, match="exceeds"):
        load_from(monkeypatch, padded + b" ")


def test_load_release_index_without_package_returns_none(monkeypatch):
    def forbidden(anchor):
        raise AssertionError("a local formula consulted package resources")

    monkeypatch.setattr(importlib.resources, "files", forbidden)
    in_code = FormulaRecord(
        "demo", "bundle-formula", "1", input="format/bar-xml@1", output="format/foo@1"
    )
    assert load_release_index(in_code) is None
    local = FormulaRecord(
        "demo",
        "bundle-formula",
        "1",
        input="format/bar-xml@1",
        output="format/foo@1",
        provenance=ManifestProvenance(
            "file:core.toml",
            sha256="0" * 64,
            manifest_revision="7",
            manifest_id="demo/core",
            base_directory=".",
        ),
    )
    assert load_release_index(local) is None


def test_load_release_index_missing_resource_returns_none(monkeypatch):
    tree = FakeTree(
        "demo_pkg",
        children=[FakeTree("core.toml", b'catalog_version = 1\nmanifest_id = "demo/core"\n')],
    )
    install_tree(monkeypatch, tree)
    assert load_release_index(formula_record()) is None


def test_load_release_index_missing_package_names_anchor():
    record = FormulaRecord(
        "demo",
        "bundle-formula",
        "1",
        input="format/bar-xml@1",
        output="format/foo@1",
        provenance=ManifestProvenance(
            "package:pyxsd_missing_release_pkg:core.toml",
            sha256="0" * 64,
            manifest_revision="7",
            manifest_id="demo/core",
            package=PackageLocator("pyxsd_missing_release_pkg"),
        ),
    )
    with pytest.raises(BundleError, match="pyxsd_missing_release_pkg"):
        load_release_index(record)


def test_load_release_index_unreadable_resource_names_anchor(monkeypatch):
    class BrokenTree(FakeTree):
        def open(self, mode="r"):
            raise OSError("cannot read release index")

    tree = FakeTree("demo_pkg", children=[BrokenTree("release.json", b"{}")])
    install_tree(monkeypatch, tree)
    with pytest.raises(BundleError, match="demo_pkg"):
        load_release_index(formula_record())


def test_load_release_index_rejects_wrong_type():
    with pytest.raises(TypeError, match="FormulaRecord"):
        load_release_index(object())  # type: ignore[arg-type]


# -- release URLs -----------------------------------------------------------------


def test_release_url_builds_exact_tagged_url_and_never_latest():
    asset = ReleaseAsset(ASSET_NAME, "a" * 64, 123)
    index = ReleaseIndex(1, TAG, ORIGIN + "/", {FORMULA: asset})
    by_text = release_url(index, FORMULA)
    by_id = release_url(index, CatalogId.parse(FORMULA))
    assert by_text == RELEASE_URL == by_id
    assert "latest" not in by_text


def test_release_url_quotes_tag_and_asset_name():
    asset = ReleaseAsset("a b/c.tar.zst", "a" * 64, 1)
    index = ReleaseIndex(1, "v1 2", "https://a.example/releases///", {FORMULA: asset})
    assert release_url(index, FORMULA) == "https://a.example/releases/v1%202/a%20b%2Fc.tar.zst"


def test_release_url_missing_asset_and_wrong_type():
    index = ReleaseIndex(1, TAG, ORIGIN, {})
    with pytest.raises(BundleError) as caught:
        release_url(index, FORMULA)
    assert FORMULA in str(caught.value) and TAG in str(caught.value)
    with pytest.raises(TypeError, match="formula"):
        release_url(index, 1)  # type: ignore[arg-type]


# -- installation -------------------------------------------------------------------


def test_install_downloads_exact_asset_and_matches_direct_import(
    tmp_path, catalog, store, monkeypatch
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    transport = Transport({RELEASE_URL: response(RELEASE_URL, bundle)})
    fresh = fresh_store(tmp_path)
    policy = on_demand_policy(pkg_catalog, fresh, transport)
    calls = []
    original_read = CatalogResourcePolicy.read

    def spy(self, source, *, base, purpose):
        calls.append((source, base, purpose))
        return original_read(self, source, base=base, purpose=purpose)

    monkeypatch.setattr(CatalogResourcePolicy, "read", spy)
    resolved = resolve_formula(pkg_catalog, FORMULA)
    report = install_bundle(resolved, catalog=pkg_catalog, store=fresh, policy=policy)
    assert calls == [(RELEASE_URL, None, "collection")]
    assert transport.requests == [RELEASE_URL]
    assert "latest" not in RELEASE_URL
    assert report.formula == FORMULA
    assert report.imported == (
        PROFILE_XSD_ID,
        "catalog:demo/resource/shared-a@1",
        ZIP_ID,
    )
    assert report.existing == ()

    direct_path = tmp_path / "direct.tar.zst"
    direct_path.write_bytes(bundle)
    direct_store = fresh_store(tmp_path, "direct-cache")
    direct = import_bundle(direct_path, catalog=pkg_catalog, store=direct_store)
    assert report == direct
    for resource_id in ALL_RESOURCE_IDS:
        record = pkg_catalog.get(resource_id)
        installed = fresh.cached(record, authorize=allow)
        imported = direct_store.cached(record, authorize=allow)
        assert installed is not None and imported is not None
        assert installed.read_bytes() == imported.read_bytes()

    monkeypatch.setattr(CatalogResourcePolicy, "read", original_read)
    transport.requests.clear()
    again = install_bundle(
        resolved,
        catalog=pkg_catalog,
        store=fresh,
        policy=on_demand_policy(pkg_catalog, fresh, transport),
    )
    assert again.imported == ()
    assert again.existing == tuple(ALL_RESOURCE_IDS)
    assert transport.requests == [RELEASE_URL]

    offline = CatalogResourcePolicy(
        pkg_catalog,
        RemoteResourcePolicy(transport=Transport({}), resolver=Resolver()),
        store=fresh,
    )
    assert offline.read(ZIP_ID, base=None, purpose="schema").content == MAIN_XSD
    assert offline.read(PROFILE_XSD_ID, base=None, purpose="schema").content == PROFILE_XSD


def test_install_same_origin_redirect_succeeds(tmp_path, catalog, store, monkeypatch):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    final = f"{ORIGIN}/{TAG}/final.tar.zst"
    transport = Transport(
        {
            RELEASE_URL: response(RELEASE_URL, b"", status=302, headers={"Location": final}),
            final: response(final, bundle),
        }
    )
    fresh = fresh_store(tmp_path)
    report = install_bundle(
        resolve_formula(pkg_catalog, FORMULA),
        catalog=pkg_catalog,
        store=fresh,
        policy=on_demand_policy(pkg_catalog, fresh, transport),
    )
    assert transport.requests == [RELEASE_URL, final]
    assert set(report.imported) | set(report.existing) == set(ALL_RESOURCE_IDS)


def test_install_rejects_missing_asset_before_any_fetch(tmp_path, catalog, store, monkeypatch):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle, include_asset=False)
    transport = Transport({RELEASE_URL: response(RELEASE_URL, bundle)})
    fresh = fresh_store_with_sentinel(tmp_path, pkg_catalog)
    before = cache_objects(fresh)
    with pytest.raises(BundleError) as caught:
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA),
            catalog=pkg_catalog,
            store=fresh,
            policy=on_demand_policy(pkg_catalog, fresh, transport),
        )
    assert FORMULA in str(caught.value) and TAG in str(caught.value)
    assert transport.requests == []
    assert cache_objects(fresh) == before
    assert_sentinel_usable(pkg_catalog, fresh)


def test_install_rejects_tag_version_mismatch_before_any_fetch(
    tmp_path, catalog, store, monkeypatch
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle, distribution_version="9.9.9")
    transport = Transport({RELEASE_URL: response(RELEASE_URL, bundle)})
    fresh = fresh_store(tmp_path)
    with pytest.raises(BundleError, match="does not match installed distribution version"):
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA),
            catalog=pkg_catalog,
            store=fresh,
            policy=on_demand_policy(pkg_catalog, fresh, transport),
        )
    assert transport.requests == []
    assert cache_objects(fresh) == []


def test_install_rejects_cross_origin_redirect_despite_allowed_origin(
    tmp_path, catalog, store, monkeypatch
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    transport = Transport(
        {
            RELEASE_URL: response(RELEASE_URL, b"", status=302, headers={"Location": OTHER_URL}),
            OTHER_URL: response(OTHER_URL, bundle),
        }
    )
    fresh = fresh_store_with_sentinel(tmp_path, pkg_catalog)
    before = cache_objects(fresh)
    with pytest.raises(BundleError, match="cross-origin"):
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA),
            catalog=pkg_catalog,
            store=fresh,
            policy=on_demand_policy(
                pkg_catalog, fresh, transport, allowed_origins=["https://b.example"]
            ),
        )
    assert transport.requests == [RELEASE_URL, OTHER_URL]
    assert cache_objects(fresh) == before
    assert_sentinel_usable(pkg_catalog, fresh)


def test_install_policy_denied_cross_origin_redirect_never_fetches_it(
    tmp_path, catalog, store, monkeypatch
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    transport = Transport(
        {
            RELEASE_URL: response(RELEASE_URL, b"", status=302, headers={"Location": OTHER_URL}),
            OTHER_URL: response(OTHER_URL, bundle),
        }
    )
    fresh = fresh_store_with_sentinel(tmp_path, pkg_catalog)
    before = cache_objects(fresh)
    with pytest.raises(ResourcePolicyError, match="cross-origin"):
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA),
            catalog=pkg_catalog,
            store=fresh,
            policy=on_demand_policy(pkg_catalog, fresh, transport),
        )
    assert transport.requests == [RELEASE_URL]
    assert cache_objects(fresh) == before
    assert_sentinel_usable(pkg_catalog, fresh)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"sha256": "0" * 64}, "SHA-256"),
        ({"size": 10**9}, "expected"),
    ],
    ids=["digest", "size"],
)
def test_install_rejects_mismatched_asset_before_publication(
    tmp_path, catalog, store, monkeypatch, overrides, message
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    if "size" in overrides:
        overrides = {"size": len(bundle) + 1}
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle, asset_overrides=overrides)
    transport = Transport({RELEASE_URL: response(RELEASE_URL, bundle)})
    fresh = fresh_store_with_sentinel(tmp_path, pkg_catalog)
    before = cache_objects(fresh)
    with pytest.raises(BundleError, match=message):
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA),
            catalog=pkg_catalog,
            store=fresh,
            policy=on_demand_policy(pkg_catalog, fresh, transport),
        )
    assert transport.requests == [RELEASE_URL]
    assert cache_objects(fresh) == before
    assert_sentinel_usable(pkg_catalog, fresh)


def test_install_offline_policy_requires_allow_network(tmp_path, catalog, store, monkeypatch):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    transport = Transport({RELEASE_URL: response(RELEASE_URL, bundle)})
    fresh = fresh_store(tmp_path)
    policy = CatalogResourcePolicy(
        pkg_catalog,
        RemoteResourcePolicy(transport=transport, resolver=Resolver()),
        store=fresh,
        fetch_mode=FetchMode.OFFLINE,
    )
    with pytest.raises(BundleError, match="catalog install requires --allow-network"):
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA), catalog=pkg_catalog, store=fresh, policy=policy
        )
    assert transport.requests == []
    assert cache_objects(fresh) == []


def test_install_maps_unavailable_policy_to_allow_network_guidance(
    tmp_path, catalog, store, monkeypatch
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    fresh = fresh_store(tmp_path)

    class UnavailablePolicy:
        def read(self, source, *, base, purpose):
            raise ResourceUnavailable("release host is down")

        def parse(self, data, context):
            raise AssertionError("install must not parse")

    policy = CatalogResourcePolicy(
        pkg_catalog, UnavailablePolicy(), store=fresh, fetch_mode=FetchMode.ON_DEMAND
    )
    with pytest.raises(BundleError, match="catalog install requires --allow-network"):
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA), catalog=pkg_catalog, store=fresh, policy=policy
        )
    assert cache_objects(fresh) == []


def test_install_local_catalog_reports_import_and_fetch_guidance(
    tmp_path, catalog, store, monkeypatch
):
    make_bundle_bytes(tmp_path, catalog, store)
    transport = Transport({})
    fresh = fresh_store(tmp_path)
    with pytest.raises(BundleError) as caught:
        install_bundle(
            resolve_formula(catalog, FORMULA),
            catalog=catalog,
            store=fresh,
            policy=on_demand_policy(catalog, fresh, transport),
        )
    message = str(caught.value)
    assert "pyxsd catalog import <bundle.tar.zst>" in message
    assert "pyxsd catalog fetch <resource-id>" in message
    assert transport.requests == []
    assert cache_objects(fresh) == []


def test_install_rejects_wrong_argument_types(tmp_path, catalog, store, monkeypatch):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    fresh = fresh_store(tmp_path)
    resolved = resolve_formula(pkg_catalog, FORMULA)
    policy = on_demand_policy(pkg_catalog, fresh, Transport({}))
    with pytest.raises(TypeError, match="ResolvedFormula"):
        install_bundle(object(), catalog=pkg_catalog, store=fresh, policy=policy)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="VerifiedResourceStore"):
        install_bundle(resolved, catalog=pkg_catalog, store=object(), policy=policy)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="catalog must be a Catalog"):
        install_bundle(resolved, catalog=object(), store=fresh, policy=policy)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="CatalogResourcePolicy"):
        install_bundle(resolved, catalog=pkg_catalog, store=fresh, policy=object())  # type: ignore[arg-type]


def test_install_never_invokes_installers_providers_or_shell(tmp_path, catalog, store, monkeypatch):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    transport = Transport({RELEASE_URL: response(RELEASE_URL, bundle)})
    fresh = fresh_store(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("installer/provider/shell invocation during install")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(ProviderRegistry, "probe", forbidden)
    report = install_bundle(
        resolve_formula(pkg_catalog, FORMULA),
        catalog=pkg_catalog,
        store=fresh,
        policy=on_demand_policy(pkg_catalog, fresh, transport),
    )
    assert report.formula == FORMULA
    assert transport.requests == [RELEASE_URL]


class FinalPolicy:
    """An underlying policy that returns crafted final URLs without transport."""

    def __init__(self, final, content):
        self.final = final
        self.content = content
        self.reads = []

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        return ResourceData(self.final, self.content)

    def parse(self, data, context):
        raise AssertionError("install must not parse")


@pytest.mark.parametrize(
    "final",
    [
        "http://a.example/releases/v1.2.3/final.tar.zst",
        "ftp://a.example/final.tar.zst",
        "https://a.example:bad/final.tar.zst",
        "https:///final.tar.zst",
        "https://a.example:8443/final.tar.zst",
        "https://b.example/final.tar.zst",
    ],
)
def test_install_rejects_non_same_origin_final_urls(tmp_path, catalog, store, monkeypatch, final):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    fresh = fresh_store(tmp_path)
    underlying = FinalPolicy(final, bundle)
    policy = CatalogResourcePolicy(
        pkg_catalog, underlying, store=fresh, fetch_mode=FetchMode.ON_DEMAND
    )
    with pytest.raises(BundleError, match="cross-origin"):
        install_bundle(
            resolve_formula(pkg_catalog, FORMULA), catalog=pkg_catalog, store=fresh, policy=policy
        )
    assert underlying.reads == [(RELEASE_URL, None, "collection")]
    assert cache_objects(fresh) == []


def test_install_accepts_explicit_default_port_and_case_differing_final(
    tmp_path, catalog, store, monkeypatch
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    fresh = fresh_store(tmp_path)
    underlying = FinalPolicy("HTTPS://A.EXAMPLE:443/releases/v1.2.3/final.tar.zst", bundle)
    policy = CatalogResourcePolicy(
        pkg_catalog, underlying, store=fresh, fetch_mode=FetchMode.ON_DEMAND
    )
    report = install_bundle(
        resolve_formula(pkg_catalog, FORMULA), catalog=pkg_catalog, store=fresh, policy=policy
    )
    assert report.formula == FORMULA


def test_install_explicit_origin_port_must_match(tmp_path, catalog, store, monkeypatch):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    origin = "https://a.example:8443/releases"
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle, origin=origin)
    url = f"{origin}/{TAG}/{ASSET_NAME}"
    transport = Transport({url: response(url, bundle)})
    fresh = fresh_store(tmp_path)
    report = install_bundle(
        resolve_formula(pkg_catalog, FORMULA),
        catalog=pkg_catalog,
        store=fresh,
        policy=on_demand_policy(pkg_catalog, fresh, transport),
    )
    assert transport.requests == [url]
    assert report.formula == FORMULA


# -- CLI ----------------------------------------------------------------------------


def run_cli(argv):
    return pipeline_cli.main(list(argv))


def test_cli_install_requires_allow_network(tmp_path, capsys):
    cache = tmp_path / "cache"
    code = run_cli(["catalog", "install", FORMULA, "--cache-root", str(cache), "--json"])
    assert code == 2
    payload = json.loads(capsys.readouterr().err)
    assert payload["error"]["code"] == "usage"
    assert (
        payload["error"]["message"]
        == "catalog install requires --allow-network to download a release bundle"
    )
    assert not cache.exists()


def test_cli_install_json_and_text(tmp_path, catalog, store, monkeypatch, capsys):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(monkeypatch, bundle_bytes=bundle)
    transport = Transport({RELEASE_URL: response(RELEASE_URL, bundle)})
    network_calls = []

    def make_policy(allow_network, *, response_bytes=None, allowed_origins=()):
        network_calls.append(allow_network)
        return RemoteResourcePolicy(
            transport=transport,
            resolver=Resolver(),
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    monkeypatch.setattr(pipeline_cli._Context, "catalog", lambda self: pkg_catalog)
    cache = tmp_path / "cli-cache"
    code = run_cli(
        [
            "catalog",
            "install",
            FORMULA,
            "--cache-root",
            str(cache),
            "--allow-network",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["formula"] == FORMULA
    assert set(payload["imported"]) == {
        PROFILE_XSD_ID,
        "catalog:demo/resource/shared-a@1",
        ZIP_ID,
    }
    assert payload["existing"] == []
    assert network_calls == [True]
    assert transport.requests == [RELEASE_URL]
    assert sorted(path.name for path in (cache / "objects" / "sha256").iterdir())

    text_cache = tmp_path / "cli-cache-text"
    code = run_cli(
        ["catalog", "install", FORMULA, "--cache-root", str(text_cache), "--allow-network"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"installed bundle: {FORMULA}" in out
    assert f"imported {ZIP_ID}" in out
    assert "existing " not in out
    assert transport.requests == [RELEASE_URL, RELEASE_URL]

    code = run_cli(
        ["catalog", "install", FORMULA, "--cache-root", str(text_cache), "--allow-network"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"existing {ZIP_ID}" in out
    assert transport.requests == [RELEASE_URL, RELEASE_URL, RELEASE_URL]


def test_cli_install_local_catalog_guidance_is_operational(
    tmp_path, catalog, store, monkeypatch, capsys
):
    transport = Transport({})

    def make_policy(allow_network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=Resolver(),
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    monkeypatch.setattr(pipeline_cli._Context, "catalog", lambda self: catalog)
    cache = tmp_path / "cache"
    code = run_cli(
        [
            "catalog",
            "install",
            FORMULA,
            "--cache-root",
            str(cache),
            "--allow-network",
            "--json",
        ]
    )
    assert code == 3
    payload = json.loads(capsys.readouterr().err)
    assert payload["error"]["code"] == "operational-error"
    message = payload["error"]["message"]
    assert "pyxsd catalog import <bundle.tar.zst>" in message
    assert "pyxsd catalog fetch <resource-id>" in message
    assert transport.requests == []
    objects = cache / "objects" / "sha256"
    assert not objects.exists() or list(objects.iterdir()) == []


def test_cli_install_rejects_non_formula(tmp_path, catalog, store, monkeypatch, capsys):
    monkeypatch.setattr(pipeline_cli._Context, "catalog", lambda self: catalog)
    code = run_cli(
        [
            "catalog",
            "install",
            ZIP_ID,
            "--cache-root",
            str(tmp_path / "cache"),
            "--allow-network",
        ]
    )
    assert code == 2
    assert "not a formula record" in capsys.readouterr().err


def test_catalog_check_suggests_install_without_calling_it(
    tmp_path, catalog, store, monkeypatch, capsys
):
    bundle = make_bundle_bytes(tmp_path, catalog, store)
    pkg_catalog = package_catalog(
        monkeypatch,
        bundle_bytes=bundle,
        manifest=bundle_manifest_text().encode("utf-8"),
    )

    def forbidden_install(*args, **kwargs):
        raise AssertionError("catalog check called install_bundle")

    monkeypatch.setattr(bundle_module, "install_bundle", forbidden_install)
    transport = Transport({})

    def make_policy(allow_network, *, response_bytes=None, allowed_origins=()):
        return RemoteResourcePolicy(
            transport=transport,
            resolver=Resolver(),
            allowed_origins=allowed_origins,
            limits=(
                RemoteLimits()
                if response_bytes is None
                else RemoteLimits(response_bytes=response_bytes)
            ),
        )

    monkeypatch.setattr(pipeline_cli, "_make_policy", make_policy)
    monkeypatch.setattr(
        pipeline_cli,
        "_make_provider_registry",
        lambda catalog_, settings: ProviderRegistry(catalog=catalog_, entry_points=lambda: ()),
    )
    monkeypatch.setattr(pipeline_cli._Context, "catalog", lambda self: pkg_catalog)
    code = run_cli(["catalog", "check", FORMULA, "--cache-root", str(tmp_path / "cache"), "--json"])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    candidate = next(
        item
        for item in payload["candidates"]
        if item["requirement_id"] == "catalog:demo/requirement/bundle-data@1"
    )
    commands = [instruction["command"] for instruction in candidate["instructions"]]
    assert f"pyxsd catalog install {FORMULA}" in commands
    assert "pyxsd catalog import <bundle.tar.zst>" in commands
    assert transport.requests == []

    report = FormulaPreflight(pkg_catalog, fresh_store(tmp_path, "describe-cache")).describe(
        FORMULA
    )
    described = next(
        item
        for item in report.candidates
        if item.requirement_id == "catalog:demo/requirement/bundle-data@1"
    )
    assert f"pyxsd catalog install {FORMULA}" in [item.command for item in described.instructions]


# -- public shape ---------------------------------------------------------------------


def test_release_public_dataclasses_and_exports():
    assert [field.name for field in fields(ReleaseAsset)] == ["name", "sha256", "size"]
    assert [field.name for field in fields(ReleaseIndex)] == [
        "version",
        "tag",
        "origin",
        "assets",
    ]
    assert "install_bundle" in bundle_module.__all__
    assert api.ReleaseAsset is release_module.ReleaseAsset
    assert api.ReleaseIndex is release_module.ReleaseIndex
    assert api.load_release_index is release_module.load_release_index
    assert api.release_url is release_module.release_url
    assert api.install_bundle is bundle_module.install_bundle
    from typing import get_type_hints

    for member in (ReleaseAsset, ReleaseIndex, load_release_index, release_url, install_bundle):
        get_type_hints(member)
