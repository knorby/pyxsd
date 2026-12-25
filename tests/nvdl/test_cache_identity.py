"""NVDL compiled-cache identity, offline misses, and corruption handling.

These tests compile real programs.  Cache identity is the loader's complete
key (resolved location, digest, language, options, attribute mode): changed
bytes and newly resolved aliases are distinct entries, while an exactly
repeated reference inside one program compilation is a hit that performs no
repeated underlying read -- including the transitive include read -- and a
compiled native schema is reused at validation time without re-reading its
resource.  Cached remote records additionally prove the D3 store hit never
re-fetches through the underlying remote policy.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest
from tests.nvdl.test_nvdl_policy import (
    DictPolicy,
    FakeResolver,
    FakeTransport,
    RevocableRemotePolicy,
)

import pyxsd.nvdl as nvdl
from pyxsd.catalog import (
    Catalog,
    FileCatalogSource,
    ResourceCache,
    ResourceUnavailable,
    VerifiedResourceStore,
)
from pyxsd.catalog.records import ResourceRecord
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    SourceRef,
    Validity,
)
from pyxsd.resource_policy import ResourceData
from pyxsd.xdm.nodes import XdmDocument

NVDL_NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
ROOT_URL = "https://a.example/root.xsd"

XSD_ROOT_ITEM = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:element name="root"><xs:complexType>'
    '<xs:sequence><xs:element name="item" type="xs:string"/></xs:sequence>'
    "</xs:complexType></xs:element></xs:schema>"
)
XSD_WITH_INCLUDE = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:include schemaLocation="types.xsd"/>'
    '<xs:element name="root" type="Number"/></xs:schema>'
)
XSD_TYPES = (
    f'<xs:schema xmlns:xs="{XSD_NS}"><xs:simpleType name="Number">'
    '<xs:restriction base="xs:int"/></xs:simpleType></xs:schema>'
)


def script_for(ref: str, *, second_ref: str | None = None) -> bytes:
    second = f'<validate schema="{second_ref}" useMode="m"/>' if second_ref is not None else ""
    text = (
        f'<rules xmlns="{NVDL_NS}" startMode="m"><mode name="m">'
        f'<anyNamespace match="elements"><validate schema="{ref}" useMode="m"/>{second}</anyNamespace>'
        '<anyNamespace match="attributes"><attach/></anyNamespace>'
        "</mode></rules>"
    )
    return text.encode()


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode())),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


def compile_script(text: bytes, **kwargs):
    return nvdl.compile(io.BytesIO(text), **kwargs)


# -- changed bytes and aliases ----------------------------------------------------


def test_changed_schema_bytes_change_program_and_closure_digest(tmp_path):
    schema_path = tmp_path / "schema.xsd"
    schema_path.write_text(XSD_ROOT_ITEM, encoding="utf-8")
    script_path = tmp_path / "program.nvdl"
    script_path.write_text(script_for("schema.xsd").decode(), encoding="utf-8")

    first = nvdl.compile(str(script_path))
    changed = XSD_ROOT_ITEM.replace('type="xs:string"', 'type="xs:int"', 1)
    schema_path.write_text(changed, encoding="utf-8")
    second = nvdl.compile(str(script_path))

    assert first.identity != second.identity
    assert first.schema_closure[0].location == second.schema_closure[0].location
    assert first.schema_closure[0].digest == sha256(XSD_ROOT_ITEM.encode()).hexdigest()
    assert second.schema_closure[0].digest == sha256(changed.encode()).hexdigest()
    assert first.schema_closure[0].digest != second.schema_closure[0].digest


def _local_catalog(tmp_path: Path, entries: list[tuple[str, bytes]]):
    (tmp_path / "root.xsd").write_bytes(entries[0][1])
    manifest = tmp_path / "catalog.toml"
    body = "".join(
        f'[resources.{name}]\nrevision = "1"\npath = "root.xsd"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\nmedia_type = "text/xml"\n'
        for name, content in entries
    )
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "nvdl/test_cache_identity/1"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        + body,
        encoding="utf-8",
    )
    return Catalog.load([FileCatalogSource(manifest)])


def test_new_resolved_alias_same_bytes_is_distinct_compiled_key(tmp_path):
    content = XSD_ROOT_ITEM.encode()
    catalog = _local_catalog(tmp_path, [("a", content), ("b", content)])
    resolved = str((tmp_path / "root.xsd").resolve())
    policy = DictPolicy(
        {_both(tmp_path, content)[0]: content, _both(tmp_path, content)[1]: content}
    )
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    program = compile_script(
        script_for("catalog:demo/resource/a@1", second_ref="catalog:demo/resource/b@1"),
        resource_policy=policy,
        catalog=catalog,
        resource_store=store,
    )
    entries = list(program._compiled.values())
    assert len(entries) == 2
    assert entries[0] is not entries[1]
    assert entries[0].key != entries[1].key
    assert entries[0].identity.digest == entries[1].identity.digest
    assert entries[0].identity.location != entries[1].identity.location
    assert {identity.location for identity in program.schema_closure} == {
        "catalog:demo/resource/a@1",
        "catalog:demo/resource/b@1",
    }
    assert resolved.endswith("root.xsd")


def _both(tmp_path: Path, content: bytes) -> tuple[str, str]:
    path = tmp_path / "root.xsd"
    return str(path), str(path.resolve())


# -- compiled-cache hits: zero repeated underlying reads ---------------------------


def test_repeated_reference_in_one_program_reads_resource_once(tmp_path):
    # Two validate actions name the same referenced schema, whose XSD in
    # turn includes a second resource.  One program compilation is one
    # loader lifetime: the second action is a compiled-cache hit, so
    # neither the root read nor the transitive include read repeats.
    policy = DictPolicy({"root.xsd": XSD_WITH_INCLUDE.encode(), "types.xsd": XSD_TYPES.encode()})
    program = compile_script(script_for("root.xsd", second_ref="root.xsd"), resource_policy=policy)
    reads = [source for source, _base, _purpose in policy.reads]
    assert reads.count("root.xsd") == 1
    assert sum(1 for source in reads if "types.xsd" in source) == 1
    entries = list(program._compiled.values())
    assert entries[0] is entries[1]
    assert program._loader.cache_size == 1


def test_handbuilt_reference_without_namespace_context_deduplicates(tmp_path):
    # Programmatic simple scripts carry no parser namespace snapshot; the
    # within-compilation dedup key must still collide for equal references.
    from pyxsd.nvdl.compiler import NvdlProgram
    from pyxsd.nvdl.model import (
        NvdlLimits,
        SchemaReference,
        SimpleAction,
        SimpleMode,
        SimpleNvdlScript,
        SimpleRule,
    )
    from pyxsd.nvdl.schemas import NvdlSchemaLoader

    schema_path = tmp_path / "schema.xsd"
    schema_path.write_text(XSD_ROOT_ITEM, encoding="utf-8")

    def validate_action():
        return SimpleAction(
            kind="validate",
            use_mode="m",
            schema=SchemaReference(uri=str(schema_path)),
        )

    simple = SimpleNvdlScript(
        start_mode="m",
        modes={
            "m": SimpleMode(
                name="m",
                rules=(
                    SimpleRule(
                        kind="anyNamespace",
                        match="elements",
                        actions=(validate_action(), validate_action()),
                    ),
                ),
            )
        },
    )
    loader = NvdlSchemaLoader()
    program = NvdlProgram._from_simple(simple, loader=loader, limits=NvdlLimits())
    entries = list(program._compiled.values())
    assert entries[0] is entries[1]
    assert loader.cache_size == 1


def test_program_validation_reuses_compiled_schema_without_rereading(tmp_path):
    policy = DictPolicy({"root.xsd": XSD_WITH_INCLUDE.encode(), "types.xsd": XSD_TYPES.encode()})
    # The instance root validates against the including schema (root/Number).
    program = compile_script(script_for("root.xsd"), resource_policy=policy)
    reads_at_compile = len(policy.reads)
    assert reads_at_compile >= 2  # root + transitive include were read once

    document = pipeline_document("<root>4</root>")
    result = Pipeline().run(program.compile_plan(document), document)
    assert result.validity is Validity.VALID
    assert len(policy.reads) == reads_at_compile


def test_cached_remote_hit_performs_no_underlying_fetch_or_read(tmp_path):
    content = XSD_ROOT_ITEM.encode()
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "nvdl/test_cache_identity/2"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        "[resources.root]\n"
        'revision = "1"\n'
        f'url = "{ROOT_URL}"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\n'
        'media_type = "text/xml"\n',
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = cast(ResourceRecord, catalog.resolve("catalog:demo/resource/root@1"))
    store.put(record, ResourceData(ROOT_URL, content), provenance=record.provenance)

    transport = FakeTransport({ROOT_URL: content})
    resolver = FakeResolver()
    policy = RevocableRemotePolicy(transport, resolver)
    first = compile_script(
        script_for("catalog:demo/resource/root@1"),
        resource_policy=policy,
        catalog=catalog,
        resource_store=store,
    )
    assert first.schema_closure[0].digest == record.sha256
    assert transport.requests == resolver.calls == policy.reads == []
    assert policy.authorizations  # chain authorization consulted the origins

    transport.requests.clear()
    resolver.calls.clear()
    policy.reads.clear()
    policy.authorizations.clear()
    second = compile_script(
        script_for("catalog:demo/resource/root@1"),
        resource_policy=policy,
        catalog=catalog,
        resource_store=store,
    )
    assert second.identity == first.identity
    assert transport.requests == resolver.calls == policy.reads == []
    assert policy.authorizations


# -- offline miss and corrupt cache -------------------------------------------------


def test_offline_catalog_miss_is_operational_without_fetch(tmp_path):
    content = XSD_ROOT_ITEM.encode()
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "nvdl/test_cache_identity/3"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        "[resources.root]\n"
        'revision = "1"\n'
        f'url = "{ROOT_URL}"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\n'
        'media_type = "text/xml"\n',
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))  # empty cache
    transport = FakeTransport({ROOT_URL: content})
    resolver = FakeResolver()
    policy = RevocableRemotePolicy(transport, resolver)
    with pytest.raises(ResourceUnavailable):
        compile_script(
            script_for("catalog:demo/resource/root@1"),
            resource_policy=policy,
            catalog=catalog,
            resource_store=store,
        )
    # The offline composition never fetches and never repairs by retrieval.
    assert transport.requests == resolver.calls == policy.reads == []


def test_corrupt_cached_bytes_fail_verification_without_refetch(tmp_path):
    from pyxsd.catalog import ResourceVerificationError

    content = XSD_ROOT_ITEM.encode()
    manifest = tmp_path / "catalog.toml"
    manifest.write_text(
        'catalog_version = 1\nmanifest_id = "nvdl/test_cache_identity/4"\nnamespace = "demo"\nmanifest_revision = "1"\n'
        "[resources.root]\n"
        'revision = "1"\n'
        f'url = "{ROOT_URL}"\n'
        f'sha256 = "{sha256(content).hexdigest()}"\n'
        'media_type = "text/xml"\n',
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    record = cast(ResourceRecord, catalog.resolve("catalog:demo/resource/root@1"))
    store.put(record, ResourceData(ROOT_URL, content), provenance=record.provenance)
    store.cache._object_path(record.sha256).write_bytes(b"corrupt-content")

    transport = FakeTransport({ROOT_URL: content})
    policy = RevocableRemotePolicy(transport, FakeResolver())
    with pytest.raises(ResourceVerificationError):
        compile_script(
            script_for("catalog:demo/resource/root@1"),
            resource_policy=policy,
            catalog=catalog,
            resource_store=store,
        )
    assert transport.requests == []
    assert policy.reads == []


# -- cross-process identity under varied hash randomization ---------------------

_CROSS_PROCESS_PROGRAM = """
import io
import sys

import pyxsd.nvdl as nvdl
from pyxsd.pipeline import PipelineDocument, FormatRef, DocumentProvenance, SourceRef
from pyxsd.xdm.nodes import XdmDocument

NS = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
# The schema text is built here so the changed-bytes control cannot differ
# between processes except through the one authored replacement below.
SCHEMA = (
    '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
    '<xs:element name="root" type="xs:string"/></xs:schema>'
)
if len(sys.argv) > 1 and sys.argv[1] == "changed":
    SCHEMA = SCHEMA.replace('type="xs:string"', 'type="xs:int"')
SCRIPT = (
    f'<rules xmlns="{NS}" startMode="main"><mode name="main">'
    f'<anyNamespace match="elements"><validate><schema>{SCHEMA}</schema></validate></anyNamespace>'
    '<anyNamespace match="attributes"><attach/></anyNamespace>'
    "</mode></rules>"
)

program = nvdl.compile(io.BytesIO(SCRIPT.encode("utf-8")))
document = PipelineDocument(
    (XdmDocument.parse(io.BytesIO(b"<root>hello</root>")),),
    FormatRef("application/xml"),
    provenance=DocumentProvenance(SourceRef("memory")),
)
dispatch = program.dispatch(document)
plan = program.compile_plan(document, dispatch=dispatch)
print(program.identity)
print(dispatch.identity)
print(plan.identity)
print(program.schema_closure[0].digest)
print([candidate.candidate_id for candidate in dispatch.candidates][0])
"""


def test_program_identity_is_stable_across_processes_and_hash_seeds():
    outputs = []
    for seed in ("0", "1", "42", "random"):
        completed = subprocess.run(
            [sys.executable, "-c", _CROSS_PROCESS_PROGRAM],
            env={**os.environ, "PYTHONHASHSEED": seed},
            text=True,
            capture_output=True,
            check=True,
            timeout=120,
        )
        outputs.append(completed.stdout)
    assert outputs[0] == outputs[1] == outputs[2] == outputs[3]

    changed = subprocess.run(
        [sys.executable, "-c", _CROSS_PROCESS_PROGRAM, "changed"],
        env={**os.environ, "PYTHONHASHSEED": "0"},
        text=True,
        capture_output=True,
        check=True,
        timeout=120,
    )
    # Changed schema bytes are the control: program, plan, and closure
    # identities move, proving the equal outputs above are semantic
    # equality rather than a constant.
    original_lines = outputs[0].splitlines()
    changed_lines = changed.stdout.splitlines()
    assert changed_lines[0] != original_lines[0]  # program identity
    assert changed_lines[2] != original_lines[2]  # plan identity
    assert changed_lines[3] != original_lines[3]  # closure digest
