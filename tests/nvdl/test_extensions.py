"""The opt-in NVDL extension grammar and its full-to-simple IR."""

from dataclasses import FrozenInstanceError
from io import StringIO

import pytest

from pyxsd import nvdl
from pyxsd.catalog.ids import CatalogRef
from pyxsd.nvdl.parser import parse_script
from pyxsd.nvdl.simplify import simplify_script

NVDL = "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0"
EXTENSION = "urn:pyxsd:nvdl:extensions:1"
LEGACY = "https://pyxsd.invalid/nvdl/extension/1.0"
REF = "catalog:demo/transform/render@1"
BIND = '<pyx:bind name="typed" adapter="auto"/>'


def script(rules, *, namespace=EXTENSION, attrs=""):
    return StringIO(f'<rules xmlns="{NVDL}" xmlns:pyx="{namespace}" {attrs}>{rules}</rules>')


@pytest.mark.parametrize("namespace", [EXTENSION, LEGACY])
@pytest.mark.parametrize("read", [parse_script, nvdl.compile])
def test_strict_mode_rejects_reserved_extension_namespaces(namespace, read):
    with pytest.raises(nvdl.NvdlScriptError) as caught:
        read(script(f"<anyNamespace><allow>{BIND}</allow></anyNamespace>", namespace=namespace))
    assert caught.value.code == "nvdl-extension-disabled"
    assert caught.value.location.path[-1].name == f"{{{namespace}}}bind"


def test_zero_flags_leave_extensions_disabled():
    with pytest.raises(nvdl.NvdlScriptError) as caught:
        parse_script(
            script(f"<anyNamespace><allow>{BIND}</allow></anyNamespace>"),
            extensions=nvdl.NvdlExtensions(0),
        )
    assert caught.value.code == "nvdl-extension-disabled"


@pytest.mark.parametrize(
    ("attribute", "required"),
    [
        ("", True),
        ('require-valid="true"', True),
        ('require-valid="1"', True),
        ('require-valid="false"', False),
        ('require-valid="0"', False),
    ],
)
def test_typed_extensions_survive_lowering_and_match_splitting(attribute, required):
    from pyxsd.nvdl.extensions import ExtensionBinding, ExtensionTransform

    source = script(
        '<anyNamespace match="elements attributes"><allow>'
        f'{BIND}<pyx:transform name="résultat" ref="{REF}" {attribute}/>'
        "</allow></anyNamespace>"
    )
    full = parse_script(source, extensions=nvdl.NvdlExtensions.BIND_TRANSFORM)
    action = full.rules[0].actions[0]
    binding, transform = action.extensions
    assert isinstance(binding, ExtensionBinding)
    assert isinstance(transform, ExtensionTransform)
    assert (binding.name, binding.adapter) == ("typed", "auto")
    assert (transform.name, transform.ref, transform.require_valid) == (
        "résultat",
        CatalogRef.parse(REF),
        required,
    )
    assert not action.annotations.elements
    with pytest.raises(FrozenInstanceError):
        transform.name = "changed"

    rules = simplify_script(full).modes["#implicit"].rules
    assert [rule.match for rule in rules] == ["elements", "attributes"]
    for rule in rules:
        assert [(a.kind, a.extensions) for a in rule.actions] == [
            ("validate", (binding, transform)),
        ]


@pytest.mark.parametrize(
    ("content", "code", "attribute"),
    [
        ('<pyx:import name="x"/>', "unknown-element", None),
        ('<pyx:validate name="x"/>', "unknown-element", None),
        ('<pyx:sink name="x"/>', "unknown-element", None),
        ('<pyx:bind name="x" adapter="auto" command="echo hi"/>', "unknown-attribute", "command"),
        (
            '<pyx:bind name="x" adapter="auto" xml:base="http://example.test"/>',
            "unknown-attribute",
            "{http://www.w3.org/XML/1998/namespace}base",
        ),
        ('<pyx:bind name="x" adapter="os.system"/>', "invalid-adapter", "adapter"),
        ('<pyx:bind name="x"/>', "invalid-adapter", "adapter"),
        ('<pyx:bind adapter="auto"/>', "invalid-name", "name"),
        ('<pyx:bind name="" adapter="auto"/>', "invalid-name", "name"),
        ('<pyx:bind name="   " adapter="auto"/>', "invalid-name", "name"),
        ('<pyx:bind name="two:parts" adapter="auto"/>', "invalid-name", "name"),
        ('<pyx:bind name="dir/out.xml" adapter="auto"/>', "invalid-name", "name"),
        (f'{BIND}<pyx:transform name="typed" ref="{REF}"/>', "duplicate-name", "name"),
        (f"{BIND}{BIND}", "duplicate-name", "name"),
        ('<pyx:transform name="x"/>', "missing-ref", "ref"),
        ('<pyx:transform name="x" ref=""/>', "invalid-ref", "ref"),
        ('<pyx:transform name="x" ref="catalog:demo/schema/schema@1"/>', "invalid-ref", "ref"),
        ('<pyx:transform name="x" ref="transform/render@1"/>', "invalid-ref", "ref"),
        ('<pyx:transform name="x" ref="https://example.test/style.xsl"/>', "invalid-ref", "ref"),
        ('<pyx:transform name="x" ref="file:///style.xsl"/>', "invalid-ref", "ref"),
        ('<pyx:transform name="x" ref="../style.xsl"/>', "invalid-ref", "ref"),
        ('<pyx:transform name="x" ref="echo hi"/>', "invalid-ref", "ref"),
        (f'<pyx:transform name="x" ref=" {REF}"/>', "invalid-ref", "ref"),
        (
            f'<pyx:transform name="x" ref="{REF}" output="result.xml"/>',
            "unknown-attribute",
            "output",
        ),
        (
            f'<pyx:transform name="x" ref="{REF}" require-valid="yes"/>',
            "invalid-require-valid",
            "require-valid",
        ),
        ('<pyx:bind name="x" adapter="auto">print(1)</pyx:bind>', "invalid-content", None),
        (f'<pyx:transform name="x" ref="{REF}">{BIND}</pyx:transform>', "invalid-content", None),
        (
            '<pyx:bind name="x" adapter="auto"><f:foreign xmlns:f="urn:f"/></pyx:bind>',
            "invalid-content",
            None,
        ),
    ],
)
def test_extension_rejects_non_declarative_or_malformed_content(content, code, attribute):
    with pytest.raises(nvdl.NvdlScriptError) as caught:
        parse_script(
            script(
                f"<anyNamespace><validate schema='candidate.xsd'>{content}</validate></anyNamespace>"
            ),
            extensions=nvdl.NvdlExtensions.BIND_TRANSFORM,
        )
    assert caught.value.code == f"nvdl-extension-{code}"
    location = caught.value.location
    assert location.path[-2].name == f"{{{NVDL}}}validate"
    assert location.path[-1].name.startswith(f"{{{EXTENSION}}}")
    assert location.attribute == attribute


@pytest.mark.parametrize(
    ("rules", "attrs", "name", "attribute"),
    [
        (BIND, "", f"{{{EXTENSION}}}bind", None),
        (f"<anyNamespace>{BIND}<allow/></anyNamespace>", "", f"{{{EXTENSION}}}bind", None),
        (f'<mode name="m">{BIND}</mode>', 'startMode="m"', f"{{{EXTENSION}}}bind", None),
        (f'<trigger ns="urn:t" nameList="t">{BIND}</trigger>', "", f"{{{EXTENSION}}}bind", None),
        (
            f'<anyNamespace><allow><context path="r">{BIND}</context></allow></anyNamespace>',
            "",
            f"{{{EXTENSION}}}bind",
            None,
        ),
        (
            f"<anyNamespace><allow><message>{BIND}</message></allow></anyNamespace>",
            "",
            f"{{{EXTENSION}}}bind",
            None,
        ),
        (
            f'<anyNamespace><validate><option name="urn:option">{BIND}</option></validate></anyNamespace>',
            "",
            f"{{{EXTENSION}}}bind",
            None,
        ),
        (
            f"<anyNamespace><validate><schema>{BIND}</schema></validate></anyNamespace>",
            "",
            f"{{{EXTENSION}}}bind",
            None,
        ),
        (
            f'<anyNamespace><allow><f:wrap xmlns:f="urn:f">{BIND}</f:wrap></allow></anyNamespace>',
            "",
            f"{{{EXTENSION}}}bind",
            None,
        ),
        (
            "<anyNamespace><allow><f:wrap xmlns:f='urn:f' pyx:name='x'/></allow></anyNamespace>",
            "",
            "{urn:f}wrap",
            f"{{{EXTENSION}}}name",
        ),
        (
            "<anyNamespace><allow/></anyNamespace>",
            'pyx:name="x"',
            f"{{{NVDL}}}rules",
            f"{{{EXTENSION}}}name",
        ),
        (
            "<anyNamespace><allow><message pyx:name='x'/></allow></anyNamespace>",
            "",
            f"{{{NVDL}}}message",
            f"{{{EXTENSION}}}name",
        ),
    ],
)
def test_extension_outside_an_action_has_a_located_error(rules, attrs, name, attribute):
    with pytest.raises(nvdl.NvdlScriptError) as caught:
        parse_script(script(rules, attrs=attrs), extensions=nvdl.NvdlExtensions.BIND_TRANSFORM)
    assert caught.value.code == "nvdl-extension-placement"
    assert caught.value.location.path[-1].name == name
    assert caught.value.location.attribute == attribute


def test_extension_root_is_not_an_action():
    with pytest.raises(nvdl.NvdlScriptError) as caught:
        parse_script(
            StringIO(f'<pyx:bind xmlns:pyx="{EXTENSION}" name="x" adapter="auto"/>'),
            extensions=nvdl.NvdlExtensions.BIND_TRANSFORM,
        )
    assert caught.value.code == "nvdl-extension-placement"
    assert caught.value.location.path[-1].name == f"{{{EXTENSION}}}bind"


def test_legacy_namespace_does_not_enable_post_actions():
    with pytest.raises(nvdl.NvdlScriptError) as caught:
        parse_script(
            script(f"<anyNamespace><allow>{BIND}</allow></anyNamespace>", namespace=LEGACY),
            extensions=nvdl.NvdlExtensions.BIND_TRANSFORM,
        )
    assert caught.value.code == "nvdl-extension-disabled"


def test_cancel_can_carry_an_extension_without_creating_an_action():
    full = parse_script(
        script(f"<anyNamespace><cancelNestedActions>{BIND}</cancelNestedActions></anyNamespace>"),
        extensions=nvdl.NvdlExtensions.BIND_TRANSFORM,
    )
    assert full.rules[0].actions[0].extensions[0].name == "typed"
    simple = simplify_script(full)
    assert all(not a.extensions for r in simple.modes["#implicit"].rules for a in r.actions)
