"""Verified offline content bundles for catalog formulas."""

from __future__ import annotations

import io
import json
import tarfile
import zipfile
from dataclasses import FrozenInstanceError, fields, replace
from hashlib import sha256
from types import SimpleNamespace

import pytest

from pyxsd.catalog import (
    BundleCodecUnavailable,
    BundleError,
    BundleIndex,
    BundleLicense,
    BundleReport,
    BundleResource,
    Catalog,
    CatalogDefinitionError,
    CatalogId,
    CatalogLock,
    CatalogRef,
    FileCatalogSource,
    ManifestOffer,
    PackageLocator,
    ResourceCache,
    ResourceLimits,
    ResourceRecord,
    VerifiedResourceStore,
    build_bundle,
    import_bundle,
    resolve_formula,
)
from pyxsd.catalog import bundles as bundle_module
from pyxsd.catalog.errors import CatalogError
from pyxsd.catalog.formulas import FormulaClosure, ResolvedFormula, formula_closure
from pyxsd.pipeline import Remediation
from pyxsd.resource_policy import ResourceData

MAIN_XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:include schemaLocation="include.xsd"/></xs:schema>\n'
INCLUDE_XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="included"/></xs:schema>\n'
LICENSE_TEXT = b"Demo upstream license text.\n"
PROFILE_XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="profiled"/></xs:schema>\n'
SHARED_CSS = b"body { color: black }\n"
LOCAL_XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"/>\n'


def _zip_bytes():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("schema/main.xsd", MAIN_XSD)
        archive.writestr("schema/include.xsd", INCLUDE_XSD)
        archive.writestr("LICENSE", LICENSE_TEXT)
        archive.writestr("docs/LICENSE", LICENSE_TEXT)
    return stream.getvalue()


ZIP_BYTES = _zip_bytes()
BYTES = {
    "zip-schema": ZIP_BYTES,
    "profile-xsd": PROFILE_XSD,
    "shared-a": SHARED_CSS,
    "shared-b": SHARED_CSS,
    "local-schema": LOCAL_XSD,
}
URLS = {
    "zip-schema": "https://example.invalid/bundle/schema.zip",
    "profile-xsd": "https://example.invalid/bundle/profile.xsd",
    "shared-a": "https://example.invalid/bundle/shared-a.css",
    "shared-b": "https://example.invalid/bundle/shared-b.css",
}
FORMULA = "catalog:demo/formula/bundle-formula@1"
LOCAL_FORMULA = "catalog:demo/formula/local-formula@1"
EMPTY_FORMULA = "catalog:demo/formula/empty-formula@1"
PROFILE_ID = "catalog:demo/profile/bundle-profile@1"
DIRECT = "catalog:demo/transform/direct@1"
BAR_TO_HTML = "catalog:demo/transform/bar-to-html@1"
RENDER_HTML = "catalog:demo/transform/render-html@1"
ZIP_ID = "catalog:demo/resource/zip-schema@1"
PROFILE_XSD_ID = "catalog:demo/resource/profile-xsd@1"
SHARED_A = "catalog:demo/resource/shared-a@1"
SHARED_B = "catalog:demo/resource/shared-b@1"
LOCAL_ID = "catalog:demo/resource/local-schema@1"
ALL_RESOURCE_IDS = [PROFILE_XSD_ID, SHARED_A, ZIP_ID]
# A formula whose stylesheets no formula resource or data requirement names:
# each step's transform settings declare them. The direct implementation
# nests the implementation whose step names the CSS resource.
DIRECT_STYLE = b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform"/>\n'
NESTED_STYLE = b"body { color: black }\n"
ALTERNATIVE_STYLE = b"/* the other implementation only */\n"
DIRECT_STYLE_ID = "catalog:demo/resource/direct-style@1"
NESTED_STYLE_ID = "catalog:demo/resource/nested-style@1"
ALTERNATIVE_STYLE_ID = "catalog:demo/resource/alternative-style@1"
SKINNED = "catalog:demo/formula/skinned-formula@1"
SKINNED_EDGE_ONE = "catalog:demo/transform/skinned-to-html@1"
SKINNED_EDGE_TWO = "catalog:demo/transform/skinned-html-to-foo@1"
SKINNED_WHOLE = "catalog:demo/transform/skinned-whole@1"
SKINNED_ROUTE = (SKINNED_EDGE_ONE, SKINNED_EDGE_TWO)
SKINNED_STYLES = {
    "direct-style": ("https://example.invalid/skinned/direct-style.xsl", DIRECT_STYLE),
    "nested-style": ("https://example.invalid/skinned/nested-style.css", NESTED_STYLE),
    "alternative-style": (
        "https://example.invalid/skinned/alternative-style.xsl",
        ALTERNATIVE_STYLE,
    ),
}
SKINS = (
    "".join(
        f'[resources.{name}]\nrevision = "1"\nurl = "{url}"\n'
        f'sha256 = "{sha256(data).hexdigest()}"\n'
        f'media_type = "{"text/css" if url.endswith(".css") else "application/xslt+xml"}"\n\n'
        for name, (url, data) in SKINNED_STYLES.items()
    )
    + """[transforms.skinned-to-html]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "convert"
settings = { stylesheet = "resource/direct-style@1" }

[transforms.skinned-html-to-foo]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "render"
settings = { stylesheet = "resource/nested-style@1" }

[transforms.skinned-whole]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
settings = { stylesheet = "resource/alternative-style@1" }

[formulas.skinned-html-to-foo]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"

[formulas.skinned-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
"""
)


def ref(kind, name):
    return f"catalog:demo/{kind}/{name}@1"


def manifest_text():
    return f'''
catalog_version = 1
manifest_id = "bundles/demo"
namespace = "demo"
manifest_revision = "7"

[resources.zip-schema]
revision = "1"
url = "{URLS["zip-schema"]}"
sha256 = "{sha256(ZIP_BYTES).hexdigest()}"
media_type = "application/zip"
archive_entry = "schema/main.xsd"
entry_sha256 = "{sha256(MAIN_XSD).hexdigest()}"
license = "Apache-2.0"
byte_size = {len(ZIP_BYTES)}

[resources.profile-xsd]
revision = "1"
url = "{URLS["profile-xsd"]}"
sha256 = "{sha256(PROFILE_XSD).hexdigest()}"
media_type = "application/xml"
byte_size = {len(PROFILE_XSD)}

[resources.shared-a]
revision = "1"
url = "{URLS["shared-a"]}"
sha256 = "{sha256(SHARED_CSS).hexdigest()}"
media_type = "text/css"
license = "MIT"
byte_size = {len(SHARED_CSS)}

[resources.shared-b]
revision = "1"
url = "{URLS["shared-b"]}"
sha256 = "{sha256(SHARED_CSS).hexdigest()}"
media_type = "text/css"

[resources.local-schema]
revision = "1"
path = "local.xsd"
sha256 = "{sha256(LOCAL_XSD).hexdigest()}"
media_type = "application/xml"

[formats.bar-xml]
revision = "1"
representation = "xdm-document"
media_type = "application/xml"

[formats.foo]
revision = "1"
representation = "xdm-document"
media_type = "application/vnd.demo.foo+xml"

[formats.foo-html]
revision = "1"
representation = "xdm-document"
media_type = "text/html"

[schemas.zip-schema]
revision = "1"
language = "xsd"
resource = "resource/zip-schema@1"
closure = ["resource/zip-schema@1", "resource/profile-xsd@1"]

[profiles.bundle-profile]
revision = "1"
source_format = "format/bar-xml@1"
actions = [
  {{ id = "check", kind = "validate", schema = "schema/zip-schema@1" }},
  {{ id = "bind", kind = "bind", from = "check", name = "bar" }},
]
bindings = ["bar"]

[providers.demo]
revision = "1"
kind = "python"
distribution = "demo-tools"
entry_point = "demo:provider"
capabilities = ["convert", "render"]

[transforms.direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-values"]
modes = [{{ transport = "in-process", requirements = ["requirement/direct-python@1"] }}]

[transforms.bar-to-html]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo-html@1"
provider = "provider/demo@1"
capability = "convert"
required_bindings = ["bar"]
guarantees = ["keeps-values"]

[transforms.render-html]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "render"
guarantees = ["keeps-layout"]

[requirements.direct-python]
revision = "1"
layer = "python"
kind = "extra"
requires = {{ distribution = "demo-tools", extra = "direct" }}
setup = {{ summary = "Add the demo-tools direct extra." }}

[formulas.bundle-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bundle-profile@1"
required_bindings = ["bar"]
guarantees = ["keeps-values"]

[formulas.bundle-formula.resources]
stylesheet = "resource/shared-a@1"

[formulas.renderer-formula]
revision = "1"
input = "format/foo-html@1"
output = "format/foo@1"
guarantees = ["keeps-layout"]

[formulas.renderer-formula.resources]
style = "resource/shared-b@1"

[formulas.local-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
required_bindings = ["bar"]

[formulas.local-formula.resources]
schema = "resource/local-schema@1"

[formulas.empty-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
required_bindings = ["bar"]

[formulas.duplicate-resources]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"

[formulas.duplicate-resources.resources]
first = "resource/shared-a@1"
second = "resource/shared-b@1"

'''


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "bundles.toml"
    path.write_text(manifest_text(), encoding="utf-8")
    return Catalog.load([FileCatalogSource(path)])


@pytest.fixture
def store(tmp_path):
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


def allow(record, origins):
    assert origins and all(origin.chain[0] == record.url for origin in origins)


def seed(catalog, store, omit=()):
    for name, data in BYTES.items():
        if name in omit or URLS.get(name) is None:
            continue
        record = catalog.get(ref("resource", name))
        assert isinstance(record, ResourceRecord)
        store.put(record, ResourceData(str(record.url), data), provenance=record.provenance)


def resolved_formula(catalog, formula=FORMULA):
    return resolve_formula(catalog, formula)


def cache_objects(store):
    directory = store.cache.root / "objects" / "sha256"
    return sorted(path.name for path in directory.iterdir()) if directory.exists() else []


def tarinfo(name, size=0):
    info = tarfile.TarInfo(name)
    info.size = size
    info.mtime = 0
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.type = tarfile.REGTYPE
    return info


def write_tar_zst(path, members):
    """Write ``(name, bytes, kind)`` members as a deterministic bundle tarball."""
    archive_stream = io.BytesIO()
    with tarfile.open(fileobj=archive_stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data, kind in members:
            info = tarinfo(name, 0 if kind != "reg" else len(data))
            if kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = "objects/elsewhere"
            elif kind == "link":
                info.type = tarfile.LNKTYPE
                info.linkname = "bundle.json"
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
            tar.addfile(info, io.BytesIO(data) if kind == "reg" else None)
    raw = io.BytesIO()
    writer = bundle_module._compress_writer(raw)
    try:
        writer.write(archive_stream.getvalue())
    finally:
        writer.close()
    path.write_bytes(raw.getvalue())
    return path


def read_members(path):
    reader = bundle_module._decompress_reader(io.BytesIO(path.read_bytes()), max_expanded=10**9)
    try:
        decompressed = reader.read()
    finally:
        reader.close()
    members = []
    with tarfile.open(fileobj=io.BytesIO(decompressed), mode="r:") as tar:
        for info in tar:
            data = tar.extractfile(info).read() if info.isfile() else None
            members.append((info, data))
    return members


def members_by_name(path):
    return {info.name: data for info, data in read_members(path)}


def member_bytes(path):
    return [
        (info.name, data if data is not None else b"", "reg" if info.isfile() else "sym")
        for info, data in read_members(path)
    ]


def canonical(document):
    return (json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def resealed(tmp_path, bundle, name, mutate_index=None, mutate_members=None, raw_index=None):
    members = member_bytes(bundle)
    if raw_index is not None or mutate_index is not None:
        document = json.loads(members[0][1])
        if mutate_index is not None:
            mutate_index(document)
        members[0] = (
            "bundle.json",
            raw_index if raw_index is not None else canonical(document),
            "reg",
        )
    if mutate_members is not None:
        members = mutate_members(members)
    return write_tar_zst(tmp_path / name, members)


def build_valid(tmp_path, catalog, store):
    seed(catalog, store)
    destination = tmp_path / "valid.tar.zst"
    index = build_bundle(
        resolved_formula(catalog), store, destination, catalog=catalog, transforms=(DIRECT,)
    )
    return destination, index


def fresh_store_with_sentinel(tmp_path, catalog):
    store = VerifiedResourceStore(ResourceCache(tmp_path / "import-cache"))
    record = catalog.get(PROFILE_XSD_ID)
    assert isinstance(record, ResourceRecord)
    store.put(record, ResourceData(str(record.url), PROFILE_XSD), provenance=record.provenance)
    return store


def assert_sentinel_usable(catalog, store):
    record = catalog.get(PROFILE_XSD_ID)
    assert isinstance(record, ResourceRecord)
    view = store.cached(record, authorize=allow)
    assert view is not None and view.read_bytes() == PROFILE_XSD


# -- build ---------------------------------------------------------------------


def test_build_bundle_fixed_order_canonical_index_and_determinism(tmp_path, catalog, store):
    seed(catalog, store)
    resolved = resolved_formula(catalog)
    closure = formula_closure(resolved, transforms=(DIRECT,))
    assert isinstance(closure, FormulaClosure)
    assert [str(record.id) for record in closure.records] == [str(r.id) for r in closure.records]
    assert [str(record.id) for record in closure.resources] == ALL_RESOURCE_IDS
    assert FORMULA not in [str(record.id) for record in closure.records]
    record_ids = {str(record.id) for record in closure.records}
    assert DIRECT in record_ids and BAR_TO_HTML not in record_ids and RENDER_HTML not in record_ids
    # A formula closure without a selected route never reaches any transform.
    assert DIRECT not in {str(record.id) for record in formula_closure(resolved).records}

    first = tmp_path / "first.tar.zst"
    second = tmp_path / "second.tar.zst"
    index = build_bundle(resolved, store, first, catalog=catalog, transforms=(DIRECT,))
    again = build_bundle(resolved, store, second, catalog=catalog, transforms=(DIRECT,))
    assert index == again
    assert first.read_bytes() == second.read_bytes()

    members = read_members(first)
    names = [info.name for info, _ in members]
    zip_resource = next(item for item in index.resources if item.resource_id == ZIP_ID)
    license_member = f"licenses/zip-schema-{sha256(LICENSE_TEXT).hexdigest()[:12]}"
    shared_digest = sha256(SHARED_CSS).hexdigest()
    expected_objects = sorted(
        {sha256(ZIP_BYTES).hexdigest(), sha256(PROFILE_XSD).hexdigest(), shared_digest}
    )
    assert names == ["bundle.json", "NOTICE", license_member] + [
        f"objects/{digest}" for digest in expected_objects
    ]
    for info, _ in members:
        assert info.type == tarfile.REGTYPE and info.isfile()
        assert (info.mode, info.uid, info.gid, info.uname, info.gname, info.mtime) == (
            0o644,
            0,
            0,
            "",
            "",
            0,
        )
        assert info.pax_headers == {}

    raw_index = members[0][1]
    document = json.loads(raw_index)
    assert raw_index == canonical(document)
    assert document["version"] == 1
    assert document["formula"] == FORMULA
    assert document["namespace"] == "demo"
    assert document["manifest_revision"] == "7"
    assert document["release"] is None
    assert document["records"] == [str(record.id) for record in closure.records]
    assert document["notice"] == "NOTICE"
    assert [item["resource_id"] for item in document["resources"]] == ALL_RESOURCE_IDS
    assert zip_resource.member == f"objects/{sha256(ZIP_BYTES).hexdigest()}"
    assert zip_resource.digest == sha256(ZIP_BYTES).hexdigest()
    assert zip_resource.size == len(ZIP_BYTES)
    assert zip_resource.archive_entry == "schema/main.xsd"
    assert zip_resource.entry_sha256 == sha256(MAIN_XSD).hexdigest()
    assert zip_resource.license == "Apache-2.0"
    assert zip_resource.source_url == URLS["zip-schema"]
    shared = [item for item in index.resources if item.digest == shared_digest]
    assert [item.resource_id for item in shared] == [SHARED_A]
    assert shared[0].member == f"objects/{shared_digest}"
    assert index.licenses == (BundleLicense(ZIP_ID, license_member, "Apache-2.0"),)

    contents = {info.name: data for info, data in members}
    assert contents[f"objects/{sha256(ZIP_BYTES).hexdigest()}"] == ZIP_BYTES
    assert contents[license_member] == LICENSE_TEXT
    notice = contents["NOTICE"].decode()
    expected_notice = (
        "pyxsd catalog bundle\n"
        f"formula: {FORMULA}\n"
        "namespace: demo\n"
        "manifest_revision: 7\n"
        "release: unreleased\n"
        "records:\n"
        + "".join(f"  {record}\n" for record in index.records)
        + "resources:\n"
        + f"  {PROFILE_XSD_ID}  NOASSERTION  {URLS['profile-xsd']}\n"
        + f"  {SHARED_A}  MIT  {URLS['shared-a']}\n"
        + f"  {ZIP_ID}  Apache-2.0  {URLS['zip-schema']}\n"
    )
    assert notice == expected_notice
    assert index.notice == "NOTICE"


def test_formula_closure_selects_exact_route_and_rejects_misuse(catalog):
    resolved = resolved_formula(catalog)
    for selection in (
        (DIRECT,),
        (CatalogRef.parse(DIRECT),),
        (CatalogId.parse(DIRECT),),
        (catalog.get(DIRECT),),
    ):
        closure = formula_closure(resolved, transforms=selection)
        ids = [str(record.id) for record in closure.resources]
        assert SHARED_B not in ids
        assert SHARED_A in ids and ZIP_ID in ids
        assert DIRECT in {str(record.id) for record in closure.records}
    direct_record = catalog.get(DIRECT)
    assert direct_record is not None
    with pytest.raises(TypeError, match="ResolvedFormula"):
        formula_closure(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="transforms"):
        formula_closure(resolved, transforms=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="transforms"):
        formula_closure(resolved, transforms=DIRECT)
    with pytest.raises(KeyError):
        formula_closure(resolved, transforms=(replace(direct_record),))
    with pytest.raises(CatalogDefinitionError, match="transform records"):
        formula_closure(resolved, transforms=(FORMULA,))
    with pytest.raises(CatalogDefinitionError, match="does not connect"):
        formula_closure(resolved, transforms=(RENDER_HTML, BAR_TO_HTML))
    with pytest.raises(CatalogDefinitionError, match="does not connect"):
        formula_closure(resolved, transforms=(RENDER_HTML,))
    with pytest.raises(KeyError):
        formula_closure(resolved, transforms=(ref("transform", "missing"),))
    with pytest.raises(TypeError, match="catalog must be a Catalog"):
        formula_closure(resolved, catalog=object())  # type: ignore[arg-type]
    orphan = object.__new__(ResolvedFormula)
    with pytest.raises(TypeError, match="requires a catalog"):
        formula_closure(orphan)


def test_build_bundle_requires_cached_url_content(tmp_path, catalog, store):
    destination = tmp_path / "bundle.tar.zst"
    seed(catalog, store, omit={"profile-xsd"})
    with pytest.raises(
        BundleError, match="pyxsd catalog fetch " + PROFILE_XSD_ID.replace("[", r"\[")
    ) as caught:
        build_bundle(resolved_formula(catalog), store, destination, catalog=catalog)
    assert PROFILE_XSD_ID in str(caught.value)
    assert not destination.exists()

    seed(catalog, store)
    local_destination = tmp_path / "local.tar.zst"
    with pytest.raises(BundleError, match="HTTPS-pinned") as local_caught:
        build_bundle(
            resolved_formula(catalog, LOCAL_FORMULA), store, local_destination, catalog=catalog
        )
    assert LOCAL_ID in str(local_caught.value)
    assert not local_destination.exists()

    directory = tmp_path / "directory"
    directory.mkdir()
    with pytest.raises(BundleError, match="is a directory"):
        build_bundle(resolved_formula(catalog), store, directory, catalog=catalog)
    with pytest.raises(BundleError, match="could not write bundle"):
        build_bundle(
            resolved_formula(catalog), store, tmp_path / "absent" / "b.tar.zst", catalog=catalog
        )
    assert not (tmp_path / "absent").exists()


def test_build_bundle_includes_package_backed_resources(tmp_path, store, monkeypatch):
    package_dir = tmp_path / "demo_pkg"
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (package_dir / "local.xsd").write_bytes(LOCAL_XSD)
    monkeypatch.syspath_prepend(str(tmp_path))
    offer = ManifestOffer(
        manifest_text().encode("utf-8"),
        "package:demo_pkg:bundles.toml",
        package=PackageLocator("demo_pkg"),
    )

    class _Source:
        overrides = ()

        def manifests(self):
            return iter((offer,))

    catalog = Catalog.load([_Source()])
    destination = tmp_path / "pkg.tar.zst"
    index = build_bundle(
        resolved_formula(catalog, LOCAL_FORMULA),
        store,
        destination,
        catalog=catalog,
        transforms=(DIRECT,),
    )
    # The full declared closure is bundled: the package-backed schema is
    # verified from its package read and recorded with a null source URL.
    assert [item.resource_id for item in index.resources] == [LOCAL_ID]
    assert index.resources[0].source_url is None
    assert destination.is_file()

    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    lock = CatalogLock.create(catalog, LOCAL_FORMULA, transforms=(DIRECT,))
    report = import_bundle(destination, catalog=catalog, store=fresh, lock=lock)
    assert report.resources == (LOCAL_ID,)
    assert report.imported == ()
    assert report.existing == (LOCAL_ID,)


def test_build_bundle_rejects_wrong_types_and_write_failures(tmp_path, catalog, store, monkeypatch):
    seed(catalog, store)
    resolved = resolved_formula(catalog)
    destination = tmp_path / "bundle.tar.zst"
    with pytest.raises(TypeError, match="ResolvedFormula"):
        build_bundle(object(), store, destination, catalog=catalog)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="VerifiedResourceStore"):
        build_bundle(resolved, object(), destination, catalog=catalog)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="catalog must be a Catalog"):
        build_bundle(resolved, store, destination, catalog=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="destination must be a path"):
        build_bundle(resolved, store, 1, catalog=catalog)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="transforms"):
        build_bundle(resolved, store, destination, catalog=catalog, transforms=DIRECT)

    class BytesPath:
        def __fspath__(self):
            return b"bundle.tar.zst"

    with pytest.raises(TypeError, match="destination must be a text path"):
        build_bundle(resolved, store, BytesPath(), catalog=catalog)  # type: ignore[arg-type]

    fake_formula = replace(resolved.formula, provenance=None)
    orphan = object.__new__(ResolvedFormula)
    for name in ("profile", "resources", "requirements", "_catalog"):
        object.__setattr__(orphan, name, getattr(resolved, name))
    object.__setattr__(orphan, "formula", fake_formula)
    with pytest.raises(BundleError, match="no manifest provenance"):
        build_bundle(orphan, store, destination, catalog=catalog)

    class BrokenWriter:
        def write(self, data):
            raise OSError("disk full")

        def close(self):
            pass

    monkeypatch.setattr(bundle_module, "_compress_writer", lambda fileobj: BrokenWriter())
    destination.write_bytes(b"sentinel")
    with pytest.raises(BundleError, match="could not write bundle"):
        build_bundle(resolved, store, destination, catalog=catalog)
    assert destination.read_bytes() == b"sentinel"

    def broken_codec(fileobj):
        raise BundleError("codec boom")

    monkeypatch.setattr(bundle_module, "_compress_writer", broken_codec)
    with pytest.raises(BundleError, match="codec boom"):
        build_bundle(resolved, store, destination, catalog=catalog)
    assert destination.read_bytes() == b"sentinel"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "bundle.tar.zst",
        "bundles.toml",
        "cache",
    ]


def test_build_empty_formula_bundle(tmp_path, catalog, store):
    seed(catalog, store)
    destination = tmp_path / "empty.tar.zst"
    index = build_bundle(
        resolved_formula(catalog, EMPTY_FORMULA), store, destination, catalog=catalog
    )
    assert index.resources == () and index.licenses == ()
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    report = import_bundle(destination, catalog=catalog, store=fresh)
    assert report.resources == () and report.imported == () and report.existing == ()


FALLBACK_BUNDLE_ASSET = b"fallback bundle asset\n"
FALLBACK_PROFILE_ASSET = b"fallback profile asset\n"
FALLBACK_CLI_MEMBER = b"cli bundle member\n"
FALLBACK_BUNDLE_MANIFEST = (
    manifest_text()
    + f"""
[resources.fallback-bundle-asset]
revision = "1"
url = "https://example.invalid/bundle/fallback-bundle-asset"
sha256 = "{sha256(FALLBACK_BUNDLE_ASSET).hexdigest()}"
media_type = "text/plain"
byte_size = {len(FALLBACK_BUNDLE_ASSET)}

[resources.fallback-profile-asset]
revision = "1"
url = "https://example.invalid/bundle/fallback-profile-asset"
sha256 = "{sha256(FALLBACK_PROFILE_ASSET).hexdigest()}"
media_type = "text/plain"
byte_size = {len(FALLBACK_PROFILE_ASSET)}

[resources.fallback-cli-member]
revision = "1"
url = "https://example.invalid/bundle/fallback-cli-member"
sha256 = "{sha256(FALLBACK_CLI_MEMBER).hexdigest()}"
media_type = "text/plain"
byte_size = {len(FALLBACK_CLI_MEMBER)}

[transforms.fallback-profile-step]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
provider = "provider/demo@1"
capability = "convert"
resources = {{ profile = "resource/fallback-profile-asset@1" }}

[transforms.fallback-direct]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/demo@1"
capability = "convert"
modes = [
  {{ transport = "cli", requirements = ["requirement/outer-bundle@1"] }},
  {{ transport = "in-process", requirements = ["requirement/fallback-bundle@1"] }},
]

[profiles.fallback-profile]
revision = "1"
source_format = "format/bar-xml@1"
actions = [
  {{ id = "run-profile-step", kind = "transform", transform = "transform/fallback-profile-step@1" }},
]

[formulas.fallback-formula]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/fallback-profile@1"

[formulas.fallback-outer]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
requirements = ["requirement/inner-bundle@1"]

[formulas.fallback-inner]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ member = "resource/fallback-cli-member@1" }}

[formulas.fallback-target]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
resources = {{ fallback = "resource/fallback-bundle-asset@1" }}

[requirements.inner-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/fallback-inner@1" }}
setup = {{ summary = "Prepare the fallback inner bundle." }}

[requirements.outer-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/fallback-outer@1" }}
setup = {{ summary = "Prepare the fallback outer bundle." }}

[requirements.fallback-bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = {{ formula = "formula/fallback-target@1" }}
setup = {{ summary = "Prepare the fallback bundle." }}
"""
)
FALLBACK_BUNDLE_FORMULA = ref("formula", "fallback-formula")
FALLBACK_BUNDLE_EDGE = ref("transform", "fallback-direct")
FALLBACK_BUNDLE_ASSET_ID = ref("resource", "fallback-bundle-asset")
FALLBACK_PROFILE_ASSET_ID = ref("resource", "fallback-profile-asset")


def test_build_bundle_and_closure_use_effective_fallback_transport(tmp_path, store):
    path = tmp_path / "fallback-bundles.toml"
    path.write_text(FALLBACK_BUNDLE_MANIFEST, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(path)])
    seed(catalog, store)
    for identity, data in (
        (FALLBACK_BUNDLE_ASSET_ID, FALLBACK_BUNDLE_ASSET),
        (FALLBACK_PROFILE_ASSET_ID, FALLBACK_PROFILE_ASSET),
    ):
        record = catalog.get(identity)
        assert isinstance(record, ResourceRecord)
        store.put(
            record,
            ResourceData(str(record.url), data),
            provenance=record.provenance,
        )
    expected_ids = sorted([FALLBACK_BUNDLE_ASSET_ID, FALLBACK_PROFILE_ASSET_ID], key=str)
    resolved = resolve_formula(catalog, FALLBACK_BUNDLE_FORMULA)
    closure = formula_closure(
        resolved,
        transforms=(FALLBACK_BUNDLE_EDGE,),
        transports={FALLBACK_BUNDLE_EDGE: "in-process"},
    )
    assert [str(record.id) for record in closure.resources] == expected_ids
    lock = CatalogLock.create(
        catalog,
        FALLBACK_BUNDLE_FORMULA,
        transforms=(FALLBACK_BUNDLE_EDGE,),
        store=store,
    )
    document = json.loads(lock.to_json())
    assert document["records"]["transports"] == {FALLBACK_BUNDLE_EDGE: "in-process"}
    assert sorted(document["resources"]) == expected_ids
    destination = tmp_path / "fallback.tar.zst"
    index = build_bundle(
        resolved,
        store,
        destination,
        catalog=catalog,
        transforms=(FALLBACK_BUNDLE_EDGE,),
    )
    assert [item.resource_id for item in index.resources] == expected_ids
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fallback-fresh"))
    report = import_bundle(destination, catalog=catalog, store=fresh, lock=lock)
    assert report.resources == tuple(expected_ids)


def test_build_bundle_selects_one_route_and_rejects_unrelated_routes(tmp_path, store):
    path = tmp_path / "skinned.toml"
    path.write_text(manifest_text() + SKINS, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(path)])
    for name, (url, data) in SKINNED_STYLES.items():
        record = catalog.get(ref("resource", name))
        assert isinstance(record, ResourceRecord)
        store.put(record, ResourceData(url, data), provenance=record.provenance)
    resolved = resolve_formula(catalog, SKINNED)
    selected = CatalogLock.create(catalog, SKINNED, transforms=SKINNED_ROUTE)
    destination = tmp_path / "selected.tar.zst"

    index = build_bundle(resolved, store, destination, catalog=catalog, transforms=SKINNED_ROUTE)

    # The bundle carries exactly what the selected route closure reaches.
    closure = formula_closure(resolved, transforms=SKINNED_ROUTE)
    assert (
        [item.resource_id for item in index.resources]
        == [str(record.id) for record in closure.resources]
        == sorted([DIRECT_STYLE_ID, NESTED_STYLE_ID])
    )
    members = members_by_name(destination)
    assert members[f"objects/{sha256(DIRECT_STYLE).hexdigest()}"] == DIRECT_STYLE
    assert members[f"objects/{sha256(NESTED_STYLE).hexdigest()}"] == NESTED_STYLE
    assert ALTERNATIVE_STYLE not in members.values()
    # The selection stays in the lock: bundle format version 1 gains no field.
    document = json.loads(members["bundle.json"])
    assert document["version"] == 1
    assert "implementation" not in document
    assert tuple(document["records"]) == tuple(
        json.loads(selected.to_json())["records"]["dependencies"]
    )

    # The same selection is deterministic and accepts the catalog's own records.
    repeated = tmp_path / "repeated.tar.zst"
    again = build_bundle(
        resolved,
        store,
        repeated,
        catalog=catalog,
        transforms=(catalog.get(SKINNED_EDGE_ONE), catalog.get(SKINNED_EDGE_TWO)),
    )
    assert again == index
    assert repeated.read_bytes() == destination.read_bytes()

    # It imports offline against the selected lock and publishes nothing else.
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    report = import_bundle(destination, catalog=catalog, store=fresh, lock=selected)
    assert report.resources == tuple(sorted([DIRECT_STYLE_ID, NESTED_STYLE_ID]))
    assert report.imported == report.resources
    assert report.existing == ()
    for name in ("direct-style", "nested-style"):
        record = catalog.get(ref("resource", name))
        assert isinstance(record, ResourceRecord)
        assert fresh.cached(record, authorize=allow) is not None
    alternative = catalog.get(ALTERNATIVE_STYLE_ID)
    assert isinstance(alternative, ResourceRecord)
    assert fresh.cached(alternative, authorize=allow) is None

    # A bundle with no selected route omits the selected route's assets.
    whole = tmp_path / "whole.tar.zst"
    build_bundle(resolved, store, whole, catalog=catalog)
    with pytest.raises(BundleError, match="does not carry locked resource"):
        import_bundle(
            whole,
            catalog=catalog,
            store=VerifiedResourceStore(ResourceCache(tmp_path / "whole-cache")),
            lock=selected,
        )
    # An edge of another formula does not form a route for this formula.
    with pytest.raises(CatalogDefinitionError, match=r"does not connect|end at"):
        build_bundle(
            resolved,
            store,
            tmp_path / "absent.tar.zst",
            catalog=catalog,
            transforms=(BAR_TO_HTML,),
        )
    assert not (tmp_path / "absent.tar.zst").exists()


def test_build_bundle_deduplicates_identical_resource_objects(tmp_path, catalog, store):
    seed(catalog, store)
    destination = tmp_path / "duplicates.tar.zst"
    resolved = resolved_formula(catalog, ref("formula", "duplicate-resources"))
    index = build_bundle(resolved, store, destination, catalog=catalog)
    assert [item.resource_id for item in index.resources] == sorted([SHARED_A, SHARED_B])
    assert len({item.member for item in index.resources}) == 1
    members = members_by_name(destination)
    assert set(members) == {
        "bundle.json",
        "NOTICE",
        f"objects/{sha256(SHARED_CSS).hexdigest()}",
    }


# -- import --------------------------------------------------------------------


def test_import_round_trip_offline_includes_and_repeat(tmp_path, catalog, store):
    bundle, index = build_valid(tmp_path, catalog, store)
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    report = import_bundle(bundle, catalog=catalog, store=fresh)
    assert isinstance(report, BundleReport)
    assert report.formula == FORMULA
    assert report.records == index.records
    assert report.resources == tuple(ALL_RESOURCE_IDS)
    assert report.imported == tuple(ALL_RESOURCE_IDS)
    assert report.existing == ()
    assert report.index_digest == sha256(members_by_name(bundle)["bundle.json"]).hexdigest()
    assert report.notice.startswith("pyxsd catalog bundle\nformula: " + FORMULA)

    expected_selected = {
        ZIP_ID: MAIN_XSD,
        PROFILE_XSD_ID: PROFILE_XSD,
        SHARED_A: SHARED_CSS,
    }
    for resource_id, expected in expected_selected.items():
        record = catalog.get(resource_id)
        assert isinstance(record, ResourceRecord)
        view = fresh.cached(record, authorize=allow)
        assert view is not None
        assert view.source_digest == record.sha256
        assert view.read_bytes() == expected
        archive = view.archive
        if resource_id == ZIP_ID:
            assert archive is not None
            assert archive.read_member("schema/include.xsd").read_bytes() == INCLUDE_XSD
            with archive.materialize() as root:
                assert (root / "schema" / "main.xsd").read_bytes() == MAIN_XSD
                assert (root / "schema" / "include.xsd").read_bytes() == INCLUDE_XSD
        else:
            assert archive is None

    repeat = import_bundle(bundle, catalog=catalog, store=fresh)
    assert repeat.imported == ()
    assert repeat.existing == tuple(ALL_RESOURCE_IDS)


def test_import_rejects_late_bad_and_foreign_digests(tmp_path, catalog, store):
    bundle, _ = build_valid(tmp_path, catalog, store)

    def late_bad(members):
        name, data, kind = members[-1]
        members[-1] = (name, data[:-1] + bytes([data[-1] ^ 1]), kind)
        return members

    bad = resealed(tmp_path, bundle, "late.tar.zst", mutate_members=late_bad)
    fresh = fresh_store_with_sentinel(tmp_path / "late", catalog)
    before = cache_objects(fresh)
    with pytest.raises(BundleError):
        import_bundle(bad, catalog=catalog, store=fresh)
    assert cache_objects(fresh) == before
    assert_sentinel_usable(catalog, fresh)

    foreign = b"foreign schema bytes\n"
    foreign_digest = sha256(foreign).hexdigest()

    def foreign_index(document):
        for item in document["resources"]:
            if item["resource_id"] == PROFILE_XSD_ID:
                item["digest"] = foreign_digest
                item["member"] = f"objects/{foreign_digest}"
                item["size"] = len(foreign)

    def foreign_members(members):
        return [
            (name, foreign if name == f"objects/{sha256(PROFILE_XSD).hexdigest()}" else data, kind)
            if name != f"objects/{sha256(PROFILE_XSD).hexdigest()}"
            else (f"objects/{foreign_digest}", foreign, kind)
            for name, data, kind in members
        ]

    foreign_bundle = resealed(
        tmp_path,
        bundle,
        "foreign.tar.zst",
        mutate_index=foreign_index,
        mutate_members=foreign_members,
    )
    fresh = fresh_store_with_sentinel(tmp_path / "foreign", catalog)
    before = cache_objects(fresh)
    with pytest.raises(BundleError, match=PROFILE_XSD_ID):
        import_bundle(foreign_bundle, catalog=catalog, store=fresh)
    assert cache_objects(fresh) == before
    assert_sentinel_usable(catalog, fresh)


STRUCTURE_CASES = [
    "duplicate-member",
    "undeclared-member",
    "symlink-member",
    "hardlink-member",
    "directory-member",
    "missing-member",
    "out-of-order",
    "notice-tampered",
    "version-two",
    "unknown-key",
    "unknown-record",
    "duplicate-record",
    "unrecorded-resource",
    "resource-url-mismatch",
    "resource-digest-mismatch",
    "resource-size-mismatch",
    "resource-entry-mismatch",
    "resource-license-mismatch",
    "direct-entry-not-null",
    "absolute-member",
    "dotdot-member",
    "backslash-member",
    "nul-member",
    "bad-digest",
    "negative-size",
    "noninteger-size",
    "unsafe-license-member",
    "duplicate-license",
    "license-resource-mismatch",
    "license-label-mismatch",
    "notice-field",
    "release-present",
    "namespace-mismatch",
    "revision-empty",
    "revision-nonstring",
    "records-nonlist",
    "record-nonstring",
    "unsorted-records",
    "unsorted-resources",
    "formula-kind",
    "formula-missing",
    "formula-invalid",
    "invalid-record-id",
    "invalid-resource-id",
    "local-resource",
    "resources-nonlist",
    "resource-entry-nonobject",
    "resource-kind",
    "resource-missing",
    "duplicate-resource",
    "digest-nonstring",
    "archive-entry-mismatch",
    "version-string",
    "license-nonlist",
    "license-entry-nonobject",
    "license-member-nonstring",
    "license-resource-nonstring",
    "unsorted-licenses",
    "first-not-index",
    "formula-nonstring",
    "revision-mismatch",
    "notice-not-utf8",
]


def _structure_mutation(case):
    def mutate_index(document):
        resources = {item["resource_id"]: item for item in document["resources"]}
        if case == "version-two":
            document["version"] = 2
        elif case == "unknown-key":
            document["surprise"] = True
        elif case == "unknown-record":
            document["records"] = sorted([*document["records"], ref("format", "missing")])
        elif case == "duplicate-record":
            document["records"] = sorted([*document["records"], document["records"][0]])
        elif case == "unrecorded-resource":
            document["resources"] = document["resources"][1:]
        elif case == "resource-url-mismatch":
            resources[PROFILE_XSD_ID]["source_url"] = "https://example.invalid/other.xsd"
        elif case == "resource-digest-mismatch":
            resources[PROFILE_XSD_ID]["digest"] = "0" * 64
            resources[PROFILE_XSD_ID]["member"] = "objects/" + "0" * 64
        elif case == "resource-size-mismatch":
            resources[PROFILE_XSD_ID]["size"] += 1
        elif case == "resource-entry-mismatch":
            resources[ZIP_ID]["entry_sha256"] = "0" * 64
        elif case == "resource-license-mismatch":
            resources[SHARED_A]["license"] = "GPL-3.0-only"
        elif case == "direct-entry-not-null":
            resources[PROFILE_XSD_ID]["entry_sha256"] = "0" * 64
        elif case == "absolute-member":
            resources[PROFILE_XSD_ID]["member"] = "/objects/" + resources[PROFILE_XSD_ID]["digest"]
        elif case == "dotdot-member":
            resources[PROFILE_XSD_ID]["member"] = (
                "../objects/" + resources[PROFILE_XSD_ID]["digest"]
            )
        elif case == "backslash-member":
            resources[PROFILE_XSD_ID]["member"] = "objects\\" + resources[PROFILE_XSD_ID]["digest"]
        elif case == "nul-member":
            resources[PROFILE_XSD_ID]["member"] = (
                "objects/" + resources[PROFILE_XSD_ID]["digest"] + "\x00"
            )
        elif case == "bad-digest":
            resources[PROFILE_XSD_ID]["digest"] = "Z" * 64
            resources[PROFILE_XSD_ID]["member"] = "objects/" + "Z" * 64
        elif case == "negative-size":
            resources[PROFILE_XSD_ID]["size"] = -1
        elif case == "noninteger-size":
            resources[PROFILE_XSD_ID]["size"] = "123"
        elif case == "unsafe-license-member":
            document["licenses"][0]["member"] = "licenses/../evil"
        elif case == "duplicate-license":
            document["licenses"] = [document["licenses"][0], document["licenses"][0]]
        elif case == "license-resource-mismatch":
            document["licenses"][0]["resource_id"] = SHARED_A
        elif case == "license-label-mismatch":
            document["licenses"][0]["license"] = "GPL-3.0-only"
        elif case == "notice-field":
            document["notice"] = "README"
        elif case == "release-present":
            document["release"] = "v1"
        elif case == "namespace-mismatch":
            document["namespace"] = "other"
        elif case == "revision-empty":
            document["manifest_revision"] = ""
        elif case == "revision-nonstring":
            document["manifest_revision"] = 7
        elif case == "records-nonlist":
            document["records"] = "records"
        elif case == "record-nonstring":
            document["records"] = [1]
        elif case == "unsorted-records":
            document["records"] = list(reversed(document["records"]))
        elif case == "unsorted-resources":
            document["resources"] = list(reversed(document["resources"]))
        elif case == "formula-kind":
            document["formula"] = ref("format", "bar-xml")
        elif case == "formula-missing":
            document["formula"] = ref("formula", "missing")
        elif case == "formula-invalid":
            document["formula"] = "bogus"
        elif case == "invalid-record-id":
            document["records"] = ["bogus", *document["records"]]
        elif case == "invalid-resource-id":
            resources[PROFILE_XSD_ID]["resource_id"] = "bogus"
        elif case == "resources-nonlist":
            document["resources"] = "resources"
        elif case == "resource-entry-nonobject":
            document["resources"][0] = "entry"
        elif case == "resource-kind":
            resources[PROFILE_XSD_ID]["resource_id"] = ref("format", "bar-xml")
        elif case == "resource-missing":
            resources[PROFILE_XSD_ID]["resource_id"] = ref("resource", "missing")
        elif case == "duplicate-resource":
            document["resources"] = [
                document["resources"][0],
                document["resources"][0],
                *document["resources"][1:],
            ]
        elif case == "digest-nonstring":
            resources[PROFILE_XSD_ID]["digest"] = 7
        elif case == "archive-entry-mismatch":
            resources[ZIP_ID]["archive_entry"] = "schema/other.xsd"
        elif case == "version-string":
            document["version"] = "1"
        elif case == "license-nonlist":
            document["licenses"] = "licenses"
        elif case == "license-entry-nonobject":
            document["licenses"][0] = "entry"
        elif case == "license-member-nonstring":
            document["licenses"][0]["member"] = 7
        elif case == "license-resource-nonstring":
            document["licenses"][0]["resource_id"] = 7
        elif case == "unsorted-licenses":
            document["licenses"] = [
                document["licenses"][0],
                {"resource_id": SHARED_A, "member": "licenses/aaa", "license": "MIT"},
            ]
        elif case == "formula-nonstring":
            document["formula"] = 7
        elif case == "revision-mismatch":
            document["manifest_revision"] = "8"
        elif case == "local-resource":
            item = resources[PROFILE_XSD_ID]
            item.update(
                resource_id=LOCAL_ID,
                member="objects/" + sha256(LOCAL_XSD).hexdigest(),
                digest=sha256(LOCAL_XSD).hexdigest(),
                size=len(LOCAL_XSD),
                source_url=None,
            )
            document["resources"] = sorted(document["resources"], key=lambda x: x["resource_id"])

    def mutate_members(members):
        if case == "duplicate-member":
            members.append(members[-1])
        elif case == "undeclared-member":
            members.append(("evil.txt", b"evil", "reg"))
        elif case == "symlink-member":
            members[1] = (members[1][0], b"", "sym")
        elif case == "hardlink-member":
            members[-1] = (members[-1][0], b"", "link")
        elif case == "directory-member":
            members.append(("objects/", b"", "dir"))
        elif case == "missing-member":
            members.pop()
        elif case == "out-of-order":
            members[1], members[2] = members[2], members[1]
        elif case == "notice-tampered":
            members[1] = (members[1][0], members[1][1] + b"tampered\n", "reg")
        elif case == "first-not-index":
            members[0], members[1] = members[1], members[0]
        elif case == "notice-not-utf8":
            members[1] = (members[1][0], b"\xff\xfe\n", "reg")
        return members

    return mutate_index, mutate_members


@pytest.mark.parametrize("case", STRUCTURE_CASES)
def test_import_rejects_structure_attacks_without_publishing(tmp_path, catalog, store, case):
    bundle, _ = build_valid(tmp_path, catalog, store)
    mutate_index, mutate_members = _structure_mutation(case)
    tampered = resealed(
        tmp_path,
        bundle,
        f"{case}.tar.zst",
        mutate_index=mutate_index,
        mutate_members=mutate_members,
    )
    fresh = fresh_store_with_sentinel(tmp_path / case, catalog)
    before = cache_objects(fresh)
    with pytest.raises(BundleError):
        import_bundle(tampered, catalog=catalog, store=fresh)
    assert cache_objects(fresh) == before
    assert_sentinel_usable(catalog, fresh)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"version": 1, "version": 1}\n',
        b'{"formula": "x"}',
        b"not json\n",
        b"\xff\xfe{}",
        b"[]\n",
        b'{"version": NaN}\n',
    ],
    ids=["duplicate-key", "non-canonical", "not-json", "not-utf8", "not-object", "constant"],
)
def test_import_rejects_malformed_index_bytes(tmp_path, catalog, store, raw):
    bundle, _ = build_valid(tmp_path, catalog, store)
    tampered = resealed(tmp_path, bundle, "malformed.tar.zst", raw_index=raw)
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    with pytest.raises(BundleError):
        import_bundle(tampered, catalog=catalog, store=fresh)
    assert cache_objects(fresh) == []


def test_import_rejects_nonregular_source_and_empty_tar(tmp_path, catalog, store):
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    with pytest.raises(BundleError, match="cannot be read"):
        import_bundle(tmp_path / "missing.tar.zst", catalog=catalog, store=fresh)
    with pytest.raises(BundleError, match="not a regular file"):
        import_bundle(tmp_path, catalog=catalog, store=fresh)
    link = tmp_path / "link.tar.zst"
    target = tmp_path / "target.tar.zst"
    write_tar_zst(target, [])
    link.symlink_to(target)
    with pytest.raises(BundleError, match="not a regular file"):
        import_bundle(link, catalog=catalog, store=fresh)
    with pytest.raises(BundleError, match="bundle is empty"):
        import_bundle(target, catalog=catalog, store=fresh)
    garbage = tmp_path / "garbage.tar.zst"
    garbage.write_bytes(b"this is not zstandard data at all")
    with pytest.raises(BundleError, match="could not read bundle"):
        import_bundle(garbage, catalog=catalog, store=fresh)
    truncated = tmp_path / "truncated.tar.zst"
    bundle, _ = build_valid(tmp_path, catalog, store)
    truncated.write_bytes(bundle.read_bytes()[:16])
    with pytest.raises(BundleError, match="could not read bundle"):
        import_bundle(truncated, catalog=catalog, store=fresh)
    with pytest.raises(TypeError, match="VerifiedResourceStore"):
        import_bundle(target, catalog=catalog, store=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="catalog must be a Catalog"):
        import_bundle(target, catalog=object(), store=fresh)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="CatalogLock"):
        import_bundle(target, catalog=catalog, store=fresh, lock=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="source must be a path"):
        import_bundle(1, catalog=catalog, store=fresh)  # type: ignore[arg-type]


def test_import_limits_leave_cache_untouched(tmp_path, catalog, store):
    bundle, _ = build_valid(tmp_path, catalog, store)
    decompressed_size = sum(info.size for info, _ in read_members(bundle))
    member_count = len(read_members(bundle))
    cases = [
        (ResourceLimits(source_bytes=bundle.stat().st_size - 1), ("source_bytes",)),
        (ResourceLimits(member_bytes=8), ("member_bytes",)),
        (ResourceLimits(max_entries=member_count - 1), None),
        (ResourceLimits(total_bytes=decompressed_size - 1), None),
    ]
    for number, (limits, keys) in enumerate(cases):
        root = tmp_path / f"limited-{number}"
        fresh = fresh_store_with_sentinel(root, catalog)
        before = cache_objects(fresh)
        limited = VerifiedResourceStore(fresh.cache, limits)
        with pytest.raises(BundleError) as caught:
            import_bundle(bundle, catalog=catalog, store=limited)
        if keys is None:
            assert caught.value.remediation is None
        else:
            assert caught.value.remediation is not None
            assert caught.value.remediation.configuration_keys == keys
        assert cache_objects(limited) == before
        assert_sentinel_usable(catalog, fresh)

    # A declared member larger than the index still fails while staging,
    # after bundle.json itself has been read within the same limit.
    index_size = len(members_by_name(bundle)["bundle.json"])

    def padded(members):
        for position, (name, data, kind) in enumerate(members):
            if name.startswith("licenses/"):
                members[position] = (name, data + b"x" * (index_size + 1), kind)
        return members

    padded_bundle = resealed(tmp_path, bundle, "padded.tar.zst", mutate_members=padded)
    fresh = fresh_store_with_sentinel(tmp_path / "padded", catalog)
    before = cache_objects(fresh)
    limited = VerifiedResourceStore(fresh.cache, ResourceLimits(member_bytes=index_size))
    with pytest.raises(BundleError, match="member limit") as caught:
        import_bundle(padded_bundle, catalog=catalog, store=limited)
    assert caught.value.remediation is not None
    assert caught.value.remediation.configuration_keys == ("member_bytes",)
    assert caught.value.remediation.summary == "A bundle member exceeds the ZIP member byte budget."
    assert cache_objects(limited) == before
    assert_sentinel_usable(catalog, fresh)


def test_bundle_error_accepts_optional_remediation():
    class DerivedRemediation(Remediation):
        pass

    remediation = Remediation("Raise the bundle budget.", configuration_keys=("source_bytes",))
    assert BundleError("invalid").remediation is None
    assert BundleError("invalid", remediation=remediation).remediation is remediation
    for value in ("retry", DerivedRemediation("retry")):
        with pytest.raises(TypeError, match="remediation must be a Remediation or None"):
            BundleError("invalid", remediation=value)


def test_import_lock_match_and_mismatches(tmp_path, catalog, store):
    bundle, _ = build_valid(tmp_path, catalog, store)
    matching = CatalogLock.create(catalog, FORMULA, transforms=(DIRECT,))
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "matching"))
    report = import_bundle(bundle, catalog=catalog, store=fresh, lock=matching)
    assert report.resources == tuple(ALL_RESOURCE_IDS)

    def tampered_lock(mutate):
        document = json.loads(matching.to_json())
        mutate(document)
        return CatalogLock.from_json(json.dumps(document))

    cases = [
        tampered_lock(lambda doc: doc["resources"][ZIP_ID].update(sha256="0" * 64)),
        tampered_lock(lambda doc: doc["resources"].pop(ZIP_ID)),
        tampered_lock(
            lambda doc: doc["records"].update(dependencies=doc["records"]["dependencies"][1:])
        ),
        tampered_lock(lambda doc: doc["records"]["resource_refs"].update(stylesheet=LOCAL_ID)),
        CatalogLock.create(catalog, PROFILE_ID),
        CatalogLock.create(catalog, LOCAL_FORMULA, transforms=(DIRECT,)),
        CatalogLock.create(catalog, FORMULA, transforms=(BAR_TO_HTML, RENDER_HTML)),
    ]
    for number, lock in enumerate(cases):
        fresh = VerifiedResourceStore(ResourceCache(tmp_path / f"lock-{number}"))
        with pytest.raises(BundleError):
            import_bundle(bundle, catalog=catalog, store=fresh, lock=lock)
        assert cache_objects(fresh) == []


def test_import_publication_failure_leaves_partial_and_retry_succeeds(
    tmp_path, catalog, store, monkeypatch
):
    bundle, _ = build_valid(tmp_path, catalog, store)
    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    original_put = VerifiedResourceStore.put
    calls = {"count": 0}

    def flaky_put(self, record, data, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk full")
        return original_put(self, record, data, **kwargs)

    monkeypatch.setattr(VerifiedResourceStore, "put", flaky_put)
    with pytest.raises(BundleError, match="published 1 resource") as caught:
        import_bundle(bundle, catalog=catalog, store=fresh)
    assert SHARED_A in str(caught.value)
    assert cache_objects(fresh) == [sha256(PROFILE_XSD).hexdigest()]
    assert_sentinel_usable(catalog, fresh)

    monkeypatch.setattr(VerifiedResourceStore, "put", original_put)
    report = import_bundle(bundle, catalog=catalog, store=fresh)
    assert set(report.imported) | set(report.existing) == set(ALL_RESOURCE_IDS)
    assert PROFILE_XSD_ID in report.existing


# -- codec ---------------------------------------------------------------------


def test_codec_round_trip_bounded_reader_and_window():
    payload = b"hello bundle " * 4096
    raw = io.BytesIO()
    writer = bundle_module._compress_writer(raw)
    try:
        writer.write(payload)
    finally:
        writer.close()
    compressed = raw.getvalue()

    reader = bundle_module._decompress_reader(io.BytesIO(compressed), max_expanded=len(payload))
    try:
        assert reader.readable() and not reader.seekable()
        assert reader.read() == payload
    finally:
        reader.close()

    limited = bundle_module._decompress_reader(io.BytesIO(compressed), max_expanded=8)
    try:
        with pytest.raises(BundleError, match="expands beyond"):
            while limited.read(4):
                pass
    finally:
        limited.close()

    import sys

    monkeypatch_window = bundle_module._WINDOW_LOG_MAX
    try:
        bundle_module._WINDOW_LOG_MAX = 10
        windowed = bundle_module._decompress_reader(
            io.BytesIO(compressed), max_expanded=len(payload)
        )
        try:
            with pytest.raises(Exception, match="too much memory"):
                windowed.read()
        finally:
            windowed.close()
    finally:
        bundle_module._WINDOW_LOG_MAX = monkeypatch_window
    assert sys.version_info


def test_missing_codec_guidance_and_no_publication(tmp_path, catalog, store, monkeypatch):
    bundle, _ = build_valid(tmp_path, catalog, store)

    def refuse(name, *args, **kwargs):
        raise ImportError("no zstd")

    monkeypatch.setattr(bundle_module.importlib, "import_module", refuse)
    with pytest.raises(BundleCodecUnavailable) as caught:
        bundle_module._compress_writer(io.BytesIO())
    message = str(caught.value)
    assert 'python -m pip install "pyxsd[bundles]"' in message
    assert "--no-index --find-links <wheel-dir>" in message
    assert "Zstandard codec is not installed for Python" in message

    def unavailable():
        raise BundleCodecUnavailable("guidance")

    monkeypatch.setattr(bundle_module, "_load_codec", unavailable)
    destination = tmp_path / "blocked.tar.zst"
    with pytest.raises(BundleCodecUnavailable, match="guidance"):
        build_bundle(resolved_formula(catalog), store, destination, catalog=catalog)
    assert not destination.exists()

    fresh = VerifiedResourceStore(ResourceCache(tmp_path / "fresh"))
    with pytest.raises(BundleCodecUnavailable, match="guidance"):
        import_bundle(bundle, catalog=catalog, store=fresh)
    assert cache_objects(fresh) == []


def test_codec_status_versions(monkeypatch):
    available, version = bundle_module._bundle_codec_status()
    assert available and version

    monkeypatch.setattr(
        bundle_module, "_load_codec", lambda: SimpleNamespace(zstd_version=lambda: "9.9")
    )
    assert bundle_module._bundle_codec_status() == (True, "9.9")
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: SimpleNamespace(zstd_version="8.8"))
    assert bundle_module._bundle_codec_status() == (True, "8.8")
    monkeypatch.setattr(
        bundle_module, "_load_codec", lambda: SimpleNamespace(zstd_version=None, __version__="7.7")
    )
    assert bundle_module._bundle_codec_status() == (True, "7.7")
    monkeypatch.setattr(bundle_module, "_load_codec", lambda: SimpleNamespace(zstd_version=None))
    assert bundle_module._bundle_codec_status() == (True, "unknown")

    def unavailable():
        raise BundleCodecUnavailable("offline guidance")

    monkeypatch.setattr(bundle_module, "_load_codec", unavailable)
    assert bundle_module._bundle_codec_status() == (False, "offline guidance")


# -- public API ----------------------------------------------------------------


def test_bundle_public_dataclasses_and_exports():
    assert issubclass(BundleError, CatalogError)
    assert issubclass(BundleCodecUnavailable, BundleError)
    assert [field.name for field in fields(BundleResource)] == [
        "resource_id",
        "member",
        "digest",
        "size",
        "archive_entry",
        "entry_sha256",
        "license",
        "source_url",
    ]
    assert [field.name for field in fields(BundleLicense)] == ["resource_id", "member", "license"]
    assert [field.name for field in fields(BundleIndex)] == [
        "version",
        "formula",
        "namespace",
        "manifest_revision",
        "release",
        "records",
        "resources",
        "notice",
        "licenses",
    ]
    assert [field.name for field in fields(BundleReport)] == [
        "formula",
        "records",
        "resources",
        "imported",
        "existing",
        "index_digest",
        "notice",
    ]
    assert [field.name for field in fields(FormulaClosure)] == ["records", "resources"]
    resource = BundleResource(
        SHARED_A, "objects/x", "x" * 64, 1, None, None, None, "https://example.invalid"
    )
    with pytest.raises(FrozenInstanceError):
        resource.size = 2  # type: ignore[misc]
