"""Compile D5's ordered identities into D2 without revisiting discovery."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import BytesIO

import pytest

from pyxsd.associations import AssociationCompiler, AssociationSettings, HintMode
from pyxsd.associations.errors import AssociationLimitError, AssociationResolutionError
from pyxsd.associations.resolution import AssociationResolver, ResolvedAssociations
from pyxsd.catalog import Catalog, CatalogResourcePolicy, FileCatalogSource, ResourceCache
from pyxsd.catalog.errors import ResourceVerificationError
from pyxsd.catalog.overlays import ProfileOverlay
from pyxsd.catalog.records import ActionSpec, ProfileRecord, ResourceRecord
from pyxsd.catalog.resources import VerifiedResourceStore
from pyxsd.pipeline.actions import AssociationPlanCompiler, ProfileCompiler
from pyxsd.pipeline.errors import PlanDefinitionError, Remediation
from pyxsd.pipeline.executor import execute_plan
from pyxsd.pipeline.plans import ValidateNode
from pyxsd.pipeline.values import Validity
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

XSD = b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="invoice" type="xs:string"/>
</xs:schema>"""
OTHER_XSD = XSD.replace(b'"invoice"', b'"other"')
XSLT = b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="1.0"/>'
SETTINGS = AssociationSettings(hints=HintMode.ADDITIVE, allow_document_catalogs=True)
DECLARED = "https://example.test/declared.xsd"
FINAL = "https://example.test/canonical.xsd"


class TrackingPolicy(RemoteResourcePolicy):
    def __init__(self):
        super().__init__(
            allowed_origins=("https://example.test",),
            allow_remote_hints=True,
            resolver=lambda _: ("93.184.216.34",),
        )
        self.reads = []
        self.bases = []
        self.substitute = {}

    def read(self, source, *, base, purpose):
        self.reads.append((source, purpose))
        self.bases.append(base)
        if isinstance(value := self.substitute.get(source), BaseException):
            raise value
        if value is not None:
            return value
        return super().read(source, base=base, purpose=purpose)


@pytest.fixture
def association_scenario(tmp_path, memory_provenance):
    from pyxsd.pipeline import FormatRef, PipelineDocument
    from pyxsd.xdm.nodes import XdmDocument

    (tmp_path / "authoritative.xsd").write_bytes(XSD)
    (tmp_path / "hint.xsd").write_bytes(XSD)
    (tmp_path / "bad.xsd").write_bytes(OTHER_XSD)
    (tmp_path / "style.xsl").write_bytes(XSLT)
    (tmp_path / "mapping.xml").write_text(
        '<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
        '<uri name="requested.xsd" uri="hint.xsd"/>'
        '<uri name="authoritative.xsd" uri="bad.xsd"/>'
        "</catalog>",
        encoding="utf-8",
    )
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        f"""
catalog_version = 1
manifest_id = "pipeline/test_association_compilation/1"
namespace = "demo"
manifest_revision = "1"
[formats.doc]
revision = "1"
representation = "xdm-document"
media_type = "text/xml"
[resources.main]
revision = "1"
path = "authoritative.xsd"
media_type = "text/xml"
sha256 = "{sha256(XSD).hexdigest()}"
[resources.remote]
revision = "1"
url = "{DECLARED}"
media_type = "application/xml"
sha256 = "{sha256(XSD).hexdigest()}"
[schemas.ubl]
revision = "1"
language = "xsd"
resource = "resource/main@1"
""",
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    tracking = TrackingPolicy()
    policy = CatalogResourcePolicy(
        catalog,
        tracking,
        store=VerifiedResourceStore(ResourceCache(tmp_path / "cache")),
    )

    def document(prolog=b"", *, body=b"<invoice/>"):
        return PipelineDocument(
            (XdmDocument.parse(BytesIO(prolog + body), base_uri=str(tmp_path / "invoice.xml")),),
            FormatRef("text/xml"),
            provenance=memory_provenance(),
        )

    def profile(*ids):
        record = ProfileRecord(
            "demo",
            "invoice",
            "1",
            source_format="format/doc@1",
            actions=[ActionSpec(id, "validate", {"schema": "schema/ubl@1"}) for id in ids],
        )
        return ProfileOverlay(str(record.id), (), overlay_id="associations").apply(record)

    return document, profile, policy, tracking


def test_association_actions_append_without_replacing_profile(association_scenario, monkeypatch):
    invoice, make_profile, policy, tracking = association_scenario
    document = invoice(
        b'<?oasis-xml-catalog catalog="mapping.xml"?>'
        b'<?xml-model href="requested.xsd"?>'
        b'<?xml-stylesheet href="style.xsl" type="text/xsl"?>'
        b'<?xml-model href="hint.xsd#fragment"?>'
    )
    profile = make_profile("ubl", "rules")
    program = AssociationCompiler(resource_policy=policy).compile(
        document,
        profile=profile,
        settings=SETTINGS,
    )
    assert [c.id for c in program.stylesheets if c.enabled] == ["association-0002"]
    assert [v.id for v in program.validations] == ["association-0001", "association-0003"]
    before = ProfileCompiler(resource_policy=policy).compile(profile, document=document)

    def forbidden(*args, **kwargs):
        pytest.fail("a D5 program must not be rediscovered or resolved")

    monkeypatch.setattr(AssociationCompiler, "compile", forbidden)
    monkeypatch.setattr(AssociationResolver, "resolve_enabled", forbidden)
    tracking.reads.clear()
    compiler = AssociationPlanCompiler(resource_policy=policy)
    plan = compiler.compile(program, document=document)
    assert program.profile is profile
    assert plan.nodes[before.terminal].dependencies == ("ubl", "rules")
    assert plan.nodes[plan.terminal].dependencies == (
        before.terminal,
        "association-0001",
        "association-0003",
    )
    for action in profile.actions:
        assert plan.nodes[action.id].adapter.action is action
        assert (
            plan.nodes[action.id].adapter.config_digest
            == before.nodes[action.id].adapter.config_digest
        )
    assert str(plan.nodes["ubl"].adapter.record_id) == "catalog:demo/schema/ubl@1"
    hint = plan.nodes["association-0001"]
    assert isinstance(hint, ValidateNode)
    assert hint.adapter.association is program.validations[0]
    assert hint.adapter.resolved_uri == program.validations[0].resolved_uri
    assert hint.adapter.content_sha256 == sha256(XSD).hexdigest()
    assert "association-0002" not in plan.nodes
    assert [(s.rsplit("/", 1)[-1], purpose) for s, purpose in tracking.reads] == [
        ("authoritative.xsd", "schema"),
        ("authoritative.xsd", "schema"),
        ("hint.xsd", "schema-hint"),
        ("hint.xsd", "schema-hint"),
        ("style.xsl", "schema-hint"),
    ]
    result = execute_plan(plan, document)
    assert result.validity is Validity.VALID
    assert result.execution_order == (
        "ubl",
        "rules",
        "association-0001",
        "association-0003",
    )
    with pytest.raises(TypeError, match="unexpected keyword"):
        compiler.compile(program, document=document, associations=())


def test_association_id_collision_fails_before_schema_compilation(association_scenario):
    invoice, make_profile, policy, tracking = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    program = replace(program, profile=make_profile("association-0001"))
    tracking.reads.clear()
    with pytest.raises(PlanDefinitionError, match="association-0001"):
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert not tracking.reads


def test_noncanonical_association_id_cannot_replace_generated_profile_node(association_scenario):
    invoice, make_profile, policy, _ = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=policy).compile(
        document,
        profile=make_profile("ubl", "rules"),
        settings=SETTINGS,
    )
    forged = replace(program, validations=(replace(program.validations[0], id="profile.actions"),))
    with pytest.raises(PlanDefinitionError, match="collides with a generated node"):
        AssociationPlanCompiler(resource_policy=policy).compile(forged, document=document)


@pytest.mark.parametrize("changed", ["bytes", "uri", "record", "record-kind", "provenance"])
def test_association_read_verifies_all_identity_evidence(association_scenario, changed):
    invoice, _, policy, tracking = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    (validation,) = program.validations
    hint = validation.resolved_uri
    if changed == "bytes":
        tracking.substitute[hint] = ResourceData(hint, OTHER_XSD)
    elif changed == "uri":
        tracking.substitute[hint] = ResourceData(hint + ".substitute", XSD)
    elif changed in ("record", "record-kind"):
        record = (
            "catalog:demo/resource/absent@1" if changed == "record" else "catalog:demo/schema/ubl@1"
        )
        program = replace(
            program,
            validations=(
                replace(
                    validation,
                    provenance=replace(validation.provenance, record_id=record),
                ),
            ),
        )
    else:
        program = replace(
            program,
            validations=(
                replace(
                    validation,
                    provenance=replace(validation.provenance, final_uri=hint + ".substitute"),
                ),
            ),
        )
    with pytest.raises(AssociationResolutionError) as error:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert error.value.code == "resource-changed"
    assert error.value.report is program.report
    assert error.value.location == validation.provenance.occurrences[0].source_location
    assert error.value.remediation is not None


def test_final_uri_denial_preserves_operational_evidence(association_scenario):
    invoice, _, policy, tracking = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    (validation,) = program.validations
    denied = ResourcePolicyError("access revoked")
    tracking.substitute[validation.resolved_uri] = denied
    with pytest.raises(AssociationResolutionError) as error:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert error.value.code == "association-resource-denied"
    assert error.value.location == validation.provenance.occurrences[0].source_location
    assert error.value.__cause__ is denied
    assert error.value.partial.report is program.report
    assert error.value.remediation is not None


def test_missing_validation_provenance_is_a_structured_error(association_scenario):
    invoice, _, policy, tracking = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    (validation,) = program.validations
    incomplete = replace(program, validations=(replace(validation, provenance=None),))
    tracking.reads.clear()

    with pytest.raises(AssociationResolutionError) as caught:
        AssociationPlanCompiler(resource_policy=policy).compile(incomplete, document=document)

    error = caught.value
    assert error.code == "resource-changed"
    assert error.association is None and error.location is None
    assert error.report is program.report
    assert error.partial.provenance is program.provenance
    assert error.remediation is not None
    assert not tracking.reads


@pytest.mark.parametrize("is_limit", [False, True])
def test_original_d5_errors_propagate_unchanged(association_scenario, is_limit):
    invoice, _, policy, tracking = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    (validation,) = program.validations
    (occurrence,) = validation.provenance.occurrences
    if is_limit:
        original = AssociationLimitError("max_associations", 1, 2, "xml-model", 2)
    else:
        partial = ResolvedAssociations(program.report, provenance=program.provenance)
        original = AssociationResolutionError(
            "association-resource-denied",
            "original denial",
            report=program.report,
            partial=partial,
            association=occurrence,
            remediation=Remediation("Restore permission"),
        )
    original.__cause__ = OSError("original cause")
    tracking.substitute[validation.resolved_uri] = original
    with pytest.raises(type(original)) as error:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert error.value is original
    assert error.value.__cause__.args == ("original cause",)
    if is_limit:
        assert (error.value.budget, error.value.observed, error.value.ordinal) == (
            "max_associations",
            2,
            2,
        )
    else:
        assert error.value.code == "association-resource-denied"
        assert error.value.location == occurrence.source_location
        assert error.value.partial is partial
        assert error.value.remediation.summary == "Restore permission"


def test_inspect_program_does_not_promote_candidates(association_scenario):
    invoice, _, policy, tracking = association_scenario
    document = invoice(b'<?xml-stylesheet href="style.xsl" type="text/xsl"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document)
    plan = AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert not tracking.reads
    assert all(node.kind not in {"validate", "transform", "sink"} for node in plan.nodes.values())
    assert execute_plan(plan, document).validity is Validity.NOT_EVALUATED


def test_inspect_program_preserves_authoritative_profile(association_scenario):
    invoice, make_profile, policy, _ = association_scenario
    document = invoice(b'<?xml-model href="bad.xsd"?>')
    profile = make_profile("ubl")
    program = AssociationCompiler(resource_policy=policy).compile(document, profile=profile)
    plan = AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert list(plan.nodes) == ["ubl"]
    assert plan.nodes["ubl"].adapter.profile is profile
    assert execute_plan(plan, document).validity is Validity.VALID


def test_verified_record_is_reopened_by_id_and_retains_redirect_identity(association_scenario):
    invoice, _, policy, _ = association_scenario
    policy = cache_policy(policy)
    record = policy.catalog.get("catalog:demo/resource/remote@1")
    assert isinstance(record, ResourceRecord)
    policy.store.put(record, ResourceData(FINAL, XSD), provenance=record.provenance)
    document = invoice(f'<?xml-model href="{DECLARED}"?>'.encode())
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    (validation,) = program.validations
    assert validation.resolved_uri == FINAL
    assert validation.provenance.record_id == str(record.id)
    plan = AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert plan.nodes["association-0001"].adapter.resource_id == record.id
    assert execute_plan(plan, document).validity is Validity.VALID

    policy.policy.allow_local_remote = False
    with pytest.raises(AssociationResolutionError) as denied:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert denied.value.code == "association-resource-denied"
    assert isinstance(denied.value.__cause__, ResourcePolicyError)
    policy.policy.allow_local_remote = True

    policy.store.cache._object_path(record.sha256).write_bytes(OTHER_XSD)
    with pytest.raises(AssociationResolutionError) as error:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert error.value.code == "resource-changed"
    assert isinstance(error.value.__cause__, ResourceVerificationError)


def test_catalog_identity_cannot_be_adopted_when_d5_had_no_record(association_scenario):
    invoice, _, policy, tracking = association_scenario
    document = invoice(f'<?xml-model href="{DECLARED}"?>'.encode())
    tracking.substitute[DECLARED] = ResourceData(DECLARED, XSD)
    program = AssociationCompiler(resource_policy=tracking).compile(document, settings=SETTINGS)
    assert program.validations[0].provenance.record_id is None
    with pytest.raises(AssociationResolutionError) as error:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert error.value.code == "resource-changed"
    assert "different catalog record" in str(error.value)


def test_unavailable_cache_retains_d3_cause(association_scenario):
    from pyxsd.catalog.errors import ResourceUnavailable

    invoice, _, policy, _ = association_scenario
    policy = cache_policy(policy)
    record = policy.catalog.get("catalog:demo/resource/remote@1")
    assert isinstance(record, ResourceRecord)
    policy.store.put(record, ResourceData(FINAL, XSD), provenance=record.provenance)
    document = invoice(f'<?xml-model href="{DECLARED}"?>'.encode())
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    policy.store.cache._object_path(record.sha256).unlink()
    with pytest.raises(AssociationResolutionError) as error:
        AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert error.value.code == "association-resource-unavailable"
    assert isinstance(error.value.__cause__, ResourceUnavailable)


def cache_policy(policy):
    return CatalogResourcePolicy(
        policy.catalog,
        RemoteResourcePolicy(
            allowed_origins=("https://example.test",),
            allow_local_remote=True,
            allow_remote_hints=True,
            resolver=lambda _: ("93.184.216.34",),
        ),
        store=policy.store,
    )


def test_stylesheet_bytes_are_verified_before_the_candidate_is_left_for_routing(
    association_scenario,
):
    invoice, _, policy, tracking = association_scenario
    document = invoice(b'<?xml-stylesheet href="style.xsl" type="text/xsl"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    (candidate,) = program.stylesheets
    assert candidate.enabled
    inconsistent = replace(
        program, stylesheets=(replace(candidate, content_sha256=sha256(XSD).hexdigest()),)
    )
    compiler = AssociationPlanCompiler(resource_policy=policy)
    with pytest.raises(AssociationResolutionError, match="stylesheet digest") as error:
        compiler.compile(inconsistent, document=document)
    assert error.value.code == "resource-changed"
    tracking.substitute[candidate.resolved_uri] = ResourceData(candidate.resolved_uri, XSLT + b" ")
    with pytest.raises(AssociationResolutionError) as error:
        compiler.compile(program, document=document)
    assert error.value.code == "resource-changed"
    assert error.value.association is candidate.association


def test_association_schematron_consumes_phase(association_scenario, tmp_path):
    invoice, _, policy, _ = association_scenario
    (tmp_path / "rules.sch").write_bytes(b"""
<schema xmlns="http://purl.oclc.org/dsdl/schematron">
  <phase id="pass"><active pattern="safe"/></phase>
  <pattern id="safe"><rule context="invoice"><assert test="true()">safe</assert></rule></pattern>
  <pattern id="fail"><rule context="invoice"><assert test="false()">fail</assert></rule></pattern>
</schema>
""")
    document = invoice(b'<?xml-model href="rules.sch" phase="pass"?>')
    program = AssociationCompiler(resource_policy=policy).compile(document, settings=SETTINGS)
    plan = AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert execute_plan(plan, document).validity is Validity.VALID


def test_empty_authoritative_profile_accepts_validations(association_scenario):
    invoice, make_profile, policy, _ = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=policy).compile(
        document,
        profile=make_profile(),
        settings=SETTINGS,
    )
    plan = AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert plan.terminal == "association-0001"
    assert execute_plan(plan, document).validity is Validity.VALID


def test_authoritative_profile_requires_its_catalog_policy(association_scenario):
    invoice, make_profile, policy, tracking = association_scenario
    document = invoice()
    program = AssociationCompiler(resource_policy=policy).compile(
        document,
        profile=make_profile("ubl"),
    )
    with pytest.raises(PlanDefinitionError, match="requires a CatalogResourcePolicy"):
        AssociationPlanCompiler(resource_policy=tracking).compile(program, document=document)


def test_unrecorded_association_can_use_authorizing_policy_without_catalog(association_scenario):
    invoice, _, _, tracking = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    program = AssociationCompiler(resource_policy=tracking).compile(document, settings=SETTINGS)
    plan = AssociationPlanCompiler(resource_policy=tracking).compile(program, document=document)
    assert execute_plan(plan, document).validity is Validity.VALID


def test_xsd_hint_reuses_its_own_xml_base_for_reauthorization(association_scenario):
    invoice, _, policy, tracking = association_scenario
    document = invoice(
        body=(
            b'<invoice xml:base="other.xml" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
            b' xsi:noNamespaceSchemaLocation="hint.xsd"/>'
        )
    )
    program = AssociationCompiler(resource_policy=policy).compile(
        document,
        settings=SETTINGS,
    )
    hint = program.validations[0]
    occurrence = hint.provenance.occurrences[0]
    assert occurrence.base_uri is not None and occurrence.base_uri.endswith("/other.xml")
    tracking.bases.clear()
    plan = AssociationPlanCompiler(resource_policy=policy).compile(program, document=document)
    assert tracking.bases == [occurrence.base_uri]
    assert plan.nodes["association-0001"].adapter.association is hint


def test_sink_only_authoritative_profile_keeps_real_sink_as_root(association_scenario):
    from pyxsd.pipeline import XmlFileSink
    from pyxsd.pipeline.actions import ActionAdapterRegistry

    invoice, _, policy, _ = association_scenario
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    sink = ActionSpec("save", "sink", {"input": "input", "destination": "file"})
    record = ProfileRecord("demo", "invoice", "1", source_format="format/doc@1", actions=(sink,))
    profile = ProfileOverlay(str(record.id), (), overlay_id="sink").apply(record)
    program = AssociationCompiler(resource_policy=policy).compile(
        document, profile=profile, settings=SETTINGS
    )
    actions = ActionAdapterRegistry(sinks={"xdm-document": lambda **_: XmlFileSink()})
    plan = AssociationPlanCompiler(resource_policy=policy, actions=actions).compile(
        program, document=document
    )
    assert plan.terminal == "association-0001"
    assert plan.nodes["save"].destination == "file"


def test_profile_extension_selection_survives_association_combination(
    association_scenario, tmp_path
):
    from pyxsd import ExtensionInventory, ExtensionPolicy
    from pyxsd.catalog import CatalogId, ResolvedExtensions

    invoice, make_profile, policy, tracking = association_scenario
    (tmp_path / "profile.toml").write_text(
        """
catalog_version = 1
manifest_id = "pipeline/test_association_compilation/2"
namespace = "demo"
manifest_revision = "1"
[profiles.invoice]
revision = "1"
source_format = "format/doc@1"
actions = [{ id = "ubl", kind = "validate", schema = "schema/ubl@1" }]
""",
        encoding="utf-8",
    )
    catalog = Catalog.load(
        [
            FileCatalogSource(tmp_path / "catalog.toml"),
            FileCatalogSource(tmp_path / "profile.toml"),
        ]
    )
    policy = CatalogResourcePolicy(
        catalog, tracking, store=VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    )
    document = invoice(b'<?xml-model href="hint.xsd"?>')
    profile = make_profile("ubl")
    program = AssociationCompiler(resource_policy=policy).compile(
        document,
        profile=profile,
        settings=SETTINGS,
    )
    row = ResolvedExtensions(
        target=CatalogId.parse("catalog:demo/schema/ubl@1"),
        binding="xsd",
        policy=ExtensionPolicy(operations="off", extension_validation="off"),
        collections=(),
        claims=(),
        inventory=ExtensionInventory((), (), ()),
        owners=(profile.base_id,),
        action="ubl",
    )
    from pyxsd.pipeline import Pipeline

    pipeline = Pipeline(catalog=catalog, resource_policy=policy)
    plan = AssociationPlanCompiler(resource_policy=policy).compile(
        program, document=document, extensions=(row,), extension_policy=row.policy
    )
    assert plan._extension_selection is not None
    assert plan._extension_selection.rows == (row,)
    assert execute_plan(plan, document).validity is Validity.VALID
    assert pipeline.run(plan, document).validity is Validity.VALID
    assert pipeline.run(plan, document, extension_policy=row.policy).validity is Validity.VALID
    with pytest.raises(PlanDefinitionError, match="differs"):
        pipeline.run(
            plan,
            document,
            extension_policy=ExtensionPolicy(operations="off", extension_validation="enforce"),
        )

    direct = replace(row, owners=())
    direct_plan = AssociationPlanCompiler(resource_policy=policy).compile(
        program, document=document, extensions=(direct,), extension_policy=row.policy
    )
    assert direct_plan._extension_selection is None
    assert execute_plan(direct_plan, document).validity is Validity.VALID
    assert pipeline.run(direct_plan, document).validity is Validity.VALID
