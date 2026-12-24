"""Authorize a catalog extension before composing it with private Python."""

from __future__ import annotations

import importlib.metadata
import sys
import tomllib
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from io import StringIO

import pytest
from test_extension_inventory import Source, collection_entry, envelope_toml, manifest_text

from pyxsd import ExtensionPolicy, Extensions, Schema, operation, validation_rule
from pyxsd.catalog import Catalog, CatalogDefinitionError, ManifestOffer, PackageLocator

TARGET = "catalog:demo/schema/s@1"
OTHER = "catalog:demo/schema/other@1"
PROFILE = "catalog:demo/profile/p@1"
KEY = "demo:svg@1"
SOURCE = "one.toml"
XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:complexType name="Rect"/>
  <xs:element name="rect" type="Rect"/>
</xs:schema>"""


class Rectangle:
    @operation
    def area(self) -> int:
        """Return area."""
        return 12

    def ordinary(self):
        return 4


def builder(*, key=KEY, mixin=Rectangle):
    origin, revision = key.split("@")
    registrations = Extensions(collection=origin, revision=revision)
    registrations.for_type("Rect", mixin=mixin)

    @validation_rule("shape", requires="lexical")
    def shape(document):
        return ()

    registrations.for_document(shape)
    return registrations


def entry(*, key=KEY, registrations=None, **changes):
    return collection_entry(
        **{
            "name": key.split(":")[-1].split("@")[0],
            "supplier": "demo-dist",
            "entry_point": "shapes",
            "inventory": tomllib.loads(
                (registrations or builder(key=key)).describe().to_manifest()
            ),
            **changes,
        }
    )


def data(*, collections=None, keys=(KEY,), selections=()):
    return {
        "collections": [entry()] if collections is None else collections,
        "defaults": [{"target": TARGET, "keys": list(keys)}],
        "selections": list(selections),
    }


def local(payload=None, **kwargs):
    return Catalog.load([Source({SOURCE: manifest_text(payload)})], **kwargs)


def grant(catalog, factory, *, key=KEY):
    from pyxsd.catalog import ExtensionGrant

    return ExtensionGrant(catalog, key, factory=factory)


def test_replacement_does_not_inherit_trust(monkeypatch):
    calls = []

    def original():
        calls.append("factory")
        return builder()

    payload = data()
    approved = grant(local(payload), original)
    claims_only = {"collections": [entry()]}
    manifests = {SOURCE: manifest_text(claims_only)}
    replacement = envelope_toml(payload={"defaults": [{"target": TARGET, "keys": [KEY]}]})
    replacement += '\n[schemas.s]\nrevision="1"\nlanguage="xsd"\nresource="resource/r@1"\n'
    catalog = Catalog.load(
        [Source(manifests), Source({"replacement": replacement}, (TARGET,))],
        extension_grants=(grant(local(claims_only), original),),
    )
    cases = (
        (catalog, "target"),
        (
            local(
                data(collections=[entry(implementation_revision="2")]), extension_grants=(approved,)
            ),
            "grant",
        ),
        (local(payload), "grant"),
    )
    for candidate, reason in cases:
        selection = candidate.extension_selection(TARGET)
        (claim,) = selection.claims
        assert claim.advertised and claim.selected and not claim.authorized and not claim.effective
        assert claim.blocked and reason in claim.reason and claim.remediation
        assert not candidate.extensions_for(TARGET).describe().operations
        with pytest.raises(CatalogDefinitionError, match=reason):
            candidate.extension_selection(
                TARGET, extension_policy=ExtensionPolicy(collections=(KEY,))
            )

    def no_probe(**kwargs):
        pytest.fail("explicit off must not enumerate suppliers")

    monkeypatch.setattr(importlib.metadata, "entry_points", no_probe)
    disabled = catalog.extension_selection(TARGET, extension_policy="off")
    assert not disabled.claims[0].selected
    assert not catalog.extensions_for(TARGET, extension_policy="off").describe().operations
    assert not calls


def test_plain_trusted_private_and_disabled_opens_are_independent():
    payload = data()
    reviewed = local(payload)
    trusted = local(payload, extension_grants=(grant(reviewed, builder),))
    resolution = trusted.extension_selection(TARGET)
    assert resolution.policy.collections == (KEY,)
    assert resolution.claims[0].effective
    assert resolution.inventory.operations[0].name == "area"
    with pytest.raises(FrozenInstanceError):
        resolution.policy = ExtensionPolicy()

    class Private(Rectangle):
        @operation
        def area(self) -> int:
            return 20

    private = Extensions()
    private.for_type("Rect", mixin=Private)
    selected = trusted.extensions_for(TARGET)
    extended = trusted.extensions_for(TARGET, extensions=private)
    disabled = trusted.extensions_for(TARGET, extension_policy="off", extensions=private)
    assert selected is not trusted.extensions_for(TARGET)
    assert (
        not Schema.compile(StringIO(XSD)).parse(StringIO("<rect/>")).methods_at("/rect").operations
    )
    assert (
        Schema.compile(StringIO(XSD), extensions=selected).parse(StringIO("<rect/>")).root.area()
        == 12
    )
    assert (
        Schema.compile(StringIO(XSD), extensions=extended).parse(StringIO("<rect/>")).root.area()
        == 20
    )
    doc = Schema.compile(StringIO(XSD), extensions=disabled).parse(StringIO("<rect/>"))
    assert doc.root.area() == 20 and not doc.methods_at("/rect").operations
    with pytest.raises(ValueError, match="prohibits"):
        Schema.compile(StringIO(XSD), extensions=disabled, extension_policy=ExtensionPolicy())
    assert (
        Schema.compile(StringIO(XSD), extensions=selected)
        .parse(StringIO("<rect/>"))
        .root.ordinary()
        == 4
    )


def test_profile_gate_is_normalized_to_validate_action_and_cannot_be_relaxed():
    from pyxsd.catalog import CatalogId, ExtensionScope

    policy = {"collections": [KEY], "extension_validation": "enforce", "rule_ids": ["shape"]}
    by_action = {"owner": PROFILE, "action": "bind-doc", "policy": policy}
    by_binding = {"owner": PROFILE, "binding": "doc", "policy": policy}
    payload = data(selections=(by_action, by_binding))
    catalog = local(payload, extension_grants=(grant(local(payload), builder),))
    scope = ExtensionScope(CatalogId.parse(PROFILE), "check")
    resolved = catalog.extension_selection(scope)
    assert resolved.action == "check" and str(resolved.target) == TARGET
    assert resolved.policy.rule_ids == (f"{KEY}#shape",)
    assert resolved.policy.extension_validation == "enforce"
    bound = catalog.extensions_for(scope)
    with pytest.raises(ValueError, match="enforcement"):
        Schema.compile(StringIO(XSD), extensions=bound, extension_policy="off")
    with pytest.raises(CatalogDefinitionError, match="enforcement"):
        catalog.extension_selection(scope, extension_policy="off")
    conflicting = dict(by_binding, policy={"operations": "off"})
    with pytest.raises(CatalogDefinitionError, match="conflicting"):
        local(data(selections=(by_action, conflicting))).extension_selection(scope)
    assert not catalog.extension_selection(replace(scope, action="other-check")).collections


def test_required_operation_cannot_be_hidden_by_private_mixin():
    class Hidden:
        def area(self):
            return 100

    private = Extensions()
    private.for_type("Rect", mixin=Hidden)
    payload = data()
    catalog = local(payload, extension_grants=(grant(local(payload), builder),))
    with pytest.raises(CatalogDefinitionError, match="hidden"):
        catalog.extensions_for(
            TARGET, extension_policy=ExtensionPolicy(operation_ids=("area",)), extensions=private
        )


@pytest.mark.parametrize(
    "policy",
    [
        ExtensionPolicy(operation_ids=("missing",)),
        ExtensionPolicy(rule_ids=("missing",)),
        ExtensionPolicy(operation_ids=("area",), exclude=(f"{KEY}#area",)),
        ExtensionPolicy(collections=("demo:missing@1",)),
    ],
)
def test_invalid_explicit_selection_fails_without_running_factory(policy):
    payload = data()
    catalog = local(
        payload,
        extension_grants=(grant(local(payload), lambda: pytest.fail("invalid selection ran")),),
    )
    with pytest.raises(CatalogDefinitionError):
        catalog.extensions_for(TARGET, extension_policy=policy)


def test_forged_namespace_cannot_appoint_target_default():
    payload = data()
    target = manifest_text(None)
    forged = envelope_toml(payload=payload)
    sources = [Source({SOURCE: target}), Source({"forged.toml": forged})]
    reviewed = Catalog.load(sources)
    catalog = Catalog.load(
        sources,
        extension_grants=(grant(reviewed, lambda: pytest.fail("forged default ran")),),
    )
    (claim,) = catalog.extension_selection(TARGET).claims
    assert claim.blocked and "owner" in claim.reason
    assert not catalog.extensions_for(TARGET).describe().operations


class Offers(Source):
    def manifests(self):
        return [
            ManifestOffer(
                data=offer.data,
                source_id=offer.source_id,
                package=PackageLocator("twelve_supplier", ""),
                distribution="demo-dist",
                distribution_version="1.2",
                manifest_path=SOURCE,
            )
            for offer in super().manifests()
        ]


def test_file_metadata_cannot_pose_as_installed_supplier():
    from pyxsd.catalog import ExtensionGrant

    sources = [Offers({SOURCE: manifest_text(data())})]
    reviewed = Catalog.load(sources)
    approved = ExtensionGrant(reviewed, KEY, entry_point_value="demo:factory")
    catalog = Catalog.load(sources, extension_grants=(approved,))
    assert "installed source" in catalog.extension_selection(TARGET).claims[0].reason


@pytest.mark.parametrize(
    "change",
    [
        "build",
        "value",
        "duplicate",
        "binding",
        "shadow",
        "supplier",
        "absent",
        "missing-module",
        "nonpackage",
        "late-shadow",
        None,
    ],
)
def test_installed_identity_is_checked_before_import(tmp_path, monkeypatch, change):
    from pyxsd.catalog import ExtensionGrant

    name = "twelve_supplier"
    module = f"{name}.shapes" if change != "missing-module" else "absent_supplier"
    package = tmp_path / name
    package.mkdir()
    marker = tmp_path / "imported"
    if change == "nonpackage":
        (tmp_path / f"{name}.py").write_text(
            "raise AssertionError('nonpackage imported')\n", encoding="ascii"
        )
    elif change == "late-shadow":
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "shapes.py").write_text(
            "raise AssertionError('workspace imported')\n", encoding="ascii"
        )
        (package / "__init__.py").write_text(f"__path__ = [{str(workspace)!r}]\n", encoding="ascii")
    else:
        (package / "__init__.py").touch()
    (package / "shapes.py").write_text(
        "from pathlib import Path\n"
        "from test_extension_resolution import builder\n"
        f"Path({str(marker)!r}).touch()\n",
        encoding="utf-8",
    )
    payload = data(collections=[entry(supplier="other")]) if change == "supplier" else data()
    text = manifest_text(payload)
    (package / SOURCE).write_text(text, encoding="utf-8")
    metadata = tmp_path / "demo_dist-1.2.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: demo-dist\nVersion: 1.2\n", encoding="ascii")
    (metadata / "entry_points.txt").write_text(
        f"[pyxsd.bindings]\nshapes = {module}:builder\n", encoding="ascii"
    )
    (metadata / "RECORD").write_text(
        f"{name}/__init__.py,,\n{name}/shapes.py,,\n{name}.py,,\n{name}/{SOURCE},,\n",
        encoding="ascii",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    dist = importlib.metadata.Distribution.at(metadata)
    (point,) = dist.entry_points
    # The catalog manifest source is host-owned fixture code, independent of
    # the separately installed binding entry point that must not load early.
    catalog_point = importlib.metadata.EntryPoint("catalog", f"{__name__}:Offers", "pyxsd.catalog")
    catalog_point = catalog_point._for(dist)
    original_load = importlib.metadata.EntryPoint.load

    def load_point(self):
        if self.group == "pyxsd.catalog":
            return lambda: Offers({SOURCE: text})
        return original_load(self)

    monkeypatch.setattr(importlib.metadata.EntryPoint, "load", load_point)
    reviewed = Catalog.discover(entry_points=lambda: [catalog_point])
    approved = ExtensionGrant(reviewed, KEY, entry_point_value=f"{module}:builder")
    catalog = Catalog.discover(entry_points=lambda: [catalog_point], extension_grants=(approved,))
    points = [point]
    if change == "build":
        (metadata / "METADATA").write_text("Name: demo-dist\nVersion: 9\n", encoding="ascii")
    if change == "value":
        points = [
            importlib.metadata.EntryPoint("shapes", f"{module}:other", point.group)._for(dist)
        ]
    if change == "duplicate":
        points *= 2
    if change == "absent":
        points.clear()
    if change == "shadow":
        shadow = tmp_path / "workspace"
        shadow.mkdir()
        (shadow / f"{name}.py").write_text(
            "raise AssertionError('workspace imported')\n", encoding="ascii"
        )
        monkeypatch.syspath_prepend(str(shadow))
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda *, group: points)
    binding = "xml" if change == "binding" else None
    try:
        resolution = catalog.extension_selection(TARGET, binding=binding)
        assert not marker.exists()
        (claim,) = resolution.claims
        if change is None:
            assert claim.authorized and claim.effective
            assert catalog.extensions_for(TARGET).describe().operations[0].name == "area"
            assert marker.exists()
            assert catalog.extension_selection(TARGET).claims[0].effective
        elif change == "late-shadow":
            assert claim.effective
            with pytest.raises(CatalogDefinitionError, match="outside the approved installation"):
                catalog.extensions_for(TARGET)
            assert not marker.exists()
        else:
            assert not claim.effective
            assert not catalog.extensions_for(TARGET, binding=binding).describe().operations
            with pytest.raises(CatalogDefinitionError):
                catalog.extensions_for(
                    TARGET, binding=binding, extension_policy=ExtensionPolicy(collections=(KEY,))
                )
            assert not marker.exists()
    finally:
        sys.modules.pop(module, None)
        sys.modules.pop(name, None)


@pytest.mark.parametrize(
    "change",
    [
        "inventory",
        "legacy",
        "predicate",
        "pin",
        "result",
        "origin",
        "rule-origin",
    ],
)
def test_factory_contract_is_verified_before_binding(change):
    from pyxsd.schemaless.nodes import attribute

    payload = data()

    def factory():
        if change == "result":
            return object()
        if change == "origin":
            return builder(key="demo:foreign@1")
        if change == "legacy":

            class Legacy(Rectangle):
                def __pyxsd_validate__(self):
                    pytest.fail("legacy hook ran")

            return builder(mixin=Legacy)
        result = builder()
        if change == "predicate":
            result.where(lambda _: pytest.fail("predicate ran"), Rectangle)
        if change == "pin":

            class Pinned:
                value = attribute("value", type="int")

            result.for_type("Rect", mixin=Pinned)
        if change == "inventory":
            result.for_type("Circle", mixin=Rectangle)
        if change == "rule-origin":
            foreign = Extensions(collection="demo:foreign", revision="1")

            @validation_rule("different-rule", requires="lexical")
            def rule(document):
                return ()

            foreign.for_document(rule)
            result.include(foreign)
        return result

    catalog = local(payload, extension_grants=(grant(local(payload), factory),))
    assert catalog.extension_selection(TARGET).claims[0].effective
    with pytest.raises(
        CatalogDefinitionError,
        match={
            "inventory": "inventory",
            "legacy": "legacy",
            "predicate": "predicate",
            "pin": "descriptor",
            "result": "Extensions",
            "origin": "foreign collection",
            "rule-origin": "inventory",
        }[change],
    ):
        catalog.extensions_for(TARGET)


def test_known_grammar_requires_verified_bytes_and_unambiguous_record(tmp_path):
    from pyxsd.catalog import (
        FileCatalogSource,
        ResourceCache,
        VerifiedGrammar,
        VerifiedResourceStore,
    )

    raw = XSD.encode()
    manifest = tmp_path / "manifest.toml"
    text = (
        envelope_toml(payload=data())
        + f"""
[resources.r]
revision = "1"
path = "schema.xsd"
sha256 = "{sha256(raw).hexdigest()}"
media_type = "text/xml"

[schemas.s]
revision = "1"
language = "xsd"
resource = "resource/r@1"
"""
    )
    manifest.write_text(text, encoding="utf-8")
    catalog = Catalog.load([FileCatalogSource(manifest)])
    record = catalog.get("catalog:demo/resource/r@1")
    store = VerifiedResourceStore(ResourceCache(tmp_path / "cache"))
    resource = store.read_local(record, provenance=record.provenance, content=raw)
    with pytest.raises(TypeError):
        catalog.extension_selection(resource)
    with pytest.raises(ValueError, match="digest"):
        VerifiedGrammar(resource, b"wrong")
    evidence = VerifiedGrammar(resource, raw)
    assert str(catalog.extension_selection(evidence).target) == TARGET
    manifest.write_text(
        text
        + """
[schemas.other]
revision = "1"
language = "xsd"
resource = "resource/r@1"
""",
        encoding="utf-8",
    )
    catalog = Catalog.load([FileCatalogSource(manifest)])
    with pytest.raises(CatalogDefinitionError, match="candidates: none"):
        catalog.extension_selection(evidence)
    record = catalog.get(record.id)
    resource = store.read_local(record, provenance=record.provenance, content=raw)
    with pytest.raises(CatalogDefinitionError, match=r"schema/other@1.*schema/s@1"):
        catalog.extension_selection(VerifiedGrammar(resource, raw))


def test_explicit_collection_order_and_additive_includes():
    second = "demo:second@1"

    class Second:
        @operation
        def area(self) -> int:
            return 21

        @operation
        def second_only(self) -> str:
            return "second"

    payload = data(
        collections=(entry(), entry(key=second, registrations=builder(key=second, mixin=Second))),
        keys=(second, KEY),
    )
    reviewed = local(payload)
    catalog = local(
        payload,
        extension_grants=(
            grant(reviewed, builder),
            grant(reviewed, lambda: builder(key=second, mixin=Second), key=second),
        ),
    )
    policy = ExtensionPolicy(collections=(KEY, second))
    resolution = catalog.extension_selection(TARGET, extension_policy=policy)
    assert [item.key for item in resolution.collections] == [KEY, second]
    assert [item.name for item in resolution.inventory.operations] == ["area", "second_only"]
    ext = catalog.extensions_for(TARGET, extension_policy=policy)
    assert (
        Schema.compile(StringIO(XSD), extensions=ext).parse(StringIO("<rect/>")).root.area() == 21
    )
    with pytest.raises(CatalogDefinitionError, match="ambiguous"):
        catalog.extension_selection(
            TARGET, extension_policy=ExtensionPolicy(operation_ids=("area",))
        )
    with pytest.raises(CatalogDefinitionError, match="hidden by"):
        catalog.extension_selection(
            TARGET, extension_policy=replace(policy, operation_ids=(f"{KEY}#area",))
        )
    additive = catalog.extension_selection(
        TARGET, extension_policy=ExtensionPolicy(collections=(), operation_ids=("second_only",))
    )
    assert additive.policy.collections == (second,)
    assert additive.policy.operation_ids == (f"{second}#operation:direct:second_only",)
    with pytest.raises(CatalogDefinitionError, match="excluded"):
        catalog.extension_selection(
            TARGET, extension_policy=ExtensionPolicy(collections=(second,), exclude=(second,))
        )


def test_private_exact_includes_and_compatible_override():
    class Private(Rectangle):
        @operation
        def area(self) -> int:
            return 20

        @operation
        def private_only(self) -> str:
            return "private"

    private = Extensions()
    private.for_type("Rect", mixin=Private)
    payload = data()
    catalog = local(payload, extension_grants=(grant(local(payload), builder),))
    choice = ExtensionPolicy(
        operations="selected", operation_ids=(f"{KEY}#area", "python@unversioned#private_only")
    )
    ext = catalog.extensions_for(TARGET, extension_policy=choice, extensions=private)
    assert ext.extension_policy.operation_ids == (
        "python@unversioned#operation:direct:area",
        "python@unversioned#operation:direct:private_only",
    )
    doc = Schema.compile(StringIO(XSD), extensions=ext).parse(StringIO("<rect/>"))
    assert {operation.name for operation in doc.methods_at("/rect").operations} == {
        "area",
        "private_only",
    }


def test_host_restriction_applies_to_selection_and_compiler():
    from pyxsd.catalog import CatalogSettings

    payload = data()
    catalog = local(
        payload,
        extension_grants=(grant(local(payload), builder),),
        settings=CatalogSettings(extension_policy=ExtensionPolicy(operations="off")),
    )
    with pytest.raises(CatalogDefinitionError, match="prohibits published operations"):
        catalog.extension_selection(TARGET, extension_policy=ExtensionPolicy())
    ext = catalog.extensions_for(TARGET)
    doc = Schema.compile(StringIO(XSD), extensions=ext).parse(StringIO("<rect/>"))
    assert doc.root.area() == 12
    assert not doc.methods_at("/rect").operations
    with pytest.raises(ValueError, match="prohibits published operations"):
        Schema.compile(StringIO(XSD), extensions=ext, extension_policy=ExtensionPolicy())


@pytest.mark.parametrize("kind", ["operation", "rule"])
def test_explicit_request_cannot_include_host_exclusion(kind):
    from pyxsd.catalog import CatalogSettings

    payload = data()
    catalog = local(
        payload,
        extension_grants=(grant(local(payload), lambda: pytest.fail("excluded factory ran")),),
        settings=CatalogSettings(extension_policy=ExtensionPolicy(exclude=("area", "shape"))),
    )
    policy = (
        ExtensionPolicy(operation_ids=("area",))
        if kind == "operation"
        else ExtensionPolicy(rule_ids=("shape",))
    )
    with pytest.raises(CatalogDefinitionError, match="required"):
        catalog.extensions_for(TARGET, extension_policy=policy)


def test_compiler_cannot_remove_required_calls_or_rules():
    payload = data()
    catalog = local(payload, extension_grants=(grant(local(payload), builder),))
    ext = catalog.extensions_for(
        TARGET,
        extension_policy=ExtensionPolicy(extension_validation="enforce", operation_ids=("area",)),
    )
    with pytest.raises(ValueError, match="required operation"):
        Schema.compile(
            StringIO(XSD),
            extensions=ext,
            extension_policy=ExtensionPolicy(operations="off", extension_validation="enforce"),
        )
    with pytest.raises(ValueError, match="required rule"):
        Schema.compile(
            StringIO(XSD),
            extensions=ext,
            extension_policy=ExtensionPolicy(extension_validation="enforce", exclude=("shape",)),
        )


def test_no_factory_runs_when_the_collection_has_no_enabled_behavior():
    calls = []

    def shapes():
        calls.append("factory")
        return builder()

    payload = data()
    catalog = local(payload, extension_grants=(grant(local(payload), shapes),))
    policy = ExtensionPolicy(operations="off", exclude=("rule:document:shape",))
    (decision,) = catalog.extension_selection(TARGET, extension_policy=policy).claims
    assert decision.selected and not decision.effective and not decision.blocked
    assert not catalog.extensions_for(TARGET, extension_policy=policy).describe().rules
    assert not calls


@pytest.mark.parametrize(
    "problem",
    [
        "action",
        "target",
        "binding",
        "alternative",
        "wrong-path",
        "overlay",
        "same-overlay",
        None,
    ],
)
def test_implementation_policy_is_scoped_to_its_profile_action(problem):
    from pyxsd.catalog import ActionSpec, CatalogId, ExtensionScope, ProfileOverlay, ReplaceAction

    implementation = "catalog:demo/implementation/i@1"
    other = "catalog:demo/implementation/unrelated@1"
    row = {"owner": implementation, "binding": "doc", "policy": {"collections": [KEY]}}
    payload = data(selections=(row,))
    if problem == "action":
        row.pop("binding")
        row["action"] = "doc"  # Port names are only allowed in the binding field.
    if problem == "target":
        row.pop("binding")
        row["action"] = "other-check"
    if problem == "binding":
        row["policy"]["collections"] = ["demo:xml@1"]
        payload["collections"].append(
            entry(
                name="xml",
                binding="xml",
                inventory={"operations": []},
            )
        )
    text = manifest_text(payload).replace(
        '[formulas.f]\nrevision = "1"', f'[formulas.f]\nrevision = "1"\nprofile = "{PROFILE}"'
    )
    text += """
[formulas.unrelated]
revision = "1"
input = "format/data@1"
output = "format/data@1"

[implementations.unrelated]
revision = "1"
formula = "formula/unrelated@1"
steps = ["transform/t@1"]
"""
    sources = [Source({SOURCE: text})]
    reviewed = Catalog.load(sources)
    catalog = Catalog.load(sources, extension_grants=(grant(reviewed, builder),))
    profile = CatalogId.parse(PROFILE)
    if problem == "overlay":
        profile = ProfileOverlay(
            profile,
            (
                ReplaceAction(
                    "check", ActionSpec("check", "validate", {"schema": "schema/other@1"})
                ),
            ),
            overlay_id="changed-target",
        ).apply(catalog.get(profile))
    if problem == "same-overlay":
        profile = ProfileOverlay(profile, (), overlay_id="noop").apply(catalog.get(profile))
    path = (CatalogId.parse(other if problem == "alternative" else implementation),)
    if problem == "wrong-path":
        path += (CatalogId.parse(other),)
    scope = ExtensionScope(profile, "doc", path)
    if problem in (None, "same-overlay"):
        selected = catalog.extension_selection(scope)
        assert tuple(map(str, selected.owners)) == (PROFILE, implementation)
        assert tuple(map(str, selected.implementations)) == (implementation,)
        assert selected.action == "check"
        assert selected.policy.collections == (KEY,)
    else:
        with pytest.raises(
            CatalogDefinitionError,
            match={
                "action": "action",
                "target": "incompatible",
                "binding": "incompatible",
                "alternative": "does not use profile",
                "wrong-path": "outside the selected implementation path",
                "overlay": "changes",
            }[problem],
        ):
            catalog.extensions_for(scope)


def test_invalid_host_configuration_fails_at_the_boundary():
    from pyxsd.catalog import CatalogSettings, ExtensionGrant, VerifiedGrammar

    reviewed = local(data())
    with pytest.raises(ValueError, match="exactly one"):
        ExtensionGrant(reviewed, KEY)
    with pytest.raises(TypeError, match="callable"):
        ExtensionGrant(reviewed, KEY, factory="demo:factory")
    with pytest.raises(TypeError, match="string"):
        ExtensionGrant(reviewed, KEY, entry_point_value=1)
    with pytest.raises(ValueError, match="empty"):
        ExtensionGrant(reviewed, KEY, entry_point_value="")
    with pytest.raises(TypeError, match="ExtensionGrant"):
        Catalog.load((), extension_grants=(None,))
    approved = grant(reviewed, builder)
    with pytest.raises(ValueError, match="duplicate extension grant"):
        Catalog.discover(installed=False, extension_grants=(approved, approved))
    with pytest.raises(TypeError, match="extension_policy"):
        CatalogSettings(extension_policy="off")
    with pytest.raises(TypeError, match="extension_policy"):
        reviewed.extension_selection(TARGET, extension_policy="anything")
    with pytest.raises(TypeError, match="Extensions builder"):
        reviewed.extensions_for(TARGET, extensions=object())
    with pytest.raises(TypeError, match="captured bytes"):
        VerifiedGrammar(TARGET, b"")
    with pytest.raises(CatalogDefinitionError, match="schema or format"):
        reviewed.extension_selection(PROFILE)


def test_neither_format_name_nor_catalog_metadata_selects_an_ambiguous_binding():
    target = "catalog:demo/format/data@1"
    json_collection = entry(
        name="json", binding="json", target=target, inventory={"operations": []}
    )
    toml_collection = dict(json_collection, name="toml", binding="toml")
    catalog = local({"collections": [json_collection, toml_collection]})
    with pytest.raises(CatalogDefinitionError, match="multiple extension bindings"):
        catalog.extension_selection(target)
    with pytest.raises(CatalogDefinitionError, match="incompatible with format"):
        catalog.extension_selection(target, binding="rng")
    assert catalog.extension_selection(target, binding="json").binding == "json"
    assert not local({"collections": [json_collection]}).extensions_for(target).describe().members
    with pytest.raises(CatalogDefinitionError, match="incompatible with target"):
        catalog.extension_selection(TARGET, binding="toml")

    class Native:
        @operation
        def reveal(self) -> int:
            return 1

    private = Extensions()
    private.for_pointer("", mixin=Native)
    catalog = local(None)
    result = catalog.extensions_for(
        target,
        extensions=private,
        extension_policy=ExtensionPolicy(collections=("python@unversioned",)),
    )
    assert result.describe().operations[0].name == "reveal"


def test_forged_selection_row_does_not_own_the_profile():
    from pyxsd.catalog import CatalogId, ExtensionScope

    sources = [
        Source({SOURCE: manifest_text(None)}),
        Source(
            {
                "forged": envelope_toml(
                    payload={"selections": [{"owner": PROFILE, "action": "check", "policy": {}}]}
                ),
            }
        ),
    ]
    with pytest.raises(CatalogDefinitionError, match="owner"):
        Catalog.load(sources).extension_selection(ExtensionScope(CatalogId.parse(PROFILE), "check"))


@pytest.mark.parametrize(
    "problem",
    [
        "gate",
        "unknown",
        "non-profile",
        "bad-binding",
        "non-validator",
        "wrong-engine",
        "no-rows",
    ],
)
def test_workflow_scope_requires_an_actual_compatible_validation_action(problem):
    from pyxsd.catalog import ActionSpec, CatalogId, ExtensionScope, ProfileOverlay, ReplaceAction

    catalog = local(data())
    profile = CatalogId.parse(PROFILE)
    if problem == "non-profile":
        profile = CatalogId.parse(TARGET)
    if problem == "non-validator":
        overlay = ProfileOverlay(
            profile,
            (ReplaceAction("bind-doc", ActionSpec("bind-doc", "bind", {"from": "gate"})),),
            overlay_id="bad-bind",
        )
        profile = overlay.apply(catalog.get(profile))
    action = {"gate": "gate", "unknown": "missing", "non-validator": "bind-doc"}.get(
        problem, "check"
    )
    scope = ExtensionScope(profile, action)
    if problem == "no-rows":
        assert (
            catalog.extension_selection(
                scope, extension_policy=ExtensionPolicy()
            ).policy.collections
            == ()
        )
    else:
        match = {
            "gate": "does not support",
            "unknown": "unknown",
            "non-profile": "not an extension",
            "non-validator": "no validate source",
            "bad-binding": "native binding",
            "wrong-engine": "does not support",
        }[problem]
        if problem == "wrong-engine":
            choices = data(selections=({"owner": PROFILE, "action": "check", "policy": {}},))
            text = manifest_text(choices).replace(
                'schema = "schema/s@1"', 'schema = "schema/schematron-schema@1"', 1
            )
            catalog = Catalog.load([Source({SOURCE: text})])
        with pytest.raises(CatalogDefinitionError, match=match):
            catalog.extension_selection(scope, binding="xml" if problem == "bad-binding" else None)


def test_cannot_reuse_stale_overlay_provenance():
    from pyxsd.catalog import CatalogId, ExtensionScope, ProfileOverlay

    catalog = local(data())
    identity = CatalogId.parse(PROFILE)
    overlay = ProfileOverlay(identity, (), overlay_id="noop").apply(catalog.get(identity))
    selected = catalog.extension_selection(ExtensionScope(overlay, "other-check"))
    assert selected.overlay_sha256 == overlay.overlay_sha256
    changed = local(data(keys=()))
    with pytest.raises(CatalogDefinitionError, match="stale profile provenance"):
        changed.extension_selection(ExtensionScope(overlay, "other-check"))


def test_private_layer_cannot_forge_an_origin_or_override_with_another_contract():
    payload = data()
    catalog = local(payload, extension_grants=(grant(local(payload), builder),))
    with pytest.raises(CatalogDefinitionError, match="reuse a catalog collection identity"):
        catalog.extensions_for(TARGET, extensions=builder())

    class Incompatible:
        @operation
        def area(self) -> str:
            return "not a number"

    private = Extensions()
    private.for_type("Rect", mixin=Incompatible)
    with pytest.raises(CatalogDefinitionError, match="incompatible winner"):
        catalog.extensions_for(
            TARGET,
            extensions=private,
            extension_policy=ExtensionPolicy(operation_ids=(f"{KEY}#area",)),
        )
    with pytest.raises(CatalogDefinitionError, match="prohibits published operations"):
        catalog.extensions_for(
            TARGET, extensions=Extensions(extension_policy=ExtensionPolicy(operations="off"))
        )


def test_untrusted_auto_exclude_and_enforcement_remain_independent():
    catalog = local(data())
    (omitted,) = catalog.extension_selection(
        TARGET, extension_policy=ExtensionPolicy(exclude=(KEY,))
    ).claims
    assert not omitted.selected and "excluded" in omitted.reason
    with pytest.raises(CatalogDefinitionError, match="grant"):
        catalog.extension_selection(
            TARGET, extension_policy=ExtensionPolicy(extension_validation="enforce")
        )
    assert not catalog.extension_selection(OTHER).claims


def test_grant_pins_collection_source_even_with_unchanged_target_and_build():
    own = manifest_text(None)
    collection = envelope_toml(payload={"collections": [entry()]})
    sources = [Source({SOURCE: own, "supplier": collection})]
    reviewed = Catalog.load(sources)
    approved = grant(reviewed, lambda: pytest.fail("replacement source ran"))
    catalog = Catalog.load(
        [Source({SOURCE: own, "different-supplier": collection})],
        extension_grants=(approved,),
    )
    with pytest.raises(CatalogDefinitionError, match="collection source"):
        catalog.extensions_for(TARGET, extension_policy=ExtensionPolicy(collections=(KEY,)))


def test_host_exact_collection_list_does_not_publish_private_methods():
    from pyxsd.catalog import CatalogSettings

    class Private:
        @operation
        def local_method(self) -> int:
            return 9

    private = Extensions()
    private.for_type("Rect", mixin=Private)
    payload = data()
    catalog = local(
        payload,
        extension_grants=(grant(local(payload), builder),),
        settings=CatalogSettings(extension_policy=ExtensionPolicy(collections=(KEY,))),
    )
    ext = catalog.extensions_for(TARGET, extensions=private)
    doc = Schema.compile(StringIO(XSD), extensions=ext).parse(StringIO("<rect/>"))
    assert doc.root.local_method() == 9
    assert {op.name for op in doc.methods_at("/rect").operations} == {"area"}


@pytest.mark.parametrize("spelling", ("operation:view:area", f"{KEY}#operation:view:area"))
def test_receiver_qualified_include_cannot_publish_the_direct_operation(spelling):
    class View:
        @operation
        def area(self) -> str:
            return "view area"

    def factory():
        registrations = builder()
        registrations.for_occurrence("/rect", mixin=View)
        return registrations

    payload = data(collections=[entry(registrations=factory())])
    catalog = local(payload, extension_grants=(grant(local(payload), factory),))
    requested = ExtensionPolicy(operations="selected", operation_ids=(spelling,))
    resolved = catalog.extension_selection(TARGET, extension_policy=requested)
    assert resolved.policy.operation_ids == (f"{KEY}#operation:view:area",)
    assert [(op.name, op.selector.receiver) for op in resolved.inventory.operations] == [
        ("area", "view"),
    ]
    ext = catalog.extensions_for(TARGET, extension_policy=requested)
    doc = Schema.compile(StringIO(XSD), extensions=ext).parse(StringIO("<rect/>"))
    assert doc.root.area() == 12
    assert doc.view_at("/rect").area() == "view area"
    assert [(op.name, op.selector.receiver) for op in doc.methods_at("/rect").operations] == [
        ("area", "view"),
    ]
    with pytest.raises(ValueError, match="operations exceed"):
        Schema.compile(
            StringIO(XSD),
            extensions=ext,
            extension_policy=ExtensionPolicy(operations="selected", operation_ids=(f"{KEY}#area",)),
        )
    exact = ExtensionPolicy(
        operations="selected",
        operation_ids=(f"{KEY}#operation:view:area",),
        exclude=("operation:direct:area",),
    )
    assert (
        len(
            Schema.compile(StringIO(XSD), extensions=ext, extension_policy=exact)
            .parse(StringIO("<rect/>"))
            .methods_at("/rect")
            .operations
        )
        == 1
    )
    with pytest.raises(ValueError, match="required operation"):
        Schema.compile(
            StringIO(XSD),
            extensions=ext,
            extension_policy=replace(exact, exclude=("operation:view:area",)),
        )


def test_same_collection_operation_names_on_different_selectors_are_ambiguous():
    class Circle:
        @operation
        def area(self) -> str:
            return "circle area"

    registrations = builder()
    registrations.for_type("Circle", mixin=Circle)
    payload = data(collections=[entry(registrations=registrations)])
    catalog = local(payload, extension_grants=(grant(local(payload), lambda: registrations),))
    for spelling in ("area", f"{KEY}#area", f"{KEY}#operation:direct:area"):
        with pytest.raises(CatalogDefinitionError, match="ambiguous published operation"):
            catalog.extension_selection(
                TARGET, extension_policy=ExtensionPolicy(operation_ids=(spelling,))
            )


def test_receiver_exclusion_leaves_view_and_same_named_rule_available():
    class View:
        @operation
        def area(self) -> str:
            return "view area"

    def factory():
        registrations = builder()
        registrations.for_occurrence("/rect", mixin=View)

        @registrations.for_document
        @validation_rule("area", requires="lexical")
        def check_area(doc):
            return ()

        return registrations

    payload = data(collections=[entry(registrations=factory())])
    catalog = local(payload, extension_grants=(grant(local(payload), factory),))
    policy = ExtensionPolicy(exclude=("operation:direct:area",))
    resolved = catalog.extension_selection(TARGET, extension_policy=policy)
    assert [(op.name, op.selector.receiver) for op in resolved.inventory.operations] == [
        ("area", "view"),
    ]
    doc = Schema.compile(
        StringIO(XSD), extensions=catalog.extensions_for(TARGET, extension_policy=policy)
    )
    parsed = doc.parse(StringIO("<rect/>"))
    assert [(op.name, op.selector.receiver) for op in parsed.methods_at("/rect").operations] == [
        ("area", "view"),
    ]
    assert parsed.validation.evaluated_count == 2
    rules_only = ExtensionPolicy(exclude=(f"{KEY}#rule:document:area",))
    selected = catalog.extensions_for(TARGET, extension_policy=rules_only)
    parsed = Schema.compile(StringIO(XSD), extensions=selected).parse(StringIO("<rect/>"))
    assert {op.selector.receiver for op in parsed.methods_at("/rect").operations} == {
        "direct",
        "view",
    }
    assert parsed.validation.evaluated_count == 1


def test_enforcement_preserves_the_qualified_rule_exclusion_boundary():
    payload = data()
    catalog = local(payload, extension_grants=(grant(local(payload), builder),))
    ext = catalog.extensions_for(
        TARGET,
        extension_policy=ExtensionPolicy(extension_validation="enforce"),
    )
    with pytest.raises(ValueError, match="required rule"):
        Schema.compile(
            StringIO(XSD),
            extensions=ext,
            extension_policy=ExtensionPolicy(
                extension_validation="enforce", exclude=(f"{KEY}#rule:document:shape",)
            ),
        )


def test_companion_manifest_preserves_source_ownership():
    from pyxsd.catalog import CatalogId, ExtensionScope

    payload = data(
        selections=(
            {
                "owner": PROFILE,
                "action": "check",
                "policy": {
                    "operations": "off",
                    "extension_validation": "enforce",
                    "rule_ids": ["shape"],
                },
            },
        )
    )
    sources = [
        Source({"schema.toml": manifest_text(None), "ext.toml": envelope_toml(payload=payload)})
    ]
    reviewed = Catalog.load(sources)
    catalog = Catalog.load(sources, extension_grants=(grant(reviewed, builder),))
    assert catalog.extension_selection(TARGET).claims[0].effective
    scoped = catalog.extensions_for(ExtensionScope(CatalogId.parse(PROFILE), "check"))
    doc = Schema.compile(StringIO(XSD), extensions=scoped).parse(StringIO("<rect/>"))
    assert doc.validation.policy.extension_validation == "enforce"
    assert doc.validation.evaluated_count == 1
    assert not doc.methods_at("/rect").operations


def test_caller_auto_policy_does_not_erase_profile_operation_requirement():
    from pyxsd.catalog import CatalogId, ExtensionScope

    class Hidden:
        def area(self):
            return 27

    payload = data(
        selections=(
            {
                "owner": PROFILE,
                "action": "check",
                "policy": {"operation_ids": ["area"]},
            },
        )
    )
    catalog = local(payload, extension_grants=(grant(local(payload), builder),))
    scope = ExtensionScope(CatalogId.parse(PROFILE), "check")
    request = ExtensionPolicy()
    assert catalog.extension_selection(scope, extension_policy=request).policy.operation_ids == (
        f"{KEY}#operation:direct:area",
    )
    private = Extensions()
    private.for_type("Rect", mixin=Hidden)
    with pytest.raises(CatalogDefinitionError, match="hidden"):
        catalog.extensions_for(scope, extension_policy=request, extensions=private)


def test_missing_scope_binding_does_not_match_an_unnamed_bind():
    from pyxsd.catalog import CatalogId, ExtensionScope

    text = manifest_text(None).replace(', name = "doc"', "").replace('bindings = ["doc"]', "")
    catalog = Catalog.load([Source({SOURCE: text})])
    with pytest.raises(CatalogDefinitionError, match=r"unknown.*binding"):
        catalog.extension_selection(ExtensionScope(CatalogId.parse(PROFILE), None))


@pytest.mark.parametrize("problem", ("duplicate", "selector"))
def test_private_composition_errors_use_catalog_contract(problem):
    private = Extensions()
    if problem == "selector":
        private.for_pointer("", mixin=Rectangle)
    else:

        class First:
            @validation_rule("duplicate", requires="lexical")
            def check_first(self):
                return ()

        class Second:
            @validation_rule("duplicate", requires="lexical")
            def check_second(self):
                return ()

        private.for_type("Rect", mixin=First)
        private.for_type("Rect", mixin=Second)
    expected = "duplicate validation rule" if problem == "duplicate" else "for_pointer"
    with pytest.raises(CatalogDefinitionError, match=expected):
        local(None).extensions_for(TARGET, extensions=private)


def test_catalog_equality_ignores_host_capability_identity():
    payload = data()
    reviewed = local(payload)
    first = local(payload, extension_grants=(grant(reviewed, builder),))
    second = local(payload, extension_grants=(grant(reviewed, lambda: builder()),))
    assert first == second == reviewed


MULTI_RULE_XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:complexType name="RectType"><xs:attribute name="width" type="xs:string"/></xs:complexType>
  <xs:complexType name="CircleType"><xs:attribute name="r" type="xs:string"/></xs:complexType>
  <xs:complexType name="EmptyType"/>
  <xs:element name="root">
    <xs:complexType><xs:sequence>
      <xs:element name="rect" type="RectType" minOccurs="0" maxOccurs="unbounded"/>
      <xs:element name="circle" type="CircleType" minOccurs="0" maxOccurs="unbounded"/>
    </xs:sequence></xs:complexType>
  </xs:element>
</xs:schema>"""


def _multi_rule_builder(*, origin="demo:svg", revision="1", with_overlap=True):
    from pyxsd import lexical_attribute
    from pyxsd.validation import IssueSeverity, ValidationIssue

    calls = []

    @validation_rule("negative-dimensions", requires="lexical")
    def negative(receiver):
        node = receiver.node if hasattr(receiver, "node") else receiver
        attr = (
            "width"
            if node._name_ in ("rect", "{urn:x}rect") or node._name_.endswith("}rect")
            else "r"
        )
        raw = lexical_attribute(receiver, attr)
        calls.append((attr, id(node)))
        if raw is not None and float(raw) < 0:
            return [
                ValidationIssue(
                    IssueSeverity.ERROR, "negative-dimensions", f"negative {attr} {raw}"
                )
            ]
        return []

    class RectRule:
        __slots__ = ()
        _check = negative

    class CircleRule:
        __slots__ = ()
        _check = negative

    ext = Extensions(collection=origin, revision=revision)
    ext.for_type("RectType", mixin=RectRule)
    ext.for_type("CircleType", mixin=CircleRule)
    if with_overlap:
        # Second selector for rect with a view receiver: same rule function and local_id.
        class RectViewRule:
            __slots__ = ()
            _check = negative

        ext.for_occurrence("/root/rect", mixin=RectViewRule)
    negative.calls = calls
    return ext, calls


def test_multi_selector_rule_activation_policy_and_per_occurrence_once():
    from pyxsd import Schema

    ext, _calls = _multi_rule_builder()
    inventory = tomllib.loads(ext.describe().to_manifest())
    assert len(inventory["rules"]) == 3

    payload = {
        "collections": [collection_entry(name="svg", inventory=inventory)],
        "defaults": [{"target": TARGET, "keys": [KEY]}],
    }
    base = local(payload)
    from pyxsd.catalog import ExtensionGrant

    catalog = local(
        payload,
        extension_grants=(ExtensionGrant(base, KEY, factory=ext.__class__ and (lambda: ext)),),
    )
    # Note: activation snapshot holds registrations referencing `negative` function above.

    # Bare rule ID and receiver-specific spellings all resolve without false ambiguity.
    policies = (
        ExtensionPolicy(rule_ids=("negative-dimensions",)),
        ExtensionPolicy(rule_ids=(f"{KEY}#negative-dimensions",)),
        ExtensionPolicy(rule_ids=("rule:view:negative-dimensions",)),
        ExtensionPolicy(rule_ids=(f"{KEY}#rule:view:negative-dimensions",)),
    )
    for policy in policies:
        selected = catalog.extension_selection(TARGET, extension_policy=policy)
        assert not any(c.blocked for c in selected.claims if c.selected)
        assert len(selected.inventory.rules) == 3
        ext_for_compile = catalog.extensions_for(TARGET, extension_policy=policy)
        schema = Schema.compile(StringIO(MULTI_RULE_XSD), extensions=ext_for_compile)
        assert not schema.report.has_errors, schema.report.issues
        doc = schema.parse(StringIO('<root><rect width="-5"/><circle r="-2"/></root>'))
        # Rect matches direct RectType rule AND view occurrence rule, runs once per occurrence.
        rule_issues = [
            i
            for i in doc.validation.report.issues
            if i.details
            and i.details.get("rule") == "negative-dimensions"
            and i.details.get("status") == "finding"
        ]
        assert len(rule_issues) == 2, [i.message for i in doc.validation.report.issues]
        assert doc.validation.rules_valid is False
        assert doc.validation.required_incomplete is False
        assert doc.validation.status == "complete"

    # Receiver-specific exclusion excludes only that receiver's variants in policy/inventory.
    excluded = catalog.extension_selection(
        TARGET, extension_policy=ExtensionPolicy(exclude=("rule:view:negative-dimensions",))
    )
    assert all(
        rule.selector is None or rule.selector.receiver != "view"
        for rule in excluded.inventory.rules
    )
    excluded_ext = catalog.extensions_for(
        TARGET, extension_policy=ExtensionPolicy(exclude=("rule:view:negative-dimensions",))
    )
    xschema = Schema.compile(StringIO(MULTI_RULE_XSD), extensions=excluded_ext)
    xdoc = xschema.parse(StringIO('<root><rect width="-5"/></root>'))
    assert xdoc.validation.rules_valid is False
    assert xdoc.validation.violation_count == 1

    # Including a view-specific rule cannot be combined with excluding that required variant.
    with pytest.raises((ValueError, CatalogDefinitionError), match="excluded"):
        catalog.extensions_for(
            TARGET,
            extension_policy=ExtensionPolicy(
                rule_ids=("rule:view:negative-dimensions",),
                exclude=(f"{KEY}#rule:view:negative-dimensions",),
            ),
        )


def test_multi_selector_rule_required_completeness_and_cross_collection_ambiguity():
    from pyxsd import ExtensionValidationIncompleteError, Schema

    ext, _ = _multi_rule_builder()
    payload = {
        "collections": [
            collection_entry(name="svg", inventory=tomllib.loads(ext.describe().to_manifest()))
        ],
    }
    base = local(payload)
    from pyxsd.catalog import ExtensionGrant

    catalog = local(payload, extension_grants=(ExtensionGrant(base, KEY, factory=lambda: ext),))
    policy = ExtensionPolicy(extension_validation="enforce", rule_ids=("negative-dimensions",))
    compiled_ext = catalog.extensions_for(TARGET, extension_policy=policy)
    schema = Schema.compile(StringIO(MULTI_RULE_XSD), extensions=compiled_ext)

    # One matching variant occurrence satisfies the required rule identity (no incomplete gate).
    only_circle = schema.parse(StringIO('<root><circle r="2"/></root>'))
    assert only_circle.validation.required_incomplete is False
    assert only_circle.validation.complete
    assert only_circle.validation.rules_valid is True
    assert only_circle.validation.effective_valid is True
    only_circle.validation.require_valid()

    # No occurrence of any variant makes the required rule incomplete and blocks the gate.
    no_shapes = schema.parse(StringIO("<root/>"))
    assert no_shapes.validation.required_incomplete is True
    assert no_shapes.validation.effective_valid is None
    with pytest.raises(ExtensionValidationIncompleteError):
        no_shapes.validation.require_valid()

    # Excluding every variant of a required rule fails cleanly rather than silently dropping it.
    with pytest.raises((ValueError, CatalogDefinitionError)):
        Schema.compile(
            StringIO(MULTI_RULE_XSD),
            extensions=catalog.extensions_for(TARGET),
            extension_policy=ExtensionPolicy(
                rule_ids=("negative-dimensions",), exclude=("negative-dimensions",)
            ),
        )

    # Bare rule ID across two distinct collections with that rule stays ambiguous.
    other_ext, _ = _multi_rule_builder(origin="demo:other")
    two_payload = {
        "collections": [
            collection_entry(name="svg", inventory=tomllib.loads(ext.describe().to_manifest())),
            collection_entry(
                name="other", inventory=tomllib.loads(other_ext.describe().to_manifest())
            ),
        ]
    }
    two_base = local(two_payload)
    two_cat = local(
        two_payload,
        extension_grants=(
            ExtensionGrant(two_base, KEY, factory=lambda: ext),
            ExtensionGrant(two_base, "demo:other@1", factory=lambda: other_ext),
        ),
    )
    with pytest.raises(CatalogDefinitionError, match="ambiguous rule"):
        two_cat.extensions_for(
            TARGET, extension_policy=ExtensionPolicy(rule_ids=("negative-dimensions",))
        )


def test_multi_selector_rule_distinct_functions_still_rejected():
    ext = Extensions()

    @validation_rule("dup-rule", requires="lexical")
    def one(self):
        return ()

    @validation_rule("dup-rule", requires="lexical")
    def two(self):
        return ()

    class M1:
        __slots__ = ()
        _check = one

    class M2:
        __slots__ = ()
        _check = two

    ext.for_type("RectType", mixin=M1)
    ext.for_type("CircleType", mixin=M2)
    with pytest.raises(ValueError, match="duplicate validation rule"):
        ext.snapshot("xsd")
    with pytest.raises(ValueError, match="duplicate validation rule"):
        ext.describe()
