"""Format detection uses only the admitted document and read-only evidence."""

import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256

import pytest

import pyxsd.pipeline.formats as formats
from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode
from pyxsd.catalog import Catalog, FormatRecord
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    ResourceBag,
    SourceRef,
)
from pyxsd.pipeline.formats import DetectionEvidence, FormatRegistry
from pyxsd.xdm import XdmAtomic, as_xdm
from pyxsd.xdm.nodes import XdmDocument

_INVOICE = b'<ubl:Invoice xmlns:ubl="urn:invoice"/>'


def _xml_document(content=_INVOICE, *, media="application/xml", name="invoice.xml"):
    source = SourceRef(name, "https://example.test/input/")
    tree = XdmDocument.parse(content, source_name=name)
    return PipelineDocument((tree,), FormatRef(media), provenance=DocumentProvenance(source))


def _format(name, *, representation="xdm-document", **selectors):
    return FormatRecord(
        namespace="test", name=name, revision="1", representation=representation, **selectors
    )


def _candidate_id(material):
    return f"candidate-{sha256(material.encode('utf-8')).hexdigest()[:24]}"


def test_equal_top_candidates_require_explicit_selection():
    invoice_document = _xml_document()
    ubl_format = _format("ubl", media_type="application/xml")
    generic_xml_format = _format("generic", media_type="application/xml")
    inspection = FormatRegistry((ubl_format, generic_xml_format)).inspect(invoice_document)
    assert inspection.formats.ambiguous is True
    assert inspection.formats.selected is None
    first, second = inspection.formats.candidates
    assert (first.record_id, second.record_id) == (generic_xml_format.id, ubl_format.id)
    assert first.score == second.score > 0
    assert first.candidate_id == _candidate_id("catalog:test/format/generic@1")
    assert second.candidate_id == _candidate_id("catalog:test/format/ubl@1")
    assert first.format.catalog_id == "catalog:test/format/generic@1"
    assert first.format.representation == "xdm-document"
    assert (
        inspection.formats
        == FormatRegistry((generic_xml_format, ubl_format)).inspect(invoice_document).formats
    )

    selected = inspection.select(first.candidate_id)
    assert selected.explicit is True
    assert selected.candidate is first
    assert inspection.formats.selected is None
    with pytest.raises(KeyError, match="candidate-unknown"):
        inspection.formats.select("candidate-unknown")


def test_declared_format_bypasses_detectors_and_preserves_full_runtime_value():
    record = _format("ubl", root_namespaces=("urn:invoice",))

    def unexpected_probe(_document):
        pytest.fail("an explicit source_format must bypass probes")

    registry = FormatRegistry((record,), probes={record.id: unexpected_probe})
    declared = FormatRef("application/custom", "p", "2", "bundle", representation="xdm-document")
    inspection = registry.inspect(_xml_document(), source_format=declared)
    (candidate,) = inspection.formats.candidates
    assert inspection.formats.selected == inspection.select(candidate.candidate_id)
    assert inspection.formats.selected.explicit is True
    assert inspection.formats.ambiguous is False
    assert candidate.format is declared
    assert candidate.record_id is None
    assert candidate.candidate_id == _candidate_id(
        '["application/custom","p","2","bundle",null,"xdm-document"]'
    )
    assert [evidence.code for evidence in candidate.evidence] == ["declared-format"]

    catalog_format = replace(declared, catalog_id=str(record.id))
    (candidate,) = registry.inspect(
        _xml_document(), source_format=catalog_format
    ).formats.candidates
    assert candidate.format is catalog_format
    assert candidate.record_id == record.id
    assert candidate.candidate_id == _candidate_id(str(record.id))


def test_runtime_candidate_identity_includes_all_normalized_dimensions():
    registry = FormatRegistry()
    document = _xml_document()
    base = FormatRef(
        "application/xml", profile="p", version="1", packaging="single", representation="binary"
    )

    def identify(format):
        return registry.inspect(document, source_format=format).formats.candidates[0].candidate_id

    assert identify(base) == identify(replace(base, media_type=" Application/XML ; Charset=UTF-8 "))
    identities = {
        identify(base),
        identify(replace(base, media_type="text/xml")),
        identify(replace(base, profile=None)),
        identify(replace(base, version="2")),
        identify(replace(base, packaging=None)),
        identify(replace(base, representation=None)),
    }
    assert len(identities) == 6


def test_wrong_catalog_kind_cannot_identify_an_explicit_format():
    with pytest.raises(ValueError, match="format"):
        FormatRegistry().inspect(
            _xml_document(),
            source_format=FormatRef("application/xml", catalog_id="catalog:x/schema/y@1"),
        )


def test_expanded_root_outranks_media_and_suffix_and_evidence_is_ordered():
    # The local name alone matches both records, but the namespace matches only UBL.
    generic = _format(
        "generic",
        media_type="text/xml",
        extensions=("xml",),
        root_namespaces=("urn:other",),
        root_local_names=("Invoice",),
    )
    invoice = _format("ubl", root_namespaces=("urn:invoice",), root_local_names=("Invoice",))
    inspection = FormatRegistry((generic, invoice)).inspect(
        _xml_document(media=" TEXT/XML ; charset=UTF-8 ", name="https://example.test/bill.XML?q=1")
    )
    assert inspection.formats.ambiguous is False
    assert inspection.formats.selected is None
    ranked = inspection.formats.candidates
    assert [candidate.record_id for candidate in ranked] == [invoice.id, generic.id]
    assert ranked[0].score > ranked[1].score
    assert ranked[0].format.media_type == "text/xml"
    assert [(item.code, item.value) for item in ranked[0].evidence] == [
        ("root-name", "{urn:invoice}Invoice")
    ]
    assert [(item.code, item.value) for item in ranked[1].evidence] == [
        ("media-type", "text/xml"),
        ("suffix", "xml"),
    ]
    assert inspection.select(ranked[0].candidate_id).explicit is True
    assert inspection.source == SourceRef(
        "https://example.test/bill.XML?q=1",
        "https://example.test/input/",
        sha256(_INVOICE).hexdigest(),
    )


def test_root_selectors_can_match_only_namespace_or_local_name_on_element_input():
    tree = XdmDocument.parse(_INVOICE, base_uri="https://example.test/actual")
    document = PipelineDocument(
        (tree.root_element,),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("invoice")),
    )
    records = (
        _format("namespace", root_namespaces=("urn:invoice",)),
        _format("local", root_local_names=("Invoice",)),
        _format("mismatch", root_namespaces=("urn:invoice",), root_local_names=("Other",)),
    )
    inspection = FormatRegistry(records).inspect(document)
    assert [candidate.record_id for candidate in inspection.formats.candidates] == [
        records[1].id,
        records[0].id,
    ]
    assert all(
        candidate.evidence[0].value == "{urn:invoice}Invoice"
        for candidate in inspection.formats.candidates
    )
    assert inspection.source.base_uri == "https://example.test/actual"


@pytest.mark.parametrize(
    ("media", "payload", "prefix"),
    [
        ("application/pdf", b"%PDF-1.4\n", "255044462d"),
        ("application/zip", b"PK\x05\x06" + bytes(18), "504b0506"),
    ],
)
def test_magic_detects_as_xdm_binary_without_suffix_or_specific_media(media, payload, prefix):
    binary = _format("binary", representation="binary", media_type=media)
    misleading_xml = _format("xml", media_type="application/octet-stream")
    document = PipelineDocument(
        as_xdm(payload),
        FormatRef("application/octet-stream"),
        provenance=DocumentProvenance(SourceRef("opaque")),
    )
    (atomic,) = document.xdm
    assert isinstance(atomic, XdmAtomic) and atomic.type_name.endswith("}base64Binary")
    inspection = FormatRegistry((misleading_xml, binary)).inspect(document)
    (candidate,) = inspection.formats.candidates
    assert candidate.record_id == binary.id
    assert candidate.format.representation == "binary"
    assert [(item.code, item.value) for item in candidate.evidence] == [("magic-bytes", prefix)]
    assert inspection.source.sha256 == sha256(payload).hexdigest()
    assert inspection.associations.associations == ()

    unknown = document.replace_xdm(as_xdm(b"unknown"), action_id="replace")
    assert FormatRegistry((binary,)).inspect(unknown).formats.candidates == ()


def test_package_member_evidence_requires_all_members_and_reads_only_names(monkeypatch):
    package = _format(
        "package", representation="resource-package", package_members=("manifest.xml", "data/item")
    )
    partial = _format(
        "partial", representation="resource-package", package_members=("manifest.xml", "missing")
    )
    origin = SourceRef("bundle", sha256="a" * 64)
    bag = ResourceBag(
        PipelineResource.from_bytes(member, b"not XML", origin=origin)
        for member in ("data/item", "manifest.xml")
    )

    def no_reads(*_args, **_kwargs):
        pytest.fail("package inspection must not read or parse member bytes")

    monkeypatch.setattr(PipelineResource, "read_bytes", no_reads)
    monkeypatch.setattr(PipelineResource, "to_xdm", no_reads)
    document = PipelineDocument(
        (),
        FormatRef("application/octet-stream"),
        provenance=DocumentProvenance(origin),
        resources=bag,
    )
    inspection = FormatRegistry((partial, package)).inspect(document)
    (candidate,) = inspection.formats.candidates
    assert candidate.format.representation == "resource-package"
    assert [(item.code, item.value) for item in candidate.evidence] == [
        ("package-member", "data/item"),
        ("package-member", "manifest.xml"),
    ]
    assert inspection.source is origin


def test_only_applicable_representation_is_probed_and_fallback_can_be_selected():
    map_record = _format("mapping", representation="xdm-map")
    seq_record = _format("sequence", representation="xdm-sequence")

    def probe(document):
        assert len(document.xdm) == 1
        return [
            DetectionEvidence("probe", "z", 3, "a"),
            DetectionEvidence("probe", "a", 3, "z"),
            DetectionEvidence("probe", "a", 3, "a"),
        ]

    registry = FormatRegistry((map_record, seq_record), probes={map_record.id: probe})
    source = SourceRef("mapping")
    provenance = DocumentProvenance(source)
    media = FormatRef("application/example")
    document = PipelineDocument(as_xdm({"key": 1}), media, provenance=provenance)
    inspection = registry.inspect(document)
    (candidate,) = inspection.formats.candidates
    assert candidate.record_id == map_record.id
    assert candidate.score == 9
    assert [(item.value, item.origin) for item in candidate.evidence] == [
        ("a", "a"),
        ("a", "z"),
        ("z", "a"),
    ]
    assert inspection.source is source

    for items in (as_xdm("a singleton string"), as_xdm([1, 2])):
        sequence = PipelineDocument(items, media, provenance=provenance)
        (fallback,) = registry.inspect(sequence).formats.candidates
        assert fallback.record_id == seq_record.id
        assert [item.code for item in fallback.evidence] == ["representation"]


def test_opaque_non_uri_source_name_can_supply_suffix():
    # SourceRef permits these display names even if URL parsing rejects them.
    document = _xml_document(name="http://[invoice.XML", media=";custom")
    record = _format("xml", extensions=("xml",))
    (candidate,) = FormatRegistry((record,)).inspect(document).formats.candidates
    assert [(item.code, item.value) for item in candidate.evidence] == [("suffix", "xml")]
    assert candidate.format.media_type == ";custom"


def test_byte_less_source_keeps_distinct_association_pi_content():
    from pyxsd.xdm.document import _ElementCaptureDocument, _ElementSourceIndex
    from pyxsd.xdm.nodes import _Builder

    source = SourceRef("synthetic")
    registry = FormatRegistry()

    def inspect(href):
        tree = _ElementCaptureDocument(
            source_name=source.source_id,
            source_index=_ElementSourceIndex(source.source_id),
            document_uri=None,
            base_uri=None,
        )
        builder = _Builder(tree)
        builder.processing_instruction("xml-model", f'href="{href}"')
        builder.start_element("root", {})
        builder.end_element("root")
        tree._finalize_document_order()
        return registry.inspect(
            PipelineDocument(
                (tree,), FormatRef("application/xml"), provenance=DocumentProvenance(source)
            )
        )

    before, after = inspect("first.rng"), inspect("second.rng")
    assert before.source == after.source == source
    assert before.source.sha256 is None
    assert before.association_pis == (("xml-model", 'href="first.rng"'),)
    assert after.association_pis == (("xml-model", 'href="second.rng"'),)
    assert before.associations.xml_models[0].source_location is None


def test_candidate_and_inspection_are_immutable_snapshots():
    inspection = FormatRegistry((_format("xml", media_type="application/xml"),)).inspect(
        _xml_document()
    )
    (candidate,) = inspection.formats.candidates
    evidence = list(candidate.evidence)
    candidates = [candidate]
    pis = [("xml-model", 'href="schema.rng"')]
    candidate_copy = replace(candidate, evidence=evidence)
    formats_copy = replace(inspection.formats, candidates=candidates)
    inspection_copy = replace(inspection, association_pis=pis)
    evidence.clear()
    candidates.clear()
    pis.clear()
    assert candidate_copy == candidate
    assert formats_copy == inspection.formats
    assert inspection_copy.association_pis == (("xml-model", 'href="schema.rng"'),)
    with pytest.raises(FrozenInstanceError):
        candidate.score = 0


def test_truncated_candidate_id_collision_is_an_inspection_error(monkeypatch):
    class CollidingDigest:
        def __init__(self, material):
            self._digest = sha256(material).hexdigest()

        def hexdigest(self):
            return "a" * 24 + self._digest[24:]

    monkeypatch.setattr(formats, "sha256", CollidingDigest)
    records = (_format("one"), _format("two"))
    with pytest.raises(
        ValueError, match=r"candidate ID collision.*catalog:test/format/(one|two)@1"
    ):
        FormatRegistry(records).inspect(_xml_document())


def test_inspect_preserves_d5_report_and_full_pi_evidence_without_resource_reads(monkeypatch):
    calls = []

    class RecordingCompiler(AssociationCompiler):
        def compile(self, document, *, profile=None, settings):
            program = super().compile(document, profile=profile, settings=settings)
            calls.append((settings, program))
            return program

    catalog = Catalog.load(())

    def no_reads(*_args, **_kwargs):
        pytest.fail("D5 inspection must not touch policy or catalog resolution")

    class NoReadPolicy:
        read = parse = no_reads

    monkeypatch.setattr(Catalog, "resolve", no_reads)
    monkeypatch.setattr(Catalog, "get", no_reads)
    monkeypatch.setattr(AssociationCompiler, "_enabled_resolver", no_reads)
    compiler = RecordingCompiler(catalog=catalog, resource_policy=NoReadPolicy())
    registry = FormatRegistry(
        (_format("xml", media_type="application/xml"),), association_compiler=compiler
    )
    catalog_pi = 'catalog="https://example.test/catalog.xml"'
    model_pi = 'href="missing.rng" group="main"'
    style_pi = 'href="missing.xsl" type="text/xsl"'
    invalid_pi = "invalid-" + "x" * 300
    content = (
        f"<?oasis-xml-catalog {catalog_pi}?>\n<?xml-model {model_pi}?>\n"
        f"<?xml-stylesheet {style_pi}?>\n<?xml-model {invalid_pi}?>\n"
        '<?ignored href="example"?>\n'
        '<root xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:noNamespaceSchemaLocation="missing.xsd"/>'
    ).encode()
    document = _xml_document(content)
    inspection = registry.inspect(document)
    settings, program = calls[0]
    assert settings.hints is HintMode.INSPECT and not settings.allow_document_catalogs
    assert program.validations == program.catalogs == ()
    assert program.stylesheets[0].enabled is False
    report = inspection.associations
    assert report is program.report
    assert report.source == "invoice.xml"
    assert len(report.associations) == 4
    assert report.catalogs[0].source_location.span.start == 0
    assert report.xml_models[0].href == "missing.rng"
    assert report.decisions[0].selected is False
    assert report.xsd_associations[0].source_location is not None
    (issue,) = report.issues
    assert issue.code == "association-pseudo-attributes-invalid"
    assert issue.location.span.start == content.index(b"<?xml-model invalid-")
    assert inspection.association_pis == (
        ("oasis-xml-catalog", catalog_pi),
        ("xml-model", model_pi),
        ("xml-stylesheet", style_pi),
        ("xml-model", invalid_pi),
    )
    assert [
        (item.origin, item.value)
        for item in inspection.formats.candidates[0].evidence
        if item.code == "association"
    ] == [
        ("oasis-xml-catalog", catalog_pi),
        ("xml-model", model_pi),
        ("xml-stylesheet", style_pi),
        ("xsi:noNamespaceSchemaLocation", "missing.xsd"),
    ]

    selected = registry.inspect(
        document,
        association_settings=AssociationSettings(group="main", allow_document_catalogs=True),
    )
    assert selected.associations.decisions[0].selected is True
    assert calls[1][1].validations == calls[1][1].catalogs == ()
    assert selected.association_pis == inspection.association_pis
    off = registry.inspect(document, association_settings=AssociationSettings(hints=HintMode.OFF))
    assert off.associations == report
    for mode in (HintMode.ADDITIVE, HintMode.DOCUMENT):
        with pytest.raises(ValueError, match="INSPECT or OFF"):
            registry.inspect(document, association_settings=AssociationSettings(hints=mode))
    assert len(calls) == 3


def test_format_and_d5_inspection_do_not_import_engines_or_executable_providers():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys

prefixes = (
    "pyxsd.xslt", "weasyprint", "pyxsd.providers",
    "pyxsd.pipeline.providers", "pyxsd.pipeline.xslt", "pyxsd.pipeline.weasyprint",
)

class BlockExecutionImports:
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == prefix or fullname.startswith(prefix + ".") for prefix in prefixes):
            raise AssertionError("inspection imported " + fullname)

sys.meta_path.insert(0, BlockExecutionImports())
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.pipeline.formats import FormatRegistry
from pyxsd.xdm.nodes import XdmDocument

tree = XdmDocument.parse(b'<?xml-stylesheet href="x.xsl" type="text/xsl"?><root/>')
document = PipelineDocument(
    (tree,), FormatRef("application/xml"), provenance=DocumentProvenance(SourceRef("input.xml"))
)
inspection = FormatRegistry().inspect(document)
assert inspection.associations.stylesheets[0].href == "x.xsl"
assert not any(
    name == prefix or name.startswith(prefix + ".") for name in sys.modules for prefix in prefixes
)
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
