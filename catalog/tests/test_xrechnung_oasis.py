"""Real OASIS mapping, caller override, and profile/hint boundary proof.

All three proofs run against the installed official catalog, its packaged
OASIS XML catalog, and the verified pinned UBL archive. The session ``assets``
fixture supplies the verified cache; an autouse guard rejects every HTTP or
socket attempt made inside a test body.
"""

from __future__ import annotations

import hashlib
import socket
import urllib.request
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import quoteattr

import pytest

from pyxsd.associations.compiler import AssociationCompiler
from pyxsd.associations.errors import AssociationResolutionError
from pyxsd.associations.model import (
    AssociationSettings,
    HintMode,
    XmlModelAssociation,
    XsdAssociation,
)
from pyxsd.catalog import (
    Catalog,
    CatalogRef,
    CatalogResourcePolicy,
    FetchMode,
    ResourceRecord,
    VerifiedResourceStore,
    XmlCatalog,
    XmlCatalogResolver,
)
from pyxsd.catalog.overlays import ProfileOverlay, ResolvedProfile
from pyxsd.catalog.records import ProfileRecord
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm.nodes import XdmDocument

NS = "catalog:pyxsd.official"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
UBL_INVOICE_NS = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
HTTP_UBL = "http://docs.oasis-open.org/ubl/os-UBL-2.3/xsd/maindoc/UBL-Invoice-2.3.xsd"
HTTPS_UBL = "https://docs.oasis-open.org/ubl/os-UBL-2.3/xsd/maindoc/UBL-Invoice-2.3.xsd"
UBL_RESOURCE_ID = f"{NS}/resource/ubl-invoice-2.3-xsd@2021-06-15"
UBL_CATALOG_ID = f"{NS}/resource/ubl-oasis-catalog@1"
PROFILE_ID = f"{NS}/profile/xrechnung-invoice@1"
UBL_IMPORT = "../common/UBL-CommonAggregateComponents-2.3.xsd"
UBL_IMPORTED_MEMBER = "xsd/common/UBL-CommonAggregateComponents-2.3.xsd"
UBL_MEMBER_SOURCE = (
    f"https://docs.oasis-open.org/ubl/os-UBL-2.3/xsd/maindoc/UBL-Invoice-2.3.xsd#{UBL_RESOURCE_ID}"
)
UBL_IMPORTED_SOURCE = (
    "https://docs.oasis-open.org/ubl/os-UBL-2.3/xsd/common/"
    "UBL-CommonAggregateComponents-2.3.xsd"
    f"#{UBL_RESOURCE_ID}"
)


class _NoNetworkTransport:
    """Fail a test if a policy reaches the network for bytes."""

    def fetch(self, url: str, *, limits: object) -> object:
        raise AssertionError(f"network fetch attempted: {url}")


class _NoNetworkResolver:
    """Fail a test if a policy performs hostname resolution."""

    def __call__(self, host: str, port: int) -> object:
        raise AssertionError(f"network resolution attempted: {host}")


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch, assets: SimpleNamespace) -> None:
    """Reject HTTP and socket attempts after the session assets are cached."""

    def deny_urlopen(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"HTTP request attempted: {args!r}")

    def deny_connect(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"socket connection attempted: {args!r}")

    monkeypatch.setattr(urllib.request, "urlopen", deny_urlopen)
    monkeypatch.setattr(socket, "create_connection", deny_connect)
    monkeypatch.setattr(socket.socket, "connect", deny_connect)
    monkeypatch.setattr(socket, "getaddrinfo", deny_connect)
    monkeypatch.setattr(socket, "gethostbyname", deny_connect)


def _offline_policy(catalog: Catalog, store: VerifiedResourceStore) -> CatalogResourcePolicy:
    return CatalogResourcePolicy(
        catalog,
        RemoteResourcePolicy(
            allow_remote_hints=True,
            allow_local_remote=True,
            transport=_NoNetworkTransport(),  # type: ignore[arg-type]
            resolver=_NoNetworkResolver(),  # type: ignore[arg-type]
        ),
        store=store,
        fetch_mode=FetchMode.OFFLINE,
    )


def _compiler(
    catalog: Catalog,
    assets: SimpleNamespace,
    resolver: XmlCatalogResolver | None = None,
    *,
    policy: CatalogResourcePolicy | None = None,
) -> AssociationCompiler:
    return AssociationCompiler(
        catalog=catalog,
        verified_store=assets.store,
        resource_policy=_offline_policy(catalog, assets.store) if policy is None else policy,
        uri_resolver=resolver,
    )


def _packaged_catalog(catalog: Catalog, assets: SimpleNamespace) -> SimpleNamespace:
    record = catalog.get(UBL_CATALOG_ID)
    assert isinstance(record, ResourceRecord)
    view = assets.store.read_local(record, provenance=record.provenance)
    data = view.read_bytes()
    assert view.digest == record.sha256
    assert hashlib.sha256(data).hexdigest() == record.sha256
    parsed = XmlCatalog.parse(data, uri=view.source)
    return SimpleNamespace(
        resolver=XmlCatalogResolver(parsed),
        data=data,
        source=view.source,
        view=view,
    )


def _document(xml: str, *, document_uri: str | None = None) -> PipelineDocument:
    parsed = XdmDocument.parse(BytesIO(xml.encode()), document_uri=document_uri)
    return PipelineDocument(
        (parsed,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def _write_xsd(path: Path, namespace: str) -> bytes:
    content = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="{namespace}">'
        '<xs:element name="Invoice" type="xs:string"/>'
        "</xs:schema>"
    ).encode()
    path.write_bytes(content)
    return content


def _catalog_bytes(entries: list[tuple[str, str]], *, next_catalog: str | None = None) -> bytes:
    items = "".join(
        f"<uri name={quoteattr(name)} uri={quoteattr(target)}/>" for name, target in entries
    )
    following = "" if next_catalog is None else f"<nextCatalog catalog={quoteattr(next_catalog)}/>"
    return (
        f'<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">{items}{following}</catalog>'
    ).encode()


def test_packaged_oasis_catalog_resolves_exact_ubl_resource_offline(
    catalog: Catalog, assets: SimpleNamespace
) -> None:
    package = _packaged_catalog(catalog, assets)
    target = CatalogRef.parse(UBL_RESOURCE_ID)
    record = catalog.resolve(target)
    assert isinstance(record, ResourceRecord)
    assert record.id == target.to_id()

    for url in (HTTP_UBL, HTTPS_UBL):
        assert package.resolver.resolve_uri(url) == UBL_RESOURCE_ID
        assert package.resolver.resolve_system(url) == UBL_RESOURCE_ID
        uri_resolution = package.resolver.locate_uri(url)
        system_resolution = package.resolver.locate_system(url)
        assert uri_resolution is not None and uri_resolution.location == UBL_RESOURCE_ID
        assert system_resolution is not None and system_resolution.location == UBL_RESOURCE_ID
        assert uri_resolution.catalogs == (package.source,)
        assert system_resolution.catalogs == (package.source,)

    policy = _offline_policy(catalog, assets.store)
    data = policy.read(UBL_RESOURCE_ID, base=None, purpose="schema")
    assert data.source_id == UBL_MEMBER_SOURCE
    assert hashlib.sha256(data.content).hexdigest() == record.entry_sha256

    cached = assets.store.cached(
        record, provenance=record.provenance, authorize=lambda _record, _origins: None
    )
    assert cached is not None
    assert cached.digest == record.entry_sha256
    assert cached.archive is not None
    member = cached.archive.read_member(record.archive_entry)
    assert member.digest == record.entry_sha256
    assert member.read_bytes() == data.content

    # The imported member resolves beside the selected verified member; both
    # are the unmodified upstream bytes from the pinned archive.
    assert UBL_IMPORT.encode() in data.content
    imported = cached.archive.read_member(UBL_IMPORTED_MEMBER)
    sibling = policy.read(UBL_IMPORT, base=data.source_id, purpose="schema")
    assert sibling.source_id == UBL_IMPORTED_SOURCE
    assert sibling.content == imported.read_bytes()
    assert imported.digest == hashlib.sha256(sibling.content).hexdigest()


def test_caller_oasis_override_and_additive_dedup(
    catalog: Catalog, assets: SimpleNamespace, tmp_path: Path
) -> None:
    package = _packaged_catalog(catalog, assets)
    policy = _offline_policy(catalog, assets.store)

    override_path = tmp_path / "override.xsd"
    override_bytes = _write_xsd(override_path, "urn:example:override")
    caller_catalog = tmp_path / "caller.xml"
    caller_catalog.write_bytes(_catalog_bytes([(HTTPS_UBL, override_path.name)]))
    caller_resolver = XmlCatalogResolver(
        XmlCatalog.parse(caller_catalog.read_bytes(), uri=caller_catalog.as_uri())
    )
    hint_document = _document(
        f'<?xml-model href="{HTTPS_UBL}" schematypens="{XSD_NS}"?>'
        f'<Invoice xmlns="{UBL_INVOICE_NS}"/>'
    )

    overridden = _compiler(catalog, assets, caller_resolver, policy=policy).compile(
        hint_document, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    (validation,) = overridden.validations
    assert validation.resolved_uri == str(override_path.resolve())
    assert validation.language == "xsd"
    assert validation.namespace == "urn:example:override"
    assert dict(validation.options) == {}
    assert validation.provenance.content_sha256 == hashlib.sha256(override_bytes).hexdigest()
    assert validation.provenance.catalogs == (caller_catalog.as_uri(),)

    # The caller resolver belongs only to that compiler; a compiler built
    # without it neither inherits the override nor resolves the remote hint.
    with pytest.raises(AssociationResolutionError) as caught:
        _compiler(catalog, assets, policy=policy).compile(
            hint_document, settings=AssociationSettings(hints=HintMode.ADDITIVE)
        )
    assert caught.value.code == "association-resource-unavailable"

    # A separate compiler with the packaged catalog resolves the same hint to
    # the canonical verified UBL resource instead of the local override.
    packaged = _compiler(catalog, assets, package.resolver, policy=policy).compile(
        hint_document, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    (canonical,) = packaged.validations
    ubl_record = catalog.get(UBL_RESOURCE_ID)
    assert isinstance(ubl_record, ResourceRecord)
    assert canonical.resolved_uri == UBL_MEMBER_SOURCE
    assert canonical.provenance.content_sha256 == ubl_record.entry_sha256
    assert canonical.provenance.catalogs == (package.source,)

    # An additive catalog chain maps a different schema while delegating the
    # standard UBL URL to the packaged catalog. The xml-model and XSD hints
    # for that URL collapse; the different schema stays a second validation.
    secondary_url = "https://example.test/secondary.xsd"
    secondary_path = tmp_path / "secondary.xsd"
    secondary_bytes = _write_xsd(secondary_path, "urn:example:secondary")
    chain_catalog = tmp_path / "chain.xml"
    chain_catalog.write_bytes(
        _catalog_bytes([(secondary_url, secondary_path.name)], next_catalog=package.source)
    )

    def load_packaged(uri: str) -> bytes:
        assert uri == package.source, uri
        return package.data

    chain_resolver = XmlCatalogResolver(
        XmlCatalog.parse(chain_catalog.read_bytes(), uri=chain_catalog.as_uri()),
        loader=load_packaged,
    )
    duplicates = _document(
        f'<?xml-model href="{HTTPS_UBL}" schematypens="{XSD_NS}"?>'
        f'<?xml-model href="{secondary_url}" schematypens="{XSD_NS}"?>'
        f'<Invoice xmlns="{UBL_INVOICE_NS}" xmlns:xsi="{XSI_NS}" '
        f'xsi:schemaLocation="{UBL_INVOICE_NS} {HTTPS_UBL}"/>'
    )
    program = _compiler(catalog, assets, chain_resolver, policy=policy).compile(
        duplicates, settings=AssociationSettings(hints=HintMode.ADDITIVE)
    )
    assert len(program.validations) == 2
    canonical_validation, secondary_validation = program.validations
    assert canonical_validation.id == "association-0001"
    assert canonical_validation.resolved_uri == UBL_MEMBER_SOURCE
    assert canonical_validation.namespace == UBL_INVOICE_NS
    assert canonical_validation.phase is None
    assert dict(canonical_validation.options) == {}
    assert canonical_validation.provenance.content_sha256 == ubl_record.entry_sha256
    occurrences = canonical_validation.provenance.occurrences
    assert len(occurrences) == 2
    assert isinstance(occurrences[0], XmlModelAssociation)
    assert isinstance(occurrences[1], XsdAssociation)
    assert canonical_validation.provenance.catalogs == (
        chain_catalog.as_uri(),
        package.source,
    )

    assert secondary_validation.id == "association-0002"
    assert secondary_validation.resolved_uri == str(secondary_path.resolve())
    assert secondary_validation.namespace == "urn:example:secondary"
    assert (
        secondary_validation.provenance.content_sha256
        == hashlib.sha256(secondary_bytes).hexdigest()
    )
    assert len(secondary_validation.provenance.occurrences) == 1


def _xrechnung_profile(catalog: Catalog) -> ResolvedProfile:
    record = catalog.resolve(PROFILE_ID)
    assert isinstance(record, ProfileRecord)
    return ProfileOverlay(str(record.id), (), overlay_id="oasis-proof").apply(record)


def _assert_profile_shape(profile: ResolvedProfile) -> None:
    actions = profile.actions
    assert [(action.id, action.kind) for action in actions] == [
        ("ubl-xsd", "validate"),
        ("en16931", "validate"),
        ("xrechnung-rules", "validate"),
        ("ubl", "bind"),
        ("invoice-valid", "gate"),
    ]
    assert [action.values["schema"] for action in actions if action.kind == "validate"] == [
        "schema/ubl-invoice-2.3@1",
        "schema/en16931-ubl-1.3.16@1",
        "schema/xrechnung-ubl-3.0.2@1",
    ]
    assert actions[-1].values["require"] == ("ubl-xsd", "en16931", "xrechnung-rules")


def test_document_hints_cannot_replace_xrechnung_profile(
    catalog: Catalog, assets: SimpleNamespace, tmp_path: Path
) -> None:
    profile = _xrechnung_profile(catalog)
    record = catalog.resolve(PROFILE_ID)
    assert profile.base_id == record.id
    _assert_profile_shape(profile)
    before = profile.actions

    # With hints off, the document catalog points at an absent file and the
    # hint names the standard URL; compilation succeeds with no read and no
    # change to the profile's exact schema IDs or gate.
    absent = tmp_path / "absent.xml"
    off_document = _document(
        '<?oasis-xml-catalog catalog="absent.xml"?>'
        f'<?xml-model href="{HTTPS_UBL}" schematypens="{XSD_NS}"?>'
        f'<Invoice xmlns="{UBL_INVOICE_NS}"/>',
        document_uri=str(tmp_path / "invoice.xml"),
    )
    off = _compiler(catalog, assets).compile(
        off_document, profile=profile, settings=AssociationSettings(hints=HintMode.OFF)
    )
    assert off.profile is not None
    assert off.profile is profile
    assert off.profile.actions == before
    _assert_profile_shape(off.profile)
    assert off.validations == ()
    assert off.stylesheets == ()
    assert off.catalogs == ()
    assert off.provenance.enabled is False
    assert [association.catalog for association in off.report.catalogs] == [absent.name]

    # With the independent document-catalog opt-in, both enabled modes may
    # add a resolved association, while the profile stays exactly as authored.
    hint_schema = tmp_path / "document-hint.xsd"
    hint_bytes = _write_xsd(hint_schema, "urn:example:document-hint")
    document_catalog = tmp_path / "doc-cat.xml"
    document_catalog.write_bytes(_catalog_bytes([(HTTPS_UBL, hint_schema.name)]))
    document = _document(
        '<?oasis-xml-catalog catalog="doc-cat.xml"?>'
        f'<?xml-model href="{HTTPS_UBL}" schematypens="{XSD_NS}"?>'
        f'<Invoice xmlns="{UBL_INVOICE_NS}"/>',
        document_uri=str(tmp_path / "invoice.xml"),
    )
    for mode in (HintMode.ADDITIVE, HintMode.DOCUMENT):
        program = _compiler(catalog, assets).compile(
            document,
            profile=profile,
            settings=AssociationSettings(hints=mode, allow_document_catalogs=True),
        )
        assert program.profile is not None
        assert program.profile is profile
        assert program.profile.actions == before
        _assert_profile_shape(program.profile)
        assert len(program.validations) == 1
        validation = program.validations[0]
        assert validation.id == "association-0001"
        assert validation.resolved_uri == str(hint_schema.resolve())
        assert validation.namespace == "urn:example:document-hint"
        assert validation.provenance.content_sha256 == hashlib.sha256(hint_bytes).hexdigest()
        assert len(program.catalogs) == 1
        assert program.catalogs[0].association.catalog == "doc-cat.xml"

    # Without that independent opt-in the document catalog is not consulted
    # even in an enabled mode; the unresolved remote hint is an operational
    # failure and the profile remains untouched.
    with pytest.raises(AssociationResolutionError) as caught:
        _compiler(catalog, assets).compile(
            document,
            profile=profile,
            settings=AssociationSettings(hints=HintMode.ADDITIVE),
        )
    assert caught.value.code == "association-resource-unavailable"
    assert profile.actions == before
    _assert_profile_shape(profile)
