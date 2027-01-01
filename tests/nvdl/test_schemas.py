"""NVDL schema loading: detection, options, policy closure, and cache identity."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest

from pyxsd.catalog import (
    Catalog,
    CatalogDefinitionError,
    FileCatalogSource,
    ResourceCache,
    VerifiedResourceStore,
    XmlCatalog,
    XmlCatalogResolver,
)
from pyxsd.exceptions import ValidationError
from pyxsd.locations import IssueLocation, PathStep, SourceTextSpan
from pyxsd.namespaces import (
    XML_NS,
    XSD_NS,
    NamespaceBindings,
    NamespaceContext,
    parse_with_namespaces,
)
from pyxsd.nvdl.adapters import CandidateAdapterRegistry, CandidateSchemaAdapter
from pyxsd.nvdl.constants import PREDEFINED_SCHEMA_NS, RELAXNG_COMPACT_LEGACY_MEDIA_TYPE
from pyxsd.nvdl.errors import NvdlDiagnostic, NvdlLimitError, NvdlSchemaError, NvdlScriptError
from pyxsd.nvdl.model import FullOption, NvdlLimits, SchemaReference, SimpleOption
from pyxsd.nvdl.schemas import (
    CandidateContext,
    CompiledCandidateSchema,
    NvdlSchemaLoader,
    SchemaContext,
    SchemaInput,
    SchemaResourceIdentity,
)
from pyxsd.pipeline.errors import CapabilityUnavailable
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.resource_refs import resolve_reference
from pyxsd.validation import ValidationReport
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

RNG_NS = "http://relaxng.org/ns/structure/1.0"
SCHEMATRON_NS = "http://purl.oclc.org/dsdl/schematron"
STRUCTURE_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
VALID_XSD = f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root" type="xs:string"/></xs:schema>'
INVALID_XSD = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root" type="xs:missing"/></xs:schema>'
)
VALID_RNG = (
    f'<grammar xmlns="{RNG_NS}"><start><element name="root"><empty/></element></start></grammar>'
)
INVALID_RNG = f'<grammar xmlns="{RNG_NS}"><start><ref name="missing"/></start></grammar>'
VALID_RNC = "start = element root { empty }\n"
DTD_XSD = '<!DOCTYPE xs:schema [<!ENTITY x "y">]>' + VALID_XSD
EXTERNAL_XSD = '<!DOCTYPE xs:schema [<!ENTITY x SYSTEM "file:///etc/hostname">]>' + VALID_XSD
ALL_LANGUAGES = frozenset(
    {
        "xsd",
        "relaxng",
        "relaxng-compact",
        "schematron",
        "nvdl",
        "predefined",
        "text/x-custom",
    }
)


def _both_spellings(path: Path, content: bytes) -> dict[str, bytes]:
    resolved = path.resolve()
    return {str(path): content, str(resolved): content}


class _ResolvingPolicy:
    """A policy honoring the contract RecordingPolicy does not: resolve bases."""

    def __init__(self, resources):
        self.resources = dict(resources)
        self.reads = []
        self.parses = []

    def read(self, source, *, base, purpose):
        self.reads.append((source, base, purpose))
        resolved = (
            resolve_reference(source, base=base, resolve_symlinks=False)
            if base is not None
            else source
        )
        candidates = [resolved, source]
        candidate_path = Path(resolved)
        candidates.extend([str(candidate_path), str(candidate_path.resolve())])
        for candidate in candidates:
            if candidate in self.resources:
                return ResourceData(candidate, self.resources[candidate])
        raise ResourcePolicyError(f"unknown test resource {source!r}")

    def parse(self, data, context):
        self.parses.append((data, context))
        return parse_with_namespaces(
            io.BytesIO(data.content),
            context,
            policy=XmlParserPolicy.strict(),
            limits=XmlLimits(max_bytes=1_000_000, max_depth=64),
        )


def _element(tag: str, attrib: dict[str, str] | None = None, children=(), text=None):
    element = ET.Element(tag, attrib or {})
    element.text = text
    for child in children:
        element.append(child)
    return element


def _xsd_element(attrib=None, children=()):
    element = _element(f"{{{XSD_NS}}}schema", attrib)
    for child in children:
        element.append(child)
    return element


def ref_uri(uri, schema_type=None, base=None, namespace=None):
    return SchemaReference(
        uri=uri,
        schema_type=schema_type,
        base_uri=base,
        namespace_context=NamespaceBindings.from_mapping(namespace or {}),
    )


def ref_text(text, media=None, base=None, namespace=None):
    return SchemaReference(
        text=text,
        schema_type=media,
        base_uri=base,
        namespace_context=NamespaceBindings.from_mapping(namespace or {}),
    )


def ref_element(element, media=None, base=None, namespace=None, inline_name=None):
    return SchemaReference(
        element=element,
        inline_name=inline_name if inline_name is not None else element.tag,
        schema_type=media,
        base_uri=base,
        namespace_context=NamespaceBindings.from_mapping(namespace or {}),
    )


class FakeNative:
    """A native-compilation stand-in whose ``require_valid`` is observable."""

    def __init__(self, valid=True):
        self.valid = valid
        self.calls = 0

    def require_valid(self):
        self.calls += 1
        if not self.valid:
            report = ValidationReport()
            report.add_error("fake native schema is invalid", code="fake-invalid")
            raise ValidationError("fake native schema is invalid", report)


class FakeAdapter:
    """A candidate adapter recording compile calls and returning fixed entries."""

    adapter_id = "test.fake"

    def __init__(
        self,
        languages=ALL_LANGUAGES,
        *,
        effective_options=None,
        native=None,
        bad_arg=None,
        capability_error=None,
        rewrite_content=None,
        rewrite_result=None,
        nested_factory=None,
        compile_result=None,
    ):
        self.languages = frozenset(languages)
        self._effective = effective_options
        self._native = native
        self._bad_arg = bad_arg
        self._capability_error = capability_error
        self._rewrite_content = rewrite_content
        self._rewrite_result = rewrite_result
        self._nested_factory = nested_factory
        self._compile_result = compile_result
        self.compile_calls = []
        self.rewrite_calls = []
        self.nested_entries = []

    def compile(self, schema, context):
        self.compile_calls.append((schema, context))
        if self._nested_factory is not None:
            child = self._nested_factory(schema, len(self.compile_calls))
            if child is not None:
                self.nested_entries.append(context.load_nested(child))
        if self._capability_error is not None:
            raise self._capability_error
        if self._bad_arg is not None and any(
            option.arg == self._bad_arg for option in context.options
        ):
            raise ValueError(f"unparseable option argument {self._bad_arg!r}")
        if self._compile_result is not None:
            return self._compile_result
        if callable(self._effective):
            effective = self._effective(context.options)
        elif self._effective is None:
            effective = {}
        else:
            effective = self._effective
        return CompiledCandidateSchema(
            identity=schema.identity,
            adapter_id=self.adapter_id,
            language=schema.language,
            schema=schema,
            effective_options=dict(effective),
            native=self._native,
            attribute_mode=context.attribute_mode,
        )

    def rewrite_attributes(self, schema):
        self.rewrite_calls.append(schema)
        if self._rewrite_result is not None:
            return self._rewrite_result
        if self._rewrite_content is not None:
            return replace(schema, content=self._rewrite_content, element=None)
        return schema

    def validate(self, candidate, context):
        raise NotImplementedError("candidate validation arrives in Task 7")


def make_loader(
    *,
    fake=None,
    registry=None,
    policy=None,
    limits=None,
    catalog=None,
    resource_store=None,
    uri_resolver=None,
):
    if fake is None:
        fake = FakeAdapter()
    if registry is None:
        registry = CandidateAdapterRegistry([fake])
    loader = NvdlSchemaLoader(
        resource_policy=policy,
        catalog=catalog,
        resource_store=resource_store,
        uri_resolver=uri_resolver,
        registry=registry,
        limits=limits,
    )
    return loader, fake


def xsd_policy_loader(tmp_path, name="root.xsd", content=VALID_XSD, **kwargs):
    """A loader over the shared recording policy serving one local XSD path."""
    policy = kwargs.pop("policy_factory")(_both_spellings(tmp_path / name, content.encode()))
    loader, fake = make_loader(policy=policy, **kwargs)
    return loader, fake, policy


# -- detection: inline text ------------------------------------------------------


def test_inline_text_requires_media_type():
    loader, fake = make_loader()
    with pytest.raises(NvdlScriptError) as caught:
        loader.load(ref_text(VALID_RNC))
    assert caught.value.code == "nvdl-schema-type-required"
    assert fake.compile_calls == []


@pytest.mark.parametrize(
    "schema_type", ["application/relax-ng-compact-syntax", " Application/Relax-Ng-Compact-Syntax "]
)
def test_inline_text_rnc_standard_media_type(tmp_path, schema_type):
    loader, fake = make_loader()
    base = str(tmp_path / "inline.rnc")
    entry = loader.load(ref_text(VALID_RNC, schema_type, base=base))
    assert entry.language == "relaxng-compact"
    assert entry.diagnostics == ()
    schema, _context = fake.compile_calls[0]
    assert schema.content == VALID_RNC.encode("utf-8")
    stream = schema.open_stream()
    assert stream.name == base
    assert stream.read() == VALID_RNC.encode("utf-8")


def test_inline_text_legacy_rnc_media_type_warns_once(tmp_path):
    loader, _ = make_loader()
    entry = loader.load(
        ref_text(VALID_RNC, RELAXNG_COMPACT_LEGACY_MEDIA_TYPE, base=str(tmp_path / "i.rnc"))
    )
    assert entry.language == "relaxng-compact"
    assert len(entry.diagnostics) == 1
    assert entry.diagnostics[0].code == "nvdl-legacy-rnc-media-type"
    assert entry.diagnostics[0].severity == "warning"


def test_inline_text_xml_uses_root_namespace():
    loader, fake = make_loader()
    entry = loader.load(ref_text(VALID_XSD, "application/xml"))
    assert entry.language == "xsd"
    assert fake.compile_calls[0][0].element is not None


def test_inline_text_unknown_root_namespace_is_capability_failure():
    loader, _ = make_loader()
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(ref_text('<doc xmlns="urn:unknown"/>', "application/xml"))
    assert caught.value.code == "nvdl-unknown-schema-language"
    assert caught.value.remediation is not None


def test_inline_text_other_media_type_is_the_language():
    loader, fake = make_loader()
    entry = loader.load(ref_text("custom payload", "text/x-custom"))
    assert entry.language == "text/x-custom"
    assert fake.compile_calls[0][0].content == b"custom payload"


def test_inline_text_malformed_xml_is_schema_error():
    loader, _ = make_loader()
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(ref_text("<xs:schema", "application/xml"))
    assert caught.value.code == "nvdl-schema-malformed-xml"


# -- detection: inline element ---------------------------------------------------


def test_inline_element_uses_root_namespace():
    loader, fake = make_loader()
    element = _xsd_element(children=[_element(f"{{{XSD_NS}}}element", {"name": "root"})])
    entry = loader.load(ref_element(element))
    assert entry.language == "xsd"
    assert fake.compile_calls[0][0].element is not None
    assert fake.compile_calls[0][0].element is not element


def test_inline_element_root_namespace_wins_over_schema_type():
    loader, _ = make_loader()
    element = _xsd_element(children=[_element(f"{{{XSD_NS}}}element", {"name": "root"})])
    entry = loader.load(ref_element(element, media="application/xml"))
    assert entry.language == "xsd"


@pytest.mark.parametrize(
    "tag,language",
    [
        (f"{{{RNG_NS}}}grammar", "relaxng"),
        (f"{{{SCHEMATRON_NS}}}schema", "schematron"),
        (f"{{{STRUCTURE_NS}}}rules", "nvdl"),
        (f"{{{PREDEFINED_SCHEMA_NS}}}allow", "predefined"),
    ],
)
def test_inline_element_recognized_root_namespaces(tag, language):
    content = {
        "relaxng": VALID_RNG,
        "schematron": f'<schema xmlns="{SCHEMATRON_NS}"/>',
        "nvdl": f'<rules xmlns="{STRUCTURE_NS}"/>',
        "predefined": f'<allow xmlns="{PREDEFINED_SCHEMA_NS}"/>',
    }[language]
    element = ET.fromstring(content)
    loader, _ = make_loader()
    entry = loader.load(ref_element(element))
    assert entry.language == language


def test_inline_element_unknown_namespace_without_media_type_fails():
    loader, _ = make_loader()
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(ref_element(ET.fromstring('<doc xmlns="urn:unknown"/>')))
    assert caught.value.code == "nvdl-unknown-schema-language"


def test_inline_element_unknown_namespace_with_media_type_uses_media_type():
    loader, _ = make_loader()
    entry = loader.load(
        ref_element(ET.fromstring('<doc xmlns="urn:unknown"/>'), media="text/x-custom")
    )
    assert entry.language == "text/x-custom"


def test_inline_element_no_namespace_root_is_unknown():
    loader, _ = make_loader()
    with pytest.raises(CapabilityUnavailable):
        loader.load(ref_element(ET.Element("grammar")))


def test_inline_element_nonstandard_tag_falls_back_to_inline_name():
    loader, _ = make_loader()
    comment = ET.Comment("payload")
    entry = loader.load(
        SchemaReference(
            element=comment,
            inline_name=f"{{{PREDEFINED_SCHEMA_NS}}}reject",
            namespace_context=NamespaceBindings.from_mapping({}),
        )
    )
    assert entry.language == "predefined"


# -- detection: referenced schemas -------------------------------------------------


def test_referenced_xml_without_media_type_uses_root_namespace(tmp_path, policy_factory):
    loader, fake, policy = xsd_policy_loader(tmp_path, policy_factory=policy_factory)
    entry = loader.load(ref_uri(str(tmp_path / "root.xsd")))
    assert entry.language == "xsd"
    assert entry.schema.media_type == "application/xml"
    assert policy.reads[0][2] == "schema"
    assert len(fake.compile_calls) == 1


def test_referenced_rng_with_xml_media_type(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.rng", VALID_RNG.encode()))
    loader, _ = make_loader(policy=policy)
    entry = loader.load(ref_uri(str(tmp_path / "root.rng"), "application/xml"))
    assert entry.language == "relaxng"


def test_referenced_non_xml_without_schema_type_requires_it(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", VALID_RNC.encode()))
    loader, fake = make_loader(policy=policy)
    with pytest.raises(NvdlScriptError) as caught:
        loader.load(ref_uri(str(tmp_path / "root.rnc")))
    assert caught.value.code == "nvdl-schema-type-required"
    assert fake.compile_calls == []


def test_referenced_other_media_type_is_not_xml_parsed(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.bin", b"not xml"))
    loader, _ = make_loader(policy=policy)
    entry = loader.load(ref_uri(str(tmp_path / "root.bin"), "text/x-custom"))
    assert entry.language == "text/x-custom"
    assert policy.parses == []


def test_referenced_legacy_rnc_warns_once(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", VALID_RNC.encode()))
    loader, _ = make_loader(policy=policy)
    entry = loader.load(ref_uri(str(tmp_path / "root.rnc"), RELAXNG_COMPACT_LEGACY_MEDIA_TYPE))
    assert entry.language == "relaxng-compact"
    assert [d.code for d in entry.diagnostics] == ["nvdl-legacy-rnc-media-type"]


@pytest.mark.parametrize("suffix", ["#part", "#"])
def test_referenced_fragment_is_rejected_before_any_read(tmp_path, policy_factory, suffix):
    policy = policy_factory({})
    loader, _ = make_loader(policy=policy)
    with pytest.raises(NvdlScriptError) as caught:
        loader.load(ref_uri(str(tmp_path / "root.xsd") + suffix, "application/xml"))
    assert caught.value.code == "nvdl-schema-fragment-unsupported"
    assert policy.reads == []


def test_referenced_malformed_media_type_is_rejected_before_read(tmp_path, policy_factory):
    policy = policy_factory({})
    loader, _ = make_loader(policy=policy)
    with pytest.raises(NvdlScriptError) as caught:
        loader.load(ref_uri(str(tmp_path / "root.xsd"), "xml"))
    assert caught.value.code == "nvdl-invalid-media-type"
    assert policy.reads == []


def test_referenced_unknown_xml_root_is_capability_failure(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.xml", b'<doc xmlns="urn:x"/>'))
    loader, _ = make_loader(policy=policy)
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(ref_uri(str(tmp_path / "root.xml"), "application/xml"))
    assert caught.value.code == "nvdl-unknown-schema-language"


def test_unknown_language_without_adapter_has_remediation(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.bin", b"payload"))
    fake = FakeAdapter(languages={"xsd"})
    loader, _ = make_loader(fake=fake, policy=policy)
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(ref_uri(str(tmp_path / "root.bin"), "text/x-unknown"))
    assert caught.value.remediation is not None
    assert caught.value.remediation.alternatives == ("test.fake",)
    assert caught.value.capabilities == ("text/x-unknown",)


def test_catalog_reference_without_catalog_is_capability_failure(policy_factory):
    policy = policy_factory({})
    loader, _ = make_loader(policy=policy)
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert caught.value.code == "nvdl-catalog-not-configured"
    assert caught.value.remediation is not None
    assert policy.reads == []


# -- options ---------------------------------------------------------------------


def _option_loader(fake):
    return make_loader(fake=fake)


def test_required_supported_option_is_effective():
    fake = FakeAdapter(effective_options={"urn:option:phase": "check"})
    loader, _ = _option_loader(fake)
    entry = loader.load(
        ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
        options=(SimpleOption("urn:option:phase", "check", True),),
    )
    assert dict(entry.effective_options) == {"urn:option:phase": "check"}
    assert entry.diagnostics == ()


def test_required_option_must_match_adapter_capability():
    fake = FakeAdapter(effective_options={})
    loader, _ = _option_loader(fake)
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(
            ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
            options=(SimpleOption("urn:option:phase", "check", True),),
        )
    assert caught.value.remediation is not None
    assert caught.value.code == "nvdl-option-unsupported"


def test_optional_unknown_option_warns_and_has_no_effect():
    fake = FakeAdapter(effective_options={})
    loader, _ = _option_loader(fake)
    entry = loader.load(
        ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
        options=(
            SimpleOption(
                "urn:option:phase",
                "check",
                False,
                location=IssueLocation("s.nvdl", (PathStep("option", 1),)),
            ),
        ),
    )
    assert [d.code for d in entry.diagnostics] == ["nvdl-option-ignored"]
    assert entry.diagnostics[0].severity == "warning"
    assert entry.diagnostics[0].location is not None


def test_required_option_value_mismatch_fails():
    fake = FakeAdapter(effective_options={"urn:option:phase": "other"})
    loader, _ = _option_loader(fake)
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(
            ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
            options=(SimpleOption("urn:option:phase", "check", True),),
        )
    assert caught.value.code == "nvdl-option-value-mismatch"
    assert caught.value.remediation is not None


def test_optional_option_value_mismatch_warns():
    fake = FakeAdapter(effective_options={"urn:option:phase": "other"})
    loader, _ = _option_loader(fake)
    entry = loader.load(
        ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
        options=(SimpleOption("urn:option:phase", "check", False),),
    )
    assert [d.code for d in entry.diagnostics] == ["nvdl-option-value-mismatch"]


def test_option_argument_parse_failure_is_capability_failure():
    fake = FakeAdapter(bad_arg="bogus")
    loader, _ = _option_loader(fake)
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(
            ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
            options=(SimpleOption("urn:option:phase", "bogus", True),),
        )
    assert caught.value.code == "nvdl-option-argument-invalid"
    assert isinstance(caught.value.__cause__, ValueError)


def test_adapter_capability_failure_propagates_unchanged():
    error = CapabilityUnavailable("custom-capability", "nope", remediation=None)
    fake = FakeAdapter(capability_error=error)
    loader, _ = _option_loader(fake)
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(ref_text(VALID_RNC, "application/relax-ng-compact-syntax"))
    assert caught.value is error


def test_adapter_value_error_without_options_propagates():
    fake = FakeAdapter(bad_arg="anything")
    # bad_arg only triggers through an option; use a compile-result-free fake
    # whose compile raises through the capability path instead.
    fake._bad_arg = None

    def boom(schema, context):
        raise ValueError("boom")

    fake.compile = boom  # type: ignore[method-assign]
    loader, _ = _option_loader(fake)
    with pytest.raises(ValueError, match="boom"):
        loader.load(ref_text(VALID_RNC, "application/relax-ng-compact-syntax"))


def test_full_option_without_must_support_is_optional():
    fake = FakeAdapter(effective_options={})
    loader, _ = _option_loader(fake)
    entry = loader.load(
        ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
        options=(FullOption("urn:option:phase", "check", None),),
    )
    assert [d.code for d in entry.diagnostics] == ["nvdl-option-ignored"]
    assert fake.compile_calls[0][1].options[0].must_support is False


def test_invalid_option_type_fails_before_any_read(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", VALID_XSD.encode()))
    loader, _ = make_loader(policy=policy)
    with pytest.raises(TypeError):
        loader.load(ref_uri(str(tmp_path / "root.xsd")), options=(object(),))  # type: ignore[arg-type]
    assert policy.reads == []


def test_non_bool_attribute_mode_fails():
    loader, _ = make_loader()
    with pytest.raises(TypeError):
        loader.load(ref_text(VALID_RNC, "application/relax-ng-compact-syntax"), attribute_mode=1)  # type: ignore[arg-type]


# -- native semantic gate ----------------------------------------------------------


def test_semantically_invalid_xsd_is_operational_and_not_cached(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "bad.xsd", INVALID_XSD.encode()))
    loader, fake = make_loader(policy=policy)
    reference = ref_uri(str(tmp_path / "bad.xsd"), "application/xml")
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(reference)
    error = caught.value
    assert error.code == "nvdl-schema-invalid"
    assert error.chain
    assert error.chain[-1].language == "xsd"
    assert error.chain[-1].location.endswith("bad.xsd")
    assert error.diagnostics
    assert isinstance(error.__cause__, ValidationError)
    assert loader.closure == ()
    with pytest.raises(NvdlSchemaError):
        loader.load(reference)
    assert len(fake.compile_calls) == 2


def test_semantically_invalid_relaxng_is_operational_and_not_cached(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "bad.rng", INVALID_RNG.encode()))
    loader, fake = make_loader(policy=policy)
    reference = ref_uri(str(tmp_path / "bad.rng"), "application/xml")
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(reference)
    assert caught.value.chain[-1].language == "relaxng"
    assert isinstance(caught.value.__cause__, ValidationError)
    with pytest.raises(NvdlSchemaError):
        loader.load(reference)
    assert len(fake.compile_calls) == 2


def test_inline_element_with_non_schema_root_fails_native_gate():
    loader, _ = make_loader()
    element = _element(f"{{{XSD_NS}}}element", {"name": "root"})
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(ref_element(element))
    assert caught.value.code == "nvdl-schema-invalid"


def test_adapter_native_schema_is_gated_without_probe():
    native = FakeNative(valid=False)
    fake = FakeAdapter(native=native)
    loader, _ = make_loader(fake=fake)
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(ref_text("payload", "text/x-custom"))
    assert "fake native schema is invalid" in str(caught.value)
    assert native.calls == 1


def test_adapter_native_schema_satisfies_gate_for_invalid_content():
    native = FakeNative(valid=True)
    fake = FakeAdapter(native=native)
    loader, _ = make_loader(fake=fake)
    entry = loader.load(ref_text(INVALID_XSD, "application/xml"))
    assert entry.native is native
    assert native.calls == 1


def test_rewrite_returning_non_schema_input_fails():
    fake = FakeAdapter(rewrite_result=object())
    loader, _ = make_loader(fake=fake)
    with pytest.raises(TypeError):
        loader.load(ref_text("payload", "text/x-custom"), attribute_mode=True)


def test_compile_returning_wrong_type_fails():
    fake = FakeAdapter(compile_result=object())
    loader, _ = make_loader(fake=fake)
    with pytest.raises(TypeError):
        loader.load(ref_text("payload", "text/x-custom"))


# -- resolution, policy, and transitive reads --------------------------------------


def test_base_uri_resolution_and_read_provenance(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", VALID_XSD.encode()))
    loader, _ = make_loader(policy=policy)
    base = str(tmp_path / "script.nvdl")
    entry = loader.load(ref_uri("root.xsd", "application/xml", base=base))
    assert entry.identity.location.endswith("root.xsd")
    assert len(policy.reads) == 1
    source, read_base, purpose = policy.reads[0]
    assert source.endswith("root.xsd")
    assert read_base == base
    assert purpose == "schema"


def test_relative_reference_without_base_keeps_authored_source(policy_factory):
    policy = policy_factory({"root.xsd": VALID_XSD.encode()})
    loader, _ = make_loader(policy=policy)
    loader.load(ref_uri("root.xsd", "application/xml"))
    assert policy.reads[0] == ("root.xsd", None, "schema")


def test_oasis_location_resolution_before_read(tmp_path, policy_factory):
    catalog_text = (
        '<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
        '<uri name="https://example.test/schemas/root.xsd" '
        'uri="https://example.test/mapped/root.xsd"/></catalog>'
    )
    document = XmlCatalog.parse(
        catalog_text.encode("utf-8"), uri="https://example.test/catalog.xml"
    )
    resolver = XmlCatalogResolver(document)
    policy = policy_factory({"https://example.test/mapped/root.xsd": VALID_XSD.encode()})
    loader, _ = make_loader(policy=policy, uri_resolver=resolver)
    entry = loader.load(ref_uri("https://example.test/schemas/root.xsd", "application/xml"))
    assert entry.identity.location == "https://example.test/mapped/root.xsd"
    assert policy.reads == [("https://example.test/mapped/root.xsd", None, "schema")]


def test_oasis_without_match_keeps_resolved_location(tmp_path, policy_factory):
    catalog_text = '<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog"/>'
    document = XmlCatalog.parse(
        catalog_text.encode("utf-8"), uri="https://example.test/catalog.xml"
    )
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", VALID_XSD.encode()))
    loader, _ = make_loader(policy=policy, uri_resolver=XmlCatalogResolver(document))
    loader.load(ref_uri(str(tmp_path / "root.xsd"), "application/xml"))
    assert policy.reads[0][0].endswith("root.xsd")


def test_no_policy_local_file_and_relative_include(tmp_path):
    (tmp_path / "types.xsd").write_text(
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:simpleType name="Number">'
        '<xs:restriction base="xs:int"/></xs:simpleType></xs:schema>',
        encoding="utf-8",
    )
    (tmp_path / "root.xsd").write_text(
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:include schemaLocation="types.xsd"/>'
        '<xs:element name="root" type="Number"/></xs:schema>',
        encoding="utf-8",
    )
    loader, _ = make_loader()
    entry = loader.load(ref_uri("root.xsd", base=str(tmp_path / "script.nvdl")))
    assert entry.language == "xsd"


def test_no_policy_missing_file_is_schema_error(tmp_path):
    loader, _ = make_loader()
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(ref_uri(str(tmp_path / "missing.xsd"), "application/xml"))
    assert caught.value.code == "nvdl-schema-unavailable"
    assert isinstance(caught.value.__cause__, OSError)


def test_no_policy_remote_reference_never_touches_transport(monkeypatch):
    import urllib.request

    def trap(*args, **kwargs):
        raise AssertionError("network transport attempted")

    monkeypatch.setattr(urllib.request, "urlopen", trap)
    loader, _ = make_loader()
    with pytest.raises(ResourcePolicyError, match="remote"):
        loader.load(ref_uri("https://example.test/root.xsd", "application/xml"))


@pytest.mark.parametrize("content", [DTD_XSD, EXTERNAL_XSD])
def test_root_dtd_rejected_without_policy(tmp_path, content):
    (tmp_path / "root.xsd").write_text(content, encoding="utf-8")
    loader, _ = make_loader()
    with pytest.raises(ResourcePolicyError):
        loader.load(ref_uri(str(tmp_path / "root.xsd"), "application/xml"))


@pytest.mark.parametrize("content", [DTD_XSD, EXTERNAL_XSD])
def test_root_dtd_rejected_with_caller_policy(tmp_path, policy_factory, content):
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", content.encode()))
    loader, _ = make_loader(policy=policy)
    with pytest.raises(ResourcePolicyError):
        loader.load(ref_uri(str(tmp_path / "root.xsd"), "application/xml"))
    assert len(policy.reads) == 1


def test_transitive_dtd_rejected_without_policy(tmp_path):
    (tmp_path / "bad.xsd").write_text(DTD_XSD, encoding="utf-8")
    (tmp_path / "root.xsd").write_text(
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:include schemaLocation="bad.xsd"/>'
        '<xs:element name="root" type="xs:string"/></xs:schema>',
        encoding="utf-8",
    )
    loader, _ = make_loader()
    with pytest.raises(ResourcePolicyError):
        loader.load(ref_uri(str(tmp_path / "root.xsd"), "application/xml"))


def test_transitive_dtd_rejected_with_caller_policy(tmp_path):
    resources = {}
    resources.update(_both_spellings(tmp_path / "bad.xsd", DTD_XSD.encode()))
    resources.update(
        _both_spellings(
            tmp_path / "root.xsd",
            (
                f'<xs:schema xmlns:xs="{XSD_NS}"><xs:include schemaLocation="bad.xsd"/>'
                '<xs:element name="root" type="xs:string"/></xs:schema>'
            ).encode(),
        )
    )
    policy = _ResolvingPolicy(resources)
    loader, _ = make_loader(policy=policy)
    with pytest.raises(ResourcePolicyError):
        loader.load(ref_uri(str(tmp_path / "root.xsd"), "application/xml"))
    assert all(purpose == "schema" for _, _, purpose in policy.reads)
    assert any(source.endswith("bad.xsd") for source, _, _ in policy.reads)


def test_transitive_include_reads_carry_schema_purpose(tmp_path):
    resources = {}
    resources.update(
        _both_spellings(
            tmp_path / "types.xsd",
            (
                f'<xs:schema xmlns:xs="{XSD_NS}"><xs:simpleType name="Number">'
                '<xs:restriction base="xs:int"/></xs:simpleType></xs:schema>'
            ).encode(),
        )
    )
    resources.update(
        _both_spellings(
            tmp_path / "root.xsd",
            (
                f'<xs:schema xmlns:xs="{XSD_NS}"><xs:include schemaLocation="types.xsd"/>'
                '<xs:element name="root" type="Number"/></xs:schema>'
            ).encode(),
        )
    )
    policy = _ResolvingPolicy(resources)
    loader, _ = make_loader(policy=policy)
    entry = loader.load(ref_uri(str(tmp_path / "root.xsd"), "application/xml"))
    assert entry.language == "xsd"
    assert {purpose for _, _, purpose in policy.reads} == {"schema"}
    assert any(source.endswith("types.xsd") for source, _, _ in policy.reads)


# -- inline context retention --------------------------------------------------------


def test_inline_xsd_element_retains_prefix_and_relative_include(tmp_path):
    (tmp_path / "inc.xsd").write_text(
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:simpleType name="Number">'
        '<xs:restriction base="xs:int"/></xs:simpleType></xs:schema>',
        encoding="utf-8",
    )
    root = _xsd_element(
        {"targetNamespace": "urn:example"},
        children=[
            _element(f"{{{XSD_NS}}}include", {"schemaLocation": "inc.xsd"}),
            _element(f"{{{XSD_NS}}}element", {"name": "root", "type": "p:Number"}),
        ],
    )
    loader, fake = make_loader()
    entry = loader.load(
        ref_element(
            root,
            base=str(tmp_path / "script.nvdl"),
            namespace={"xs": XSD_NS, "p": "urn:example"},
        )
    )
    assert entry.language == "xsd"
    schema = fake.compile_calls[0][0]
    assert schema.base_uri == str(tmp_path / "script.nvdl")
    assert schema.namespace_context.as_dict()["p"] == "urn:example"


def test_inline_rng_element_retains_prefix_relative_include_and_stream_name(tmp_path):
    (tmp_path / "types.rng").write_text(
        f'<grammar xmlns="{RNG_NS}"><define name="number">'
        '<data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
        "</define></grammar>",
        encoding="utf-8",
    )
    start = _element(
        f"{{{RNG_NS}}}start",
        children=[
            _element(
                f"{{{RNG_NS}}}element",
                {"name": "p:root"},
                children=[_element(f"{{{RNG_NS}}}ref", {"name": "number"})],
            )
        ],
    )
    grammar = _element(
        f"{{{RNG_NS}}}grammar",
        children=[_element(f"{{{RNG_NS}}}include", {"href": "types.rng"}), start],
    )
    loader, fake = make_loader()
    entry = loader.load(
        ref_element(
            grammar,
            base=str(tmp_path / "script.nvdl"),
            namespace={"p": "urn:example"},
        )
    )
    assert entry.language == "relaxng"
    schema = fake.compile_calls[0][0]
    stream = schema.open_stream()
    assert stream.name == str(tmp_path / "script.nvdl")
    assert b"xmlns:p=" in stream.read()


def test_inline_rng_element_stream_has_no_policy_read(tmp_path, policy_factory):
    policy = policy_factory({})
    loader, _fake = make_loader(policy=policy)
    entry = loader.load(
        ref_element(
            ET.fromstring(VALID_RNG),
            base=str(tmp_path / "script.nvdl"),
            namespace={"p": "urn:example"},
        )
    )
    assert entry.language == "relaxng"
    assert policy.reads == []
    assert len(policy.parses) >= 1


def test_inline_rnc_text_retains_inherited_prefix(tmp_path):
    (tmp_path / "types.rnc").write_text("number = xsd:int\n", encoding="utf-8")
    text = 'include "types.rnc"\nstart = element p:root { number }\n'
    loader, fake = make_loader()
    entry = loader.load(
        ref_text(
            text,
            "application/relax-ng-compact-syntax",
            base=str(tmp_path / "script.nvdl"),
            namespace={"p": "urn:example"},
        )
    )
    assert entry.language == "relaxng-compact"
    stream = fake.compile_calls[0][0].open_stream()
    assert b'namespace p = "urn:example"' in stream.read()


def test_inline_rnc_text_declared_prefix_is_not_redeclared(tmp_path):
    text = 'namespace p = "urn:declared"\nstart = element p:root { empty }\n'
    loader, fake = make_loader()
    entry = loader.load(
        ref_text(
            text,
            "application/relax-ng-compact-syntax",
            base=str(tmp_path / "script.nvdl"),
            namespace={"p": "urn:example"},
        )
    )
    assert entry.language == "relaxng-compact"
    stream = fake.compile_calls[0][0].open_stream()
    data = stream.read()
    assert data.count(b"namespace p =") == 1


def test_inline_rnc_default_namespace_injection():
    loader, fake = make_loader()
    loader.load(
        ref_text(
            "start = element root { empty }\n",
            "application/relax-ng-compact-syntax",
            base="https://example.test/inline.rnc",
            namespace={"xml": "http://www.w3.org/XML/1998/namespace", "": "urn:default"},
        )
    )
    data = fake.compile_calls[0][0].open_stream().read()
    assert b'default namespace = "urn:default"' in data


@pytest.mark.parametrize(
    ("text", "namespace", "instance"),
    [
        (
            'datatypes t = "urn:datatype-library"\nstart = element p:root { empty }\n',
            {"p": "urn:inherited"},
            '<p:root xmlns:p="urn:inherited"/>',
        ),
        (
            'datatypes t = "urn:datatype-library"\nstart = element root { empty }\n',
            {"": "urn:inherited"},
            '<root xmlns="urn:inherited"/>',
        ),
    ],
)
def test_inline_rnc_datatypes_does_not_block_required_inherited_bindings(text, namespace, instance):
    report = _inline_rnc_native_report(text, namespace, instance)
    assert not report.has_errors


def test_compact_namespace_detection_handles_declaration_only_text():
    from pyxsd.nvdl.schemas import _compact_namespace_declarations

    assert _compact_namespace_declarations(b'namespace p = "urn:p"\n') == (
        frozenset({"p"}),
        False,
    )
    assert _compact_namespace_declarations(b'default namespace = "urn:d"\n') == (
        frozenset(),
        True,
    )
    assert _compact_namespace_declarations(b"namespace p =") == (frozenset({"p"}), False)
    assert _compact_namespace_declarations(b"default namespace =") == (frozenset(), True)
    assert _compact_namespace_declarations(b"datatypes t =") == (frozenset(), False)


def _inline_rnc_native_report(text: str, namespace: dict[str, str], instance: str):
    loader = NvdlSchemaLoader()
    entry = loader.load(
        SchemaReference(
            text=text,
            schema_type="application/relax-ng-compact-syntax",
            namespace_context=NamespaceBindings.from_mapping(namespace),
        )
    )
    native = cast(Any, entry.native)
    return native.parse(io.BytesIO(instance.encode()), typed=False).report


@pytest.mark.parametrize(
    ("text", "namespace", "instance"),
    [
        (
            '# namespace p = "urn:comment"\nstart = element p:root { empty }\n',
            {"p": "urn:inherited"},
            '<p:root xmlns:p="urn:inherited"/>',
        ),
        (
            'doc = """namespace p = "urn:string"\n"""\nstart = element p:root { empty }\n',
            {"p": "urn:inherited"},
            '<p:root xmlns:p="urn:inherited"/>',
        ),
        (
            '# default namespace = "urn:comment"\nstart = element root { empty }\n',
            {"": "urn:inherited"},
            '<root xmlns="urn:inherited"/>',
        ),
        (
            'doc = """default namespace = "urn:string"\n"""\nstart = element root { empty }\n',
            {"": "urn:inherited"},
            '<root xmlns="urn:inherited"/>',
        ),
    ],
)
def test_inline_rnc_ignores_declaration_text_in_comments_and_strings(text, namespace, instance):
    report = _inline_rnc_native_report(text, namespace, instance)
    assert not report.has_errors


@pytest.mark.parametrize(
    ("text", "namespace", "instance"),
    [
        (
            'namespace p = "urn:declared"\nstart = element p:root { empty }\n',
            {"p": "urn:inherited"},
            '<p:root xmlns:p="urn:declared"/>',
        ),
        (
            'default namespace = "urn:declared"\nstart = element root { empty }\n',
            {"": "urn:inherited"},
            '<root xmlns="urn:declared"/>',
        ),
        (
            'default namespace p = "urn:declared"\nstart = element p:root { empty }\n',
            {"p": "urn:inherited"},
            '<p:root xmlns:p="urn:declared"/>',
        ),
        (
            'datatypes t = "urn:datatype-library"\n'
            'namespace p = "urn:declared"\n'
            "start = element p:root { empty }\n",
            {"p": "urn:inherited"},
            '<p:root xmlns:p="urn:declared"/>',
        ),
        (
            'datatypes t = "urn:data" ~ "types"\n'
            'namespace p = "urn:declared"\n'
            "start = element p:root { empty }\n",
            {"p": "urn:inherited"},
            '<p:root xmlns:p="urn:declared"/>',
        ),
        (
            'datatypes t = "urn:datatype-library"\n'
            'default namespace = "urn:declared"\n'
            "start = element root { empty }\n",
            {"": "urn:inherited"},
            '<root xmlns="urn:declared"/>',
        ),
    ],
)
def test_inline_rnc_keeps_genuine_authored_declarations(text, namespace, instance):
    report = _inline_rnc_native_report(text, namespace, instance)
    assert not report.has_errors


def test_rewrite_can_supply_stream_for_xsd_gate(tmp_path):
    fake = FakeAdapter(rewrite_content=VALID_XSD.encode())
    # Rewriting drops the element, so the gate must stream the rewritten bytes.
    loader, _ = make_loader(fake=fake)
    root = _xsd_element(children=[_element(f"{{{XSD_NS}}}element", {"name": "root"})])
    entry = loader.load(ref_element(root), attribute_mode=True)
    assert entry.language == "xsd"
    assert entry.attribute_mode is True


# -- cache and closure -----------------------------------------------------------------


def test_equal_references_compile_once(tmp_path, policy_factory):
    loader, fake, _ = xsd_policy_loader(tmp_path, policy_factory=policy_factory)
    uri = str(tmp_path / "root.xsd")
    first = loader.load(ref_uri(uri, "application/xml"))
    second = loader.load(ref_uri(uri, "application/xml"))
    assert first is second
    assert len(fake.compile_calls) == 1
    assert len(loader.closure) == 1


def test_changed_bytes_are_a_distinct_cache_entry(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", VALID_XSD.encode()))
    loader, fake = make_loader(policy=policy)
    uri = str(tmp_path / "root.xsd")
    first = loader.load(ref_uri(uri, "application/xml"))
    other = VALID_XSD.replace('name="root"', 'name="other"')
    policy.resources[str(tmp_path / "root.xsd")] = other.encode()
    policy.resources[str((tmp_path / "root.xsd").resolve())] = other.encode()
    second = loader.load(ref_uri(uri, "application/xml"))
    assert first is not second
    assert first.key != second.key
    assert first.identity.digest != second.identity.digest
    assert len(fake.compile_calls) == 2


def test_changed_language_is_a_distinct_cache_entry():
    fake = FakeAdapter()
    loader, _ = make_loader(fake=fake)
    first = loader.load(ref_text("payload", "text/x-custom"))
    other_fake_loader_entry = loader.load(ref_text("payload", "text/x-custom"))
    assert first is other_fake_loader_entry
    # Same bytes under the XSD language parse as XML and compile separately.
    xsd_entry = loader.load(ref_text(VALID_XSD, "application/xml"))
    assert xsd_entry.key != first.key
    assert xsd_entry.identity.language == "xsd"


def test_changed_option_is_a_distinct_cache_entry():
    fake = FakeAdapter(effective_options=lambda options: {o.name: o.arg for o in options})
    loader, _ = make_loader(fake=fake)
    reference = ref_text(VALID_RNC, "application/relax-ng-compact-syntax")
    first = loader.load(reference, options=(SimpleOption("urn:option:phase", "check", True),))
    second = loader.load(reference, options=(SimpleOption("urn:option:phase", "validate", True),))
    assert first is not second
    assert len(fake.compile_calls) == 2


def test_attribute_mode_is_a_distinct_cache_entry():
    fake = FakeAdapter(rewrite_content=b"rewritten")
    loader, _ = make_loader(fake=fake)
    reference = ref_text("payload", "text/x-custom")
    normal = loader.load(reference)
    rewritten = loader.load(reference, attribute_mode=True)
    again = loader.load(reference, attribute_mode=True)
    assert normal is not rewritten
    assert rewritten is again
    assert len(fake.compile_calls) == 2
    assert len(fake.rewrite_calls) == 1


def test_inline_element_structural_digest_ignores_object_identity():
    loader, fake = make_loader()

    def build(order):
        attrib = {"name": "root", "type": "xs:string"}
        ordered = {k: attrib[k] for k in order}
        return _xsd_element(children=[_element(f"{{{XSD_NS}}}element", ordered)])

    first = loader.load(ref_element(build(["name", "type"]), namespace={"xs": XSD_NS}))
    second = loader.load(ref_element(build(["type", "name"]), namespace={"xs": XSD_NS}))
    assert first is second
    assert len(fake.compile_calls) == 1


def test_inline_element_changed_content_changes_digest():
    loader, fake = make_loader()
    first = loader.load(
        ref_element(_xsd_element(children=[_element(f"{{{XSD_NS}}}element", {"name": "a"})]))
    )
    second = loader.load(
        ref_element(_xsd_element(children=[_element(f"{{{XSD_NS}}}element", {"name": "b"})]))
    )
    assert first.identity.digest != second.identity.digest
    assert len(fake.compile_calls) == 2


def test_nested_loads_share_closure_with_parent_chain():
    def factory(schema, _call):
        if schema.language == "nvdl":
            return ref_text(VALID_XSD, "application/xml", base="https://example.test/s.nvdl")
        return None

    fake = FakeAdapter(nested_factory=factory)
    loader, _ = make_loader(fake=fake)
    parent = loader.load(ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>')))
    assert len(loader.closure) == 2
    child_identity, parent_identity = loader.closure
    assert parent_identity == parent.identity
    assert child_identity.language == "xsd"
    assert child_identity.parents == (parent_identity,)
    assert child_identity.chain == (parent_identity, child_identity)
    assert fake.compile_calls[0][1].depth == 1
    assert fake.nested_entries[0].identity == child_identity


def test_nested_depth_budget():
    def factory(schema, call):
        return ref_text(f'<rules xmlns="{STRUCTURE_NS}">depth-{call}</rules>', "application/xml")

    fake = FakeAdapter(languages={"nvdl"}, nested_factory=factory)
    loader, _ = make_loader(fake=fake, limits=NvdlLimits(max_schema_depth=2))
    with pytest.raises(NvdlLimitError) as caught:
        loader.load(ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>')))
    assert caught.value.budget == "max_schema_depth"
    assert caught.value.stage == "schema-load"
    assert caught.value.observed == 3
    assert len(fake.compile_calls) == 2


def test_schema_resource_budget(tmp_path, policy_factory):
    resources = {}
    resources.update(_both_spellings(tmp_path / "a.xsd", VALID_XSD.encode()))
    resources.update(_both_spellings(tmp_path / "b.xsd", VALID_XSD.encode()))
    policy = policy_factory(resources)
    loader, fake = make_loader(policy=policy, limits=NvdlLimits(max_schema_resources=1))
    loader.load(ref_uri(str(tmp_path / "a.xsd"), "application/xml"))
    with pytest.raises(NvdlLimitError) as caught:
        loader.load(ref_uri(str(tmp_path / "b.xsd"), "application/xml"))
    assert caught.value.budget == "max_schema_resources"
    assert caught.value.observed == 2
    assert len(fake.compile_calls) == 1


def test_nested_resource_budget_counts_active_parent():
    def factory(schema, _call):
        if schema.language == "nvdl":
            return ref_text(VALID_XSD, "application/xml")
        return None

    fake = FakeAdapter(nested_factory=factory)
    loader, _ = make_loader(fake=fake, limits=NvdlLimits(max_schema_resources=1))
    with pytest.raises(NvdlLimitError) as caught:
        loader.load(ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>')))
    assert caught.value.budget == "max_schema_resources"
    assert loader.closure == ()


def test_cache_hit_does_not_charge_resource_budget(tmp_path, policy_factory):
    loader, fake, _ = xsd_policy_loader(
        tmp_path, policy_factory=policy_factory, limits=NvdlLimits(max_schema_resources=1)
    )
    uri = str(tmp_path / "root.xsd")
    first = loader.load(ref_uri(uri, "application/xml"))
    second = loader.load(ref_uri(uri, "application/xml"))
    assert first is second
    assert len(fake.compile_calls) == 1


# -- catalog integration ---------------------------------------------------------------


def _catalog(tmp_path, entries):
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "nvdl/test_schemas/1"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        + "".join(entries),
        encoding="utf-8",
    )
    return Catalog.load([FileCatalogSource(manifest)])


def _entry(name, content, *, path=None, url=None, media_type="text/xml"):
    location = f"url = {url!r}" if url is not None else f"path = {path!r}"
    return (
        f'[resources.{name}]\nrevision = "1"\n{location}\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "{media_type}"\n'
    )


def _schema_entry(name, language, resource):
    return f'[schemas.{name}]\nrevision = "1"\nlanguage = "{language}"\nresource = "{resource}"\n'


def test_catalog_reference_uses_composed_policy(tmp_path, policy_factory):
    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert entry.language == "xsd"
    assert entry.identity.location == "catalog:demo/resource/root@1"
    assert entry.identity.digest == sha256(content).hexdigest()
    assert any(purpose == "schema" for _, _, purpose in policy.reads)


def test_catalog_transitive_reads_use_composed_policy(tmp_path):
    types = (
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:simpleType name="Number">'
        '<xs:restriction base="xs:int"/></xs:simpleType></xs:schema>'
    ).encode()
    (tmp_path / "types.xsd").write_bytes(types)
    root = (
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:include schemaLocation="types.xsd"/>'
        '<xs:element name="root" type="Number"/></xs:schema>'
    ).encode()
    (tmp_path / "root.xsd").write_bytes(root)
    catalog = _catalog(tmp_path, [_entry("root", root, path="root.xsd")])
    resources = {}
    resources.update(_both_spellings(tmp_path / "root.xsd", root))
    resources.update(_both_spellings(tmp_path / "types.xsd", types))
    policy = _ResolvingPolicy(resources)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert entry.language == "xsd"
    assert all(purpose == "schema" for _, _, purpose in policy.reads)
    assert any(source.endswith("types.xsd") for source, _, _ in policy.reads)


def test_catalog_aliases_are_distinct_cache_entries(tmp_path, policy_factory):
    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(
        tmp_path,
        [
            _entry("a", content, path="root.xsd"),
            _entry("b", content, path="root.xsd"),
        ],
    )
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, fake = make_loader(policy=policy, catalog=catalog, resource_store=store)
    first = loader.load(ref_uri("catalog:demo/resource/a@1", "application/xml"))
    second = loader.load(ref_uri("catalog:demo/resource/b@1", "application/xml"))
    assert first is not second
    assert first.key != second.key
    assert first.identity.digest == second.identity.digest
    assert first.identity.location != second.identity.location
    assert len(fake.compile_calls) == 2


class _CountingTransport:
    def __init__(self):
        self.requests = []

    def fetch(self, url, *, limits):
        self.requests.append(url)
        raise AssertionError("transport must not be used")


class _CountingResolver:
    def __init__(self):
        self.calls = []

    def __call__(self, host, port):
        self.calls.append((host, port))
        return ["93.184.216.34"]


class _RevocableRemotePolicy(RemoteResourcePolicy):
    def __init__(self, transport, resolver):
        super().__init__(
            allowed_origins=["https://a.example"], transport=transport, resolver=resolver
        )
        self.allowed = True

    def authorize(self, source, *, base, purpose):
        if not self.allowed:
            raise ResourcePolicyError("revoked by test policy")
        return super().authorize(source, base=base, purpose=purpose)

    def read(self, source, *, base, purpose):
        return super().read(source, base=base, purpose=purpose)


def _remote_catalog_fixture(tmp_path):
    content = VALID_XSD.encode()
    url = "https://a.example/root.xsd"
    catalog = _catalog(tmp_path, [_entry("root", content, url=url)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.resolve("catalog:demo/resource/root@1")
    store.put(record, ResourceData(url, content), provenance=record.provenance)
    return catalog, store, record, content


def test_cached_remote_record_reauthorized_on_every_load(tmp_path):
    catalog, store, _record, _content = _remote_catalog_fixture(tmp_path)
    transport = _CountingTransport()
    resolver = _CountingResolver()
    policy = _RevocableRemotePolicy(transport, resolver)
    loader, fake = make_loader(policy=policy, catalog=catalog, resource_store=store)
    reference = ref_uri("catalog:demo/resource/root@1", "application/xml")
    entry = loader.load(reference)
    assert entry.language == "xsd"
    assert transport.requests == []
    assert resolver.calls == []
    policy.allowed = False
    with pytest.raises(ResourcePolicyError):
        loader.load(reference)
    assert transport.requests == []
    assert resolver.calls == []
    assert len(fake.compile_calls) == 1


def test_denied_cached_record_reads_no_content_bytes(tmp_path):
    catalog, store, record, _content = _remote_catalog_fixture(tmp_path)
    cache_object = store.cache._object_path(record.sha256)
    cache_object.write_bytes(b"corrupt-content")
    transport = _CountingTransport()
    resolver = _CountingResolver()
    policy = _RevocableRemotePolicy(transport, resolver)
    policy.allowed = False
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    with pytest.raises(ResourcePolicyError):
        loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert transport.requests == []
    assert resolver.calls == []


def test_catalog_without_policy_fails_before_any_read(tmp_path, policy_factory):
    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    with pytest.raises(CatalogDefinitionError):
        NvdlSchemaLoader(catalog=catalog, resource_store=store)


def test_store_without_policy_fails_before_any_read(tmp_path):
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    with pytest.raises(CatalogDefinitionError):
        NvdlSchemaLoader(resource_store=store)


def test_catalog_without_store_fails_before_any_read(tmp_path, policy_factory):
    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    policy = policy_factory({})
    with pytest.raises(CatalogDefinitionError):
        NvdlSchemaLoader(resource_policy=policy, catalog=catalog)


def test_store_without_catalog_fails(tmp_path, policy_factory):
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    policy = policy_factory({})
    with pytest.raises(CatalogDefinitionError):
        NvdlSchemaLoader(resource_policy=policy, resource_store=store)


def test_precomposed_catalog_policy_can_be_supplied_directly(tmp_path, policy_factory):
    from pyxsd.catalog import CatalogResourcePolicy

    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    composed = CatalogResourcePolicy(catalog, policy, store=store)
    loader, _ = make_loader(policy=composed, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert entry.language == "xsd"


def test_precomposed_catalog_policy_mismatch_fails(tmp_path, policy_factory):
    from pyxsd.catalog import CatalogResourcePolicy

    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    (tmp_path / "other.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    other_catalog = _catalog(tmp_path, [_entry("other", content, path="other.xsd")])
    policy = policy_factory({})
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    composed = CatalogResourcePolicy(other_catalog, policy, store=store)
    with pytest.raises(CatalogDefinitionError):
        NvdlSchemaLoader(resource_policy=composed, catalog=catalog, resource_store=store)


def test_store_with_precomposed_policy_and_no_catalog(tmp_path, policy_factory):
    from pyxsd.catalog import CatalogResourcePolicy

    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    composed = CatalogResourcePolicy(catalog, policy, store=store)
    loader, _ = make_loader(policy=composed, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert entry.language == "xsd"


# -- catalog record metadata -----------------------------------------------------------


def _rnc_catalog(tmp_path, media_type="application/relax-ng-compact-syntax", *, url=None):
    content = VALID_RNC.encode()
    if url is None:
        (tmp_path / "root.rnc").write_bytes(content)
        entries = [_entry("root", content, path="root.rnc", media_type=media_type)]
    else:
        entries = [_entry("root", content, url=url, media_type=media_type)]
    entries.append(_schema_entry("root", "rnc", "resource/root@1"))
    return _catalog(tmp_path, entries), content


def test_direct_catalog_resource_media_type_detects_rnc(tmp_path, policy_factory):
    catalog, content = _rnc_catalog(tmp_path)
    resources = _both_spellings(tmp_path / "root.rnc", content)
    policy = policy_factory(resources)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1"))
    assert entry.language == "relaxng-compact"
    assert entry.schema.media_type == "application/relax-ng-compact-syntax"
    assert entry.diagnostics == ()


def test_catalog_resource_media_type_detects_dtd(tmp_path, policy_factory):
    content = b"<!ELEMENT r EMPTY>"
    (tmp_path / "root.dtd").write_bytes(content)
    catalog = _catalog(
        tmp_path, [_entry("root", content, path="root.dtd", media_type="application/xml-dtd")]
    )
    policy = policy_factory(_both_spellings(tmp_path / "root.dtd", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader = NvdlSchemaLoader(resource_policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1"))
    assert entry.language == "dtd"
    assert entry.native.elements["r"].content.kind == "empty"


def test_dtd_parameter_entity_closure_is_limited_and_rechecked_on_cache_hit(tmp_path):
    root = tmp_path / "root.dtd"
    part = tmp_path / "part.dtd"
    leaf = tmp_path / "leaf.dtd"
    root.write_text('<!ENTITY % part SYSTEM "part.dtd">%part;')
    part.write_text('<!ENTITY % leaf SYSTEM "leaf.dtd">%leaf;')
    leaf.write_text("<!ELEMENT r EMPTY>")
    ref = ref_uri(str(root), "application/xml-dtd")
    loader = NvdlSchemaLoader()
    first = loader.load(ref)
    assert [item.location for item in loader.closure] == [str(root), str(part), str(leaf)]
    assert loader.load(ref) is first
    leaf.write_text("<!ELEMENT r ANY>")
    second = loader.load(ref)
    assert second.key != first.key
    assert second.native.elements["r"].content.kind == "any"
    limited = NvdlSchemaLoader(limits=NvdlLimits(max_schema_resources=2))
    with pytest.raises(NvdlLimitError, match="max_schema_resources"):
        limited.load(ref)
    with pytest.raises(NvdlLimitError, match="max_schema_depth"):
        NvdlSchemaLoader(limits=NvdlLimits(max_schema_depth=2)).load(ref)


def test_dtd_unknown_required_option_is_operational():
    with pytest.raises(CapabilityUnavailable) as failure:
        NvdlSchemaLoader().load(
            ref_text("<!ELEMENT r EMPTY>", "application/xml-dtd"),
            options=(SimpleOption("urn:unsupported", must_support=True),),
        )
    assert failure.value.code == "nvdl-option-unsupported"


def test_inline_dtd_without_base_does_not_resolve_parameter_entities_against_cwd():
    reference = ref_text('<!ENTITY % local SYSTEM "local.dtd">%local;', "application/xml-dtd")
    with pytest.raises(ResourcePolicyError, match="named source base"):
        NvdlSchemaLoader().load(reference)


def test_direct_catalog_resource_legacy_rnc_media_type_warns(tmp_path, policy_factory):
    catalog, content = _rnc_catalog(tmp_path, media_type="application/x-rnc")
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1"))
    assert entry.language == "relaxng-compact"
    assert [d.code for d in entry.diagnostics] == ["nvdl-legacy-rnc-media-type"]


def test_schema_record_resolves_resource_and_keeps_alias_distinct(tmp_path, policy_factory):
    catalog, content = _rnc_catalog(tmp_path)
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, fake = make_loader(policy=policy, catalog=catalog, resource_store=store)
    via_schema = loader.load(ref_uri("catalog:demo/schema/root@1"))
    via_resource = loader.load(ref_uri("catalog:demo/resource/root@1"))
    assert via_schema.language == "relaxng-compact"
    assert via_schema.identity.location == "catalog:demo/schema/root@1"
    assert via_resource.identity.location == "catalog:demo/resource/root@1"
    assert via_schema.identity.digest == via_resource.identity.digest == sha256(content).hexdigest()
    assert via_schema is not via_resource
    assert via_schema.key != via_resource.key
    assert len(fake.compile_calls) == 2
    assert via_schema.schema.base_uri is not None
    assert via_schema.schema.base_uri.endswith("root.rnc")


def test_explicit_schema_type_overrides_catalog_media_type(tmp_path, policy_factory):
    catalog, content = _rnc_catalog(tmp_path, media_type="text/x-custom")
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(
        ref_uri("catalog:demo/resource/root@1", "application/relax-ng-compact-syntax")
    )
    assert entry.language == "relaxng-compact"
    assert entry.schema.media_type == "application/relax-ng-compact-syntax"


def test_catalog_non_schema_record_kind_is_definition_error(tmp_path, policy_factory):
    catalog, content = _rnc_catalog(tmp_path)
    catalog = _catalog(
        tmp_path,
        [
            _entry("root", content, path="root.rnc"),
            '[formats.doc]\nrevision = "1"\nrepresentation = "xdm-document"\n',
        ],
    )
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    with pytest.raises(CatalogDefinitionError):
        loader.load(ref_uri("catalog:demo/format/doc@1"))
    assert policy.reads == []


def test_schema_record_cached_denial_reauthorizes_without_content_read(tmp_path):
    url = "https://a.example/root.rnc"
    catalog, content = _rnc_catalog(tmp_path, url=url)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = catalog.resolve("catalog:demo/resource/root@1")
    store.put(record, ResourceData(url, content), provenance=record.provenance)
    transport = _CountingTransport()
    resolver = _CountingResolver()
    policy = _RevocableRemotePolicy(transport, resolver)
    loader, _fake = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/schema/root@1"))
    assert entry.language == "relaxng-compact"
    assert transport.requests == []
    assert resolver.calls == []
    store.cache._object_path(record.sha256).write_bytes(b"corrupt-content")
    policy.allowed = False
    with pytest.raises(ResourcePolicyError):
        loader.load(ref_uri("catalog:demo/schema/root@1"))
    assert transport.requests == []
    assert resolver.calls == []


# -- constructor validation ------------------------------------------------------------


def test_loader_rejects_wrong_catalog_type():
    with pytest.raises(TypeError):
        NvdlSchemaLoader(resource_policy=object(), catalog="nope")  # type: ignore[arg-type]


def test_loader_rejects_wrong_store_type(tmp_path, policy_factory):
    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    with pytest.raises(TypeError):
        NvdlSchemaLoader(
            resource_policy=policy_factory({}),
            catalog=catalog,
            resource_store="nope",  # type: ignore[arg-type]
        )


def test_loader_rejects_wrong_registry_type():
    with pytest.raises(TypeError):
        NvdlSchemaLoader(registry=object())  # type: ignore[arg-type]


def test_loader_rejects_wrong_limits_type():
    with pytest.raises(TypeError):
        NvdlSchemaLoader(limits=object())  # type: ignore[arg-type]


def test_loader_rejects_resolver_without_resolve_methods():
    with pytest.raises(TypeError):
        NvdlSchemaLoader(uri_resolver=object())  # type: ignore[arg-type]


# -- registry ---------------------------------------------------------------------------


def test_registry_lookup_and_sorted_registration():
    first = FakeAdapter(languages={"xsd"})
    second = FakeAdapter(languages={"relaxng"})
    second.adapter_id = "test.other"
    registry = CandidateAdapterRegistry([second, first])
    assert registry.get("xsd") is first
    assert registry.get("missing") is None
    assert [a.adapter_id for a in registry.adapters] == ["test.fake", "test.other"]
    assert registry.languages == frozenset({"xsd", "relaxng"})
    assert len(registry) == 2
    assert list(registry) == [first, second] or set(registry) == {first, second}


def test_registry_require_missing_has_remediation():
    registry = CandidateAdapterRegistry([FakeAdapter(languages={"xsd"})])
    with pytest.raises(CapabilityUnavailable) as caught:
        registry.require("relaxng")
    assert caught.value.remediation is not None
    assert caught.value.capabilities == ("relaxng",)
    assert caught.value.remediation.alternatives == ("test.fake",)


def test_registry_rejects_duplicate_adapter_id():
    registry = CandidateAdapterRegistry([FakeAdapter(languages={"xsd"})])
    with pytest.raises(ValueError):
        registry.register(FakeAdapter(languages={"relaxng"}))


def test_registry_rejects_duplicate_language():
    registry = CandidateAdapterRegistry([FakeAdapter(languages={"xsd"})])
    other = FakeAdapter(languages={"xsd"})
    other.adapter_id = "test.other"
    with pytest.raises(ValueError):
        registry.register(other)


def test_registry_rejects_adapter_without_id():
    adapter = FakeAdapter()
    adapter.adapter_id = ""
    with pytest.raises(ValueError):
        CandidateAdapterRegistry([adapter])


def test_registry_rejects_adapter_with_non_string_id():
    adapter = FakeAdapter()
    adapter.adapter_id = 3  # type: ignore[assignment]
    with pytest.raises(TypeError):
        CandidateAdapterRegistry([adapter])


def test_registry_rejects_adapter_without_languages():
    adapter = FakeAdapter()
    adapter.languages = frozenset()
    with pytest.raises(ValueError):
        CandidateAdapterRegistry([adapter])


def test_registry_rejects_adapter_with_non_string_language():
    adapter = FakeAdapter()
    adapter.languages = frozenset({3})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        CandidateAdapterRegistry([adapter])


def test_registry_rejects_adapter_with_string_languages():
    adapter = FakeAdapter()
    adapter.languages = "xsd"  # type: ignore[assignment]
    with pytest.raises(TypeError):
        CandidateAdapterRegistry([adapter])


def test_registry_rejects_adapter_missing_method():
    adapter = FakeAdapter()
    adapter.validate = None  # type: ignore[method-assign]
    with pytest.raises(TypeError):
        CandidateAdapterRegistry([adapter])


def test_fake_adapter_satisfies_protocol():
    assert isinstance(FakeAdapter(), CandidateSchemaAdapter)


# -- value contracts ----------------------------------------------------------------------


def _identity(**overrides):
    values = {
        "location": "https://example.test/root.xsd",
        "digest": sha256(b"x").hexdigest(),
        "language": "xsd",
    }
    values.update(overrides)
    return SchemaResourceIdentity(**values)


def test_schema_input_requires_content_or_element():
    with pytest.raises(ValueError):
        SchemaInput(
            identity=_identity(),
            language="xsd",
            media_type="application/xml",
            content=None,
            element=None,
        )


def test_schema_input_is_immutable():
    schema = SchemaInput(identity=_identity(), language="xsd", content=b"<x/>")
    with pytest.raises(FrozenInstanceError):
        schema.language = "other"  # type: ignore[misc]


def test_schema_input_open_stream_requires_serializable_element():
    schema = SchemaInput(
        identity=_identity(),
        language="relaxng",
        element=ET.fromstring(VALID_RNG),
    )
    data = schema.open_stream().read()
    assert b"grammar" in data


def test_open_stream_generates_a_prefix_avoiding_an_authored_ns0_binding():
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=ET.Element(f"{{{RNG_NS}}}grammar"),
        namespace_context=NamespaceBindings.from_mapping({"ns0": "urn:ex"}),
    )
    data = schema.open_stream().read()
    assert b'xmlns:ns0="urn:ex"' in data
    assert b'xmlns:ns1="http://relaxng.org/ns/structure/1.0"' in data
    assert ET.fromstring(data).tag == f"{{{RNG_NS}}}grammar"


def test_open_stream_prefers_authored_prefixes_over_generated_ones():
    source = '<p:root xmlns:p="urn:ex" p:code="7"/>'
    context = NamespaceContext()
    root = parse_with_namespaces(io.BytesIO(source.encode()), context)
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=root,
        namespace_context=context.snapshot(root),
        parsed_context=context,
    )
    data = schema.open_stream().read()
    assert b"<p:root" in data
    assert b'p:code="7"' in data
    assert b"ns0" not in data


def test_open_stream_honors_literal_xmlns_attributes_on_a_built_element():
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=ET.Element(
            "{urn:a}root",
            {
                "xmlns": "urn:a",
                "xmlns:p": "urn:b",
                "{urn:b}code": "1",
            },
        ),
        namespace_context=None,
    )
    data = schema.open_stream().read()
    assert b'xmlns="urn:a"' in data
    assert b'xmlns:p="urn:b"' in data
    assert b'p:code="1"' in data
    reparsed = ET.fromstring(data)
    assert reparsed.get("{urn:b}code") == "1"


def test_open_stream_uses_and_does_not_redeclare_the_xml_prefix():
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=ET.Element(
            f"{{{XML_NS}}}doc",
            {f"{{{XML_NS}}}lang": "en"},
        ),
        namespace_context=NamespaceBindings.from_mapping({"xml": XML_NS}),
    )
    data = schema.open_stream().read()
    assert b"<xml:doc" in data
    assert b'xml:lang="en"' in data
    assert b"xmlns:xml" not in data


def test_open_stream_generates_a_non_default_prefix_for_a_defaulted_attribute():
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=ET.Element("{urn:a}root", {"{urn:a}code": "1"}),
        namespace_context=NamespaceBindings.from_mapping({"": "urn:a"}),
    )
    data = schema.open_stream().read()
    assert b'xmlns="urn:a"' in data
    assert b'xmlns:ns0="urn:a"' in data
    assert b'ns0:code="1"' in data


def test_open_stream_undeclares_a_default_namespace_absent_from_a_child_frame():
    context = NamespaceContext()
    root = ET.fromstring('<root xmlns="urn:a"><child xmlns=""/></root>')
    child = root[0]
    context.record(root, {"": "urn:a"})
    context.record(child, {})
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=root,
        parsed_context=context,
    )
    data = schema.open_stream().read()
    assert b"<child" in data
    assert b'xmlns=""' in data


def test_open_stream_undeclares_default_for_snapshot_no_namespace_elements():
    element = ET.Element("{urn:a}root")
    child = ET.SubElement(element, "child")
    child.text = "x"
    ET.SubElement(element, "{urn:a}again").text = "y"
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=element,
        namespace_context=NamespaceBindings.from_mapping({"": "urn:a"}),
    )
    data = schema.open_stream().read()
    assert b'<root xmlns="urn:a">' in data
    assert b'<child xmlns="">x</child>' in data
    reparsed = ET.fromstring(data)
    assert reparsed.tag == "{urn:a}root"
    assert reparsed[0].tag == "child"
    assert reparsed[1].tag == "{urn:a}again"


def test_open_stream_undeclares_merged_default_for_no_namespace_descendants():
    context = NamespaceContext()
    root = parse_with_namespaces(
        io.BytesIO(
            b'<root><child><leaf>x</leaf><deep xmlns="urn:a"/></child><again xmlns="urn:a"/></root>'
        ),
        context,
    )
    for node in root.iter():
        context.record(node, {"": "urn:a", **context.bindings_for(node)})
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=root,
        parsed_context=context,
    )
    data = schema.open_stream().read()
    assert b'<root xmlns="">' in data
    assert b'<child xmlns="">' in data
    assert b'<leaf xmlns="">x</leaf>' in data
    assert b'<deep xmlns="urn:a"/>' in data
    reparsed = ET.fromstring(data)
    assert reparsed.tag == "root"
    child = reparsed[0]
    assert child.tag == "child"
    assert child[0].tag == "leaf"
    assert child[1].tag == "{urn:a}deep"
    assert reparsed[1].tag == "{urn:a}again"


def test_open_stream_does_not_emit_an_empty_default_declaration():
    context = NamespaceContext()
    root = parse_with_namespaces(io.BytesIO(b'<root xmlns=""/>'), context)
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=root,
        parsed_context=context,
    )
    data = schema.open_stream().read()
    assert b'xmlns=""' not in data
    assert b"<root" in data


def test_open_stream_preserves_comments_processing_instructions_and_tails():
    element = ET.Element("root")
    element.text = "head"
    comment = ET.Comment("note")
    comment.tail = "after"
    instruction = ET.ProcessingInstruction("target", "data")
    instruction.tail = "end"
    element.extend([comment, instruction])
    schema = SchemaInput(
        identity=_identity(language="relaxng"),
        language="relaxng",
        element=element,
        namespace_context=None,
    )
    data = schema.open_stream().read()
    assert b"<root>head<!--note-->after<?target data?>end</root>" in data


def test_identity_validation_and_chain():
    parent = _identity(location="https://example.test/parent.xsd")
    child = _identity(parents=(parent,))
    assert child.chain == (parent, child)
    with pytest.raises(ValueError):
        _identity(digest="not-hex")
    with pytest.raises(ValueError):
        _identity(location="")
    with pytest.raises(ValueError):
        _identity(location=3)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _identity(digest=3)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _identity(language="")
    with pytest.raises(ValueError):
        _identity(language=3)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _identity(parents=("nope",))  # type: ignore[arg-type]


def test_compiled_entry_validation_and_read_only_options():
    schema = SchemaInput(identity=_identity(), language="xsd", content=b"<x/>")
    entry = CompiledCandidateSchema(
        identity=_identity(),
        adapter_id="test.fake",
        language="xsd",
        schema=schema,
        effective_options={"a": "b"},
    )
    with pytest.raises(TypeError):
        entry.effective_options["a"] = "c"  # type: ignore[index]
    with pytest.raises(ValueError):
        CompiledCandidateSchema(identity=_identity(), adapter_id="", language="xsd", schema=schema)
    with pytest.raises(ValueError):
        CompiledCandidateSchema(
            identity=_identity(), adapter_id="test.fake", language="", schema=schema
        )
    with pytest.raises(ValueError):
        CompiledCandidateSchema(
            identity=_identity(),
            adapter_id="test.fake",
            language="xsd",
            schema=schema,
            resource_policy=object(),  # type: ignore[arg-type]
            xml_policy=XmlParserPolicy.strict(),
        )


def test_schema_context_rejects_policy_override_combination():
    with pytest.raises(ValueError):
        SchemaContext(
            resource_policy=object(),  # type: ignore[arg-type]
            xml_policy=XmlParserPolicy.strict(),
        )


def test_candidate_context_rejects_policy_override_combination():
    schema = SchemaInput(identity=_identity(), language="xsd", content=b"<x/>")
    entry = CompiledCandidateSchema(
        identity=_identity(), adapter_id="test.fake", language="xsd", schema=schema
    )
    with pytest.raises(ValueError):
        CandidateContext(
            compiled=entry,
            resource_policy=object(),  # type: ignore[arg-type]
            xml_limits=XmlLimits(max_bytes=10),
        )


def test_unbound_schema_context_cannot_load_nested():
    context = SchemaContext()
    with pytest.raises(ValueError):
        context.load_nested(ref_text("x", "text/x-custom"))


def test_schema_error_diagnostics_and_rendering():
    location = IssueLocation("bad.xsd", (PathStep("schema", 1),))
    error = NvdlSchemaError(
        "broken schema",
        code="nvdl-schema-invalid",
        location=location,
        chain=(_identity(),),
    )
    assert error.code == "nvdl-schema-invalid"
    assert error.location == location
    assert error.chain == (_identity(),)
    assert error.diagnostics[0].message == "broken schema"
    assert str(error).startswith("bad.xsd:")
    plain = NvdlSchemaError("plain failure")
    assert str(plain) == "plain failure"
    assert plain.diagnostics == (NvdlDiagnostic("nvdl-schema-invalid", "plain failure", None),)
    explicit = NvdlSchemaError(
        "outer",
        diagnostics=(NvdlDiagnostic("a", "first", None, "warning"),),
    )
    assert explicit.diagnostics[0].code == "a"
    assert explicit.code == "a"
    span = SourceTextSpan(0, 1, 3, 5, 3, 6)
    with_span = NvdlSchemaError(
        "spanned", location=IssueLocation("bad.xsd", (PathStep("s", 1),), span=span)
    )
    assert str(with_span).startswith("bad.xsd:3:5:")
    anonymous_span = NvdlSchemaError(
        "spanned", location=IssueLocation(None, (PathStep("s", 1),), span=span)
    )
    assert str(anonymous_span).startswith("3:5:")
    anonymous_path = NvdlSchemaError("path only", location=IssueLocation(None, (PathStep("s", 1),)))
    assert str(anonymous_path) == "path only"


# -- additional branch coverage ---------------------------------------------------------


def test_registry_rejects_empty_language_identifier():
    adapter = FakeAdapter()
    adapter.languages = frozenset({""})
    with pytest.raises(ValueError):
        CandidateAdapterRegistry([adapter])


def test_inline_element_without_any_name_is_unknown():
    loader, _ = make_loader()
    with pytest.raises(CapabilityUnavailable) as caught:
        loader.load(SchemaReference(element=ET.Comment("payload")))
    assert caught.value.code == "nvdl-unknown-schema-language"
    assert caught.value.capabilities == ()


def test_inline_element_unknown_root_with_xml_media_fails():
    loader, _ = make_loader()
    with pytest.raises(CapabilityUnavailable):
        loader.load(
            ref_element(ET.fromstring('<doc xmlns="urn:unknown"/>'), media="application/xml")
        )


def test_inline_element_legacy_rnc_unknown_root_warns():
    fake = FakeAdapter(languages={"relaxng-compact"}, native=FakeNative())
    loader, _ = make_loader(fake=fake)
    entry = loader.load(
        ref_element(
            ET.fromstring('<doc xmlns="urn:unknown"/>'),
            media=RELAXNG_COMPACT_LEGACY_MEDIA_TYPE,
        )
    )
    assert entry.language == "relaxng-compact"
    assert [d.code for d in entry.diagnostics] == ["nvdl-legacy-rnc-media-type"]


def test_compact_schema_input_without_bindings_streams_unchanged():
    content = VALID_RNC.encode("utf-8")
    schema = SchemaInput(
        identity=_identity(language="relaxng-compact"), language="relaxng-compact", content=content
    )
    assert schema.open_stream().read() == content


def test_inline_rnc_declared_default_namespace_is_not_redeclared(tmp_path):
    text = 'default namespace = "urn:declared"\nstart = element root { empty }\n'
    loader, fake = make_loader()
    loader.load(
        ref_text(
            text,
            "application/relax-ng-compact-syntax",
            base=str(tmp_path / "script.nvdl"),
            namespace={"": "urn:example"},
        )
    )
    data = fake.compile_calls[0][0].open_stream().read()
    assert data.count(b"default namespace =") == 1


def test_inline_rnc_with_caller_policy_uses_policy_gate():
    policy = _ResolvingPolicy({})
    loader, _ = make_loader(policy=policy)
    entry = loader.load(ref_text(VALID_RNC, "application/relax-ng-compact-syntax"))
    assert entry.language == "relaxng-compact"
    assert policy.reads == []


def test_malformed_compact_is_gate_error():
    loader, _ = make_loader()
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(ref_text("start = element {", "application/relax-ng-compact-syntax"))
    assert caught.value.code == "nvdl-schema-invalid"
    assert caught.value.chain[-1].language == "relaxng-compact"


def test_referenced_standard_rnc_has_no_warning(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", VALID_RNC.encode()))
    loader, _ = make_loader(policy=policy)
    entry = loader.load(ref_uri(str(tmp_path / "root.rnc"), "application/relax-ng-compact-syntax"))
    assert entry.language == "relaxng-compact"
    assert entry.diagnostics == ()


def test_candidate_context_success_copies_parents():
    schema = SchemaInput(identity=_identity(), language="xsd", content=b"<x/>")
    entry = CompiledCandidateSchema(
        identity=_identity(), adapter_id="test.fake", language="xsd", schema=schema
    )
    parent = _identity(location="https://example.test/parent.xsd")
    context = CandidateContext(compiled=entry, attribute_mode=True, parents=[parent])
    assert context.parents == (parent,)
    assert context.attribute_mode is True


def test_loader_properties(tmp_path, policy_factory):
    loader, fake, _policy = xsd_policy_loader(
        tmp_path,
        policy_factory=policy_factory,
        limits=NvdlLimits(max_schema_depth=3),
    )
    assert loader.resource_policy is _policy
    assert loader.catalog is None
    assert loader.resource_store is None
    assert loader.uri_resolver is None
    assert loader.registry.get("xsd") is fake
    assert loader.limits.max_schema_depth == 3
    assert loader.cache_size == 0
    loader.load(ref_uri(str(tmp_path / "root.xsd"), "application/xml"))
    assert loader.cache_size == 1
    assert len(loader.closure) == 1


def test_relaxng_probe_policy_denial_propagates(tmp_path):
    class DenySecondParse(_ResolvingPolicy):
        def parse(self, data, context):
            if self.parses:
                raise ResourcePolicyError("parse denied by test policy")
            return super().parse(data, context)

    policy = DenySecondParse(_both_spellings(tmp_path / "root.rng", VALID_RNG.encode()))
    loader, _ = make_loader(policy=policy)
    with pytest.raises(ResourcePolicyError, match="parse denied"):
        loader.load(ref_uri(str(tmp_path / "root.rng"), "application/xml"))


# -- referenced-schema context isolation and catalog stream base -------------------------


def test_referenced_rnc_does_not_inherit_script_bindings(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", VALID_RNC.encode()))
    loader, fake = make_loader(policy=policy)
    entry = loader.load(
        ref_uri(
            str(tmp_path / "root.rnc"),
            "application/relax-ng-compact-syntax",
            namespace={"": STRUCTURE_NS, "p": "urn:script"},
        )
    )
    assert entry.language == "relaxng-compact"
    schema = fake.compile_calls[0][0]
    assert schema.namespace_context is None
    assert schema.open_stream().read() == VALID_RNC.encode("utf-8")


def test_referenced_non_xml_does_not_inherit_script_bindings(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.bin", b"payload"))
    loader, fake = make_loader(policy=policy)
    loader.load(
        ref_uri(
            str(tmp_path / "root.bin"),
            "text/x-custom",
            namespace={"": STRUCTURE_NS, "p": "urn:script"},
        )
    )
    schema = fake.compile_calls[0][0]
    assert schema.namespace_context is None
    assert schema.open_stream().read() == b"payload"


def test_catalog_rnc_does_not_inherit_script_bindings(tmp_path, policy_factory):
    catalog, content = _rnc_catalog(tmp_path)
    policy = policy_factory(_both_spellings(tmp_path / "root.rnc", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, fake = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(
        ref_uri(
            "catalog:demo/resource/root@1",
            namespace={"": STRUCTURE_NS, "p": "urn:script"},
        )
    )
    assert entry.language == "relaxng-compact"
    schema = fake.compile_calls[0][0]
    assert schema.namespace_context is None
    assert schema.open_stream().read() == content


def test_catalog_relaxng_transitive_include(tmp_path):
    types = (
        f'<grammar xmlns="{RNG_NS}"><define name="number">'
        '<data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
        "</define></grammar>"
    ).encode()
    root = (
        f'<grammar xmlns="{RNG_NS}"><include href="types.rng"/>'
        '<start><element name="root"><ref name="number"/></element></start></grammar>'
    ).encode()
    (tmp_path / "types.rng").write_bytes(types)
    (tmp_path / "root.rng").write_bytes(root)
    catalog = _catalog(
        tmp_path, [_entry("root", root, path="root.rng", media_type="application/xml")]
    )
    resources = {}
    resources.update(_both_spellings(tmp_path / "root.rng", root))
    resources.update(_both_spellings(tmp_path / "types.rng", types))
    policy = _ResolvingPolicy(resources)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    entry = loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert entry.language == "relaxng"
    assert entry.identity.location == "catalog:demo/resource/root@1"
    assert entry.schema.base_uri.endswith("root.rng")
    assert {purpose for _, _, purpose in policy.reads} == {"schema"}
    assert sum(1 for source, _, _ in policy.reads if source.endswith("root.rng")) == 1
    assert any(source.endswith("types.rng") for source, _, _ in policy.reads)


def _catalog_compact_transitive(tmp_path, *, via_schema):
    types = b"number = xsd:int\n"
    root = b'include "types.rnc"\nstart = element root { number }\n'
    (tmp_path / "types.rnc").write_bytes(types)
    (tmp_path / "root.rnc").write_bytes(root)
    entries = [
        _entry(
            "root",
            root,
            path="root.rnc",
            media_type="application/relax-ng-compact-syntax",
        )
    ]
    if via_schema:
        entries.append(_schema_entry("root", "rnc", "resource/root@1"))
    catalog = _catalog(tmp_path, entries)
    resources = {}
    resources.update(_both_spellings(tmp_path / "root.rnc", root))
    resources.update(_both_spellings(tmp_path / "types.rnc", types))
    policy = _ResolvingPolicy(resources)
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(policy=policy, catalog=catalog, resource_store=store)
    alias = "catalog:demo/schema/root@1" if via_schema else "catalog:demo/resource/root@1"
    entry = loader.load(ref_uri(alias))
    assert entry.language == "relaxng-compact"
    assert entry.identity.location == alias
    assert entry.schema.base_uri.endswith("root.rnc")
    assert {purpose for _, _, purpose in policy.reads} == {"schema"}
    assert sum(1 for source, _, _ in policy.reads if source.endswith("root.rnc")) == 1
    assert any(source.endswith("types.rnc") for source, _, _ in policy.reads)


def test_catalog_compact_transitive_include(tmp_path):
    _catalog_compact_transitive(tmp_path, via_schema=False)


def test_catalog_schema_record_compact_transitive_include(tmp_path):
    _catalog_compact_transitive(tmp_path, via_schema=True)


# -- RELAX NG include denial (characterization) -------------------------------------------

DTD_RNG = (
    '<!DOCTYPE grammar [<!ENTITY x "y">]>'
    f'<grammar xmlns="{RNG_NS}"><define name="any"><empty/></define></grammar>'
)
EXTERNAL_RNG = (
    '<!DOCTYPE grammar [<!ENTITY x SYSTEM "file:///etc/hostname">]>'
    f'<grammar xmlns="{RNG_NS}"><define name="any"><empty/></define></grammar>'
)
INCLUDE_ROOT_RNG = (
    f'<grammar xmlns="{RNG_NS}"><include href="bad.rng"/>'
    '<start><element name="root"><empty/></element></start></grammar>'
)


def _load_expecting_rng_denial(loader, reference):
    """Accept either operational denial shape; success is always a failure."""
    try:
        loader.load(reference)
    except NvdlSchemaError as caught:
        assert caught.chain
        assert caught.chain[-1].language == "relaxng"
        assert caught.diagnostics
        assert isinstance(caught.__cause__, ValidationError)
        return caught
    except ResourcePolicyError:
        return None
    raise AssertionError("denied RELAX NG include must not produce a compiled entry")


@pytest.mark.parametrize("content", [DTD_RNG, EXTERNAL_RNG])
def test_relaxng_include_denial_without_policy(tmp_path, content):
    (tmp_path / "bad.rng").write_text(content, encoding="utf-8")
    (tmp_path / "root.rng").write_text(INCLUDE_ROOT_RNG, encoding="utf-8")
    loader, fake = make_loader()
    _load_expecting_rng_denial(loader, ref_uri(str(tmp_path / "root.rng"), "application/xml"))
    assert loader.closure == ()
    assert loader.cache_size == 0
    assert len(fake.compile_calls) == 1


@pytest.mark.parametrize("content", [DTD_RNG, EXTERNAL_RNG])
def test_relaxng_include_denial_with_caller_policy(tmp_path, content):
    resources = {}
    resources.update(_both_spellings(tmp_path / "root.rng", INCLUDE_ROOT_RNG.encode()))
    resources.update(_both_spellings(tmp_path / "bad.rng", content.encode()))
    policy = _ResolvingPolicy(resources)
    loader, _ = make_loader(policy=policy)
    _load_expecting_rng_denial(loader, ref_uri(str(tmp_path / "root.rng"), "application/xml"))
    assert loader.closure == ()
    assert loader.cache_size == 0
    assert {purpose for _, _, purpose in policy.reads} == {"schema"}
    assert any(source.endswith("bad.rng") for source, _, _ in policy.reads)


def test_inline_text_relaxng_retains_prefix_and_relative_include(tmp_path):
    (tmp_path / "types.rng").write_text(
        f'<grammar xmlns="{RNG_NS}"><define name="number">'
        '<data datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" type="int"/>'
        f"</define></grammar>",
        encoding="utf-8",
    )
    text = (
        f'<grammar xmlns="{RNG_NS}"><include href="types.rng"/>'
        '<start><element name="p:root"><ref name="number"/></element></start></grammar>'
    )
    loader, fake = make_loader()
    entry = loader.load(
        ref_text(
            text,
            "application/xml",
            base=str(tmp_path / "script.nvdl"),
            namespace={"p": "urn:example"},
        )
    )
    assert entry.language == "relaxng"
    data = fake.compile_calls[0][0].open_stream().read()
    assert b"xmlns:p=" in data


def test_inline_text_xsd_retains_prefix_and_relative_include(tmp_path):
    (tmp_path / "inc.xsd").write_text(
        f'<xs:schema xmlns:xs="{XSD_NS}"><xs:simpleType name="Number">'
        '<xs:restriction base="xs:int"/></xs:simpleType></xs:schema>',
        encoding="utf-8",
    )
    text = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:example">'
        '<xs:include schemaLocation="inc.xsd"/>'
        '<xs:element name="root" type="p:Number"/></xs:schema>'
    )
    loader, _ = make_loader()
    entry = loader.load(
        ref_text(
            text,
            "application/xml",
            base=str(tmp_path / "script.nvdl"),
            namespace={"p": "urn:example"},
        )
    )
    assert entry.language == "xsd"


def test_catalog_backed_resolver_is_not_pre_applied_to_local_records(tmp_path, policy_factory):
    content = VALID_XSD.encode()
    (tmp_path / "root.xsd").write_bytes(content)
    catalog = _catalog(tmp_path, [_entry("root", content, path="root.xsd")])
    catalog_text = (
        '<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">'
        f'<uri name="{tmp_path.as_posix()}/root.xsd" uri="https://wrong.example/root.xsd"/>'
        "</catalog>"
    )
    document = XmlCatalog.parse(
        catalog_text.encode("utf-8"), uri="https://example.test/catalog.xml"
    )
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", content))
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    loader, _ = make_loader(
        policy=policy,
        catalog=catalog,
        resource_store=store,
        uri_resolver=XmlCatalogResolver(document),
    )
    entry = loader.load(ref_uri("catalog:demo/resource/root@1", "application/xml"))
    assert entry.language == "xsd"


def test_policy_canonical_id_does_not_collapse_distinct_aliases(tmp_path, policy_factory):
    resources = {}
    resources.update(_both_spellings(tmp_path / "a.xsd", VALID_XSD.encode()))
    resources.update(_both_spellings(tmp_path / "b.xsd", VALID_XSD.encode()))
    policy = policy_factory(resources, source_id="custom:document")
    loader, fake = make_loader(policy=policy)
    first = loader.load(ref_uri(str(tmp_path / "a.xsd"), "application/xml"))
    second = loader.load(ref_uri(str(tmp_path / "b.xsd"), "application/xml"))
    assert first is not second
    assert first.identity.location != second.identity.location
    assert first.identity.digest == second.identity.digest
    assert len(fake.compile_calls) == 2


def test_loader_rejects_resolver_with_only_uri_method():
    class PartialResolver:
        def resolve_uri(self, uri):
            return None

    with pytest.raises(TypeError):
        NvdlSchemaLoader(uri_resolver=PartialResolver())  # type: ignore[arg-type]


# -- descendant namespace rebindings on inline payloads -----------------------------------


def _framed_element_reference(root, frames, *, base, root_bindings):
    context = NamespaceContext()
    for element, frame in frames:
        context.record(element, dict(frame))
    context.root_bindings = dict(root_bindings)
    return SchemaReference(
        element=root,
        inline_name=root.tag,
        base_uri=base,
        namespace_context=NamespaceBindings.from_mapping(root_bindings),
        inline_context=context,
    )


def _number_include(tmp_path, namespace="urn:inner"):
    (tmp_path / "inc.xsd").write_text(
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="{namespace}">'
        '<xs:simpleType name="Number"><xs:restriction base="xs:int"/></xs:simpleType>'
        "</xs:schema>",
        encoding="utf-8",
    )


def test_inline_text_xsd_descendant_rebinding_uses_inner_uri(tmp_path):
    _number_include(tmp_path)
    inner = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:inner">'
        '<xs:include schemaLocation="inc.xsd"/>'
        '<xs:element xmlns:p="urn:inner" name="root" type="p:Number"/></xs:schema>'
    )
    loader, _ = make_loader()
    entry = loader.load(
        ref_text(
            inner,
            "application/xml",
            base=str(tmp_path / "script.nvdl"),
            namespace={"xs": XSD_NS, "p": "urn:outer"},
        )
    )
    assert entry.language == "xsd"
    outer_only = (
        f'<xs:schema xmlns:xs="{XSD_NS}" targetNamespace="urn:inner">'
        '<xs:include schemaLocation="inc.xsd"/>'
        '<xs:element name="root" type="p:Number"/></xs:schema>'
    )
    with pytest.raises(NvdlSchemaError):
        loader.load(
            ref_text(
                outer_only,
                "application/xml",
                base=str(tmp_path / "script.nvdl"),
                namespace={"xs": XSD_NS, "p": "urn:outer"},
            )
        )


def test_inline_element_xsd_descendant_rebinding_uses_inner_uri(tmp_path):
    _number_include(tmp_path)
    root_frame = {"xs": XSD_NS, "p": "urn:outer"}

    def build(descendant_frame):
        element_el = _element(f"{{{XSD_NS}}}element", {"name": "root", "type": "p:Number"})
        root = _xsd_element(
            {"targetNamespace": "urn:inner"},
            children=[
                _element(f"{{{XSD_NS}}}include", {"schemaLocation": "inc.xsd"}),
                element_el,
            ],
        )
        reference = _framed_element_reference(
            root,
            [(root, root_frame), (element_el, descendant_frame)],
            base=str(tmp_path / "script.nvdl"),
            root_bindings=root_frame,
        )
        return reference, element_el

    loader, fake = make_loader()
    reference, _element_el = build({**root_frame, "p": "urn:inner"})
    entry = loader.load(reference)
    assert entry.language == "xsd"
    schema = fake.compile_calls[0][0]
    assert schema.parsed_context is not None
    descendants = [el for el in schema.element.iter() if el.tag == f"{{{XSD_NS}}}element"]
    assert schema.parsed_context.bindings_for(descendants[0])["p"] == "urn:inner"
    control, _ = build(dict(root_frame))
    with pytest.raises(NvdlSchemaError):
        loader.load(control)


def _rng_element_payload(element_frame_p):
    element_el = _element(
        f"{{{RNG_NS}}}element",
        {"name": "p:root"},
        children=[_element(f"{{{RNG_NS}}}empty")],
    )
    start_el = _element(f"{{{RNG_NS}}}start", children=[element_el])
    grammar = _element(f"{{{RNG_NS}}}grammar", children=[start_el])
    outer = {"p": "urn:outer"}
    context = NamespaceContext()
    context.record(grammar, dict(outer))
    context.record(start_el, dict(outer))
    context.record(element_el, {"p": element_frame_p})
    context.root_bindings = dict(outer)
    reference = SchemaReference(
        element=grammar,
        inline_name=grammar.tag,
        base_uri="https://example.test/script.nvdl",
        namespace_context=NamespaceBindings.from_mapping(outer),
        inline_context=context,
    )
    return reference


def _native_accepts(entry, uri):
    instance = ET.fromstring(f'<root xmlns="{uri}"/>')
    return entry.native.parse(instance, typed=False).is_valid


def test_inline_element_rng_descendant_rebinding_uses_inner_uri():
    loader, fake = make_loader()
    entry = loader.load(_rng_element_payload("urn:inner"))
    assert entry.language == "relaxng"
    data = fake.compile_calls[0][0].open_stream().read()
    assert b"urn:inner" in data
    assert _native_accepts(entry, "urn:inner") is True
    assert _native_accepts(entry, "urn:outer") is False
    control = loader.load(_rng_element_payload("urn:outer"))
    assert _native_accepts(control, "urn:outer") is True
    assert _native_accepts(control, "urn:inner") is False


def test_inline_text_rng_descendant_rebinding_uses_inner_uri():
    inner = (
        f'<grammar xmlns="{RNG_NS}"><start>'
        '<element xmlns:p="urn:inner" name="p:root"><empty/></element>'
        "</start></grammar>"
    )
    loader, fake = make_loader()
    entry = loader.load(
        ref_text(
            inner,
            "application/xml",
            base="https://example.test/script.nvdl",
            namespace={"p": "urn:outer"},
        )
    )
    assert entry.language == "relaxng"
    data = fake.compile_calls[0][0].open_stream().read()
    assert b"urn:inner" in data
    assert _native_accepts(entry, "urn:inner") is True
    assert _native_accepts(entry, "urn:outer") is False
    outer_only = (
        f'<grammar xmlns="{RNG_NS}"><start>'
        '<element name="p:root"><empty/></element>'
        "</start></grammar>"
    )
    control = loader.load(
        ref_text(
            outer_only,
            "application/xml",
            base="https://example.test/script.nvdl",
            namespace={"p": "urn:outer"},
        )
    )
    assert _native_accepts(control, "urn:outer") is True
    assert _native_accepts(control, "urn:inner") is False


# -- inline-text cache identity includes inherited bindings -------------------------------


def test_inline_text_cache_equal_contexts_compile_once():
    loader, fake = make_loader()
    reference = lambda: ref_text(  # noqa: E731 - factory for two equal references
        "start = element p:root { empty }\n",
        "application/relax-ng-compact-syntax",
        base="https://example.test/inline.rnc",
        namespace={"p": "urn:a"},
    )
    first = loader.load(reference())
    second = loader.load(reference())
    assert first is second
    assert len(fake.compile_calls) == 1


def test_inline_text_cache_key_includes_inherited_bindings():
    loader, fake = make_loader()
    text = "start = element p:root { empty }\n"
    first = loader.load(
        ref_text(
            text,
            "application/relax-ng-compact-syntax",
            base="https://example.test/inline.rnc",
            namespace={"p": "urn:a"},
        )
    )
    second = loader.load(
        ref_text(
            text,
            "application/relax-ng-compact-syntax",
            base="https://example.test/inline.rnc",
            namespace={"p": "urn:b"},
        )
    )
    assert first is not second
    assert first.key != second.key
    assert first.identity.digest == second.identity.digest
    assert len(fake.compile_calls) == 2
    # Actual native outcomes differ under the two inherited bindings.
    assert _native_accepts(first, "urn:a") is True
    assert _native_accepts(first, "urn:b") is False
    assert _native_accepts(second, "urn:b") is True
    assert _native_accepts(second, "urn:a") is False
    third = loader.load(
        ref_text(
            "start = element root { empty }\n",
            "application/relax-ng-compact-syntax",
            base="https://example.test/inline.rnc",
            namespace={"": "urn:a"},
        )
    )
    fourth = loader.load(
        ref_text(
            "start = element root { empty }\n",
            "application/relax-ng-compact-syntax",
            base="https://example.test/inline.rnc",
            namespace={"": "urn:b"},
        )
    )
    assert third is not fourth
    assert _native_accepts(third, "urn:a") is True
    assert _native_accepts(fourth, "urn:b") is True


# -- option absolute URIs at the loader boundary -------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        "phase",
        "/options/phase",
        "urn:",
        "https://exa mple.test/x",
        "https://example.test:bad/options/phase",
        "urn:option:%ZZ",
    ],
)
def test_loader_rejects_non_absolute_option_names(name, tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", VALID_XSD.encode()))
    loader, fake = make_loader(policy=policy)
    with pytest.raises(ValueError, match="absolute"):
        loader.load(
            ref_uri(str(tmp_path / "root.xsd"), "application/xml"),
            options=(SimpleOption(name, "check", True),),
        )
    assert policy.reads == []
    assert fake.compile_calls == []


@pytest.mark.parametrize("name", ["https://example.test:8443/options/phase", "urn:option:pha%20se"])
def test_loader_accepts_valid_port_and_percent_option_names(name):
    fake = FakeAdapter(effective_options={name: "check"})
    loader, _ = make_loader(fake=fake)
    entry = loader.load(
        ref_text(VALID_RNC, "application/relax-ng-compact-syntax"),
        options=(SimpleOption(name, "check", True),),
    )
    assert dict(entry.effective_options) == {name: "check"}


def test_loader_rejects_relative_full_option_name(tmp_path, policy_factory):
    policy = policy_factory(_both_spellings(tmp_path / "root.xsd", VALID_XSD.encode()))
    loader, fake = make_loader(policy=policy)
    with pytest.raises(ValueError, match="absolute"):
        loader.load(
            ref_uri(str(tmp_path / "root.xsd"), "application/xml"),
            options=(FullOption("relative", "check", True),),
        )
    assert policy.reads == []
    assert fake.compile_calls == []


# -- nested-schema cycles --------------------------------------------------------------------


def test_direct_nested_cycle_rejected_before_cache_or_compile():
    def factory(schema, _call):
        if schema.language == "nvdl":
            return ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>'))
        return None

    fake = FakeAdapter(nested_factory=factory)
    loader, _ = make_loader(fake=fake)
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>')))
    assert caught.value.code == "nvdl-schema-cycle"
    assert len(caught.value.chain) == 2
    assert caught.value.chain[0].location == caught.value.chain[1].location
    assert caught.value.chain[0].digest == caught.value.chain[1].digest
    assert loader.closure == ()
    assert loader.cache_size == 0
    assert len(fake.compile_calls) == 1


def test_indirect_nested_cycle_rejected_with_full_chain():
    text_a = f'<rules xmlns="{STRUCTURE_NS}">a</rules>'
    text_b = f'<rules xmlns="{STRUCTURE_NS}">b</rules>'

    def factory(schema, _call):
        # Inline-text nvdl stream bytes are the serialized parsed root.
        if schema.content is not None and b">a<" in schema.content:
            return ref_text(text_b, "application/xml")
        if schema.content is not None and b">b<" in schema.content:
            return ref_text(text_a, "application/xml")
        return None

    fake = FakeAdapter(nested_factory=factory)
    loader, _ = make_loader(fake=fake)
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(ref_text(text_a, "application/xml"))
    assert caught.value.code == "nvdl-schema-cycle"
    digests = [identity.digest for identity in caught.value.chain]
    assert len(digests) == 3
    assert digests[0] == digests[2] != digests[1]
    assert loader.closure == ()
    assert loader.cache_size == 0
    assert len(fake.compile_calls) == 2


def test_seeded_cache_cannot_hide_nested_cycle():
    state = {"nest": False}

    def factory(schema, _call):
        if state["nest"] and schema.language == "nvdl":
            return ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>'))
        return None

    fake = FakeAdapter(nested_factory=factory)
    loader, _ = make_loader(fake=fake)
    reference = lambda: ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>'))  # noqa: E731
    seeded = loader.load(reference())
    assert loader.cache_size == 1
    state["nest"] = True
    with pytest.raises(NvdlSchemaError) as caught:
        loader.load(reference(), attribute_mode=True)
    assert caught.value.code == "nvdl-schema-cycle"
    assert loader.cache_size == 1
    assert loader.closure == (seeded.identity,)
    # Seeded compile + attribute-mode attempt; the nested load never recompiled.
    assert len(fake.compile_calls) == 2


def test_repeated_non_active_load_reuses_cache_after_cycle():
    state = {"nest": True}

    def factory(schema, _call):
        if state["nest"] and schema.language == "nvdl":
            return ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>'))
        return None

    fake = FakeAdapter(nested_factory=factory)
    loader, _ = make_loader(fake=fake)
    reference = lambda: ref_element(ET.fromstring(f'<rules xmlns="{STRUCTURE_NS}"/>'))  # noqa: E731
    with pytest.raises(NvdlSchemaError):
        loader.load(reference())
    assert loader.closure == ()
    state["nest"] = False
    first = loader.load(reference())
    second = loader.load(reference())
    assert first is second
    assert len(fake.compile_calls) == 2
    assert loader.closure == (first.identity,)
