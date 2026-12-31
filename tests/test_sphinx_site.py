"""Rendered documentation contracts; install the docs group to run these tests."""

import logging
import os
import re
import runpy
import subprocess
import sys
from html import unescape
from pathlib import Path
from urllib.parse import urljoin

import pytest

pytest.importorskip("sphinx")

from sphinx.util.inventory import InventoryFile

ROOT = Path(__file__).resolve().parents[1]


def build_fixture_site(tmp_path, *, extra_conf="", body=""):
    """Build an offline fixture with this project's copy/reference settings."""
    conf = runpy.run_path(str(ROOT / "docs/conf.py"))
    names = [
        name for name in conf if name.startswith(("copybutton_", "llms_txt_")) or name == "nitpicky"
    ]
    extensions = ["myst_parser"]
    if "sphinx_copybutton" in conf["extensions"]:
        extensions.append("sphinx_copybutton")
    if "sphinx_llms_txt" in conf["extensions"]:
        extensions.append("sphinx_llms_txt")
    (tmp_path / "conf.py").write_text(
        f"extensions = {extensions!r}\nmaster_doc = 'index'\n"
        "project = 'pyxsd'\nhtml_baseurl = 'https://pyxsd.knorby.com/'\n"
        + "".join(f"{name} = {conf[name]!r}\n" for name in names)
        + extra_conf,
        encoding="utf-8",
    )
    (tmp_path / "index.md").write_text(body, encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "sphinx",
            "-W",
            "--keep-going",
            "-b",
            "html",
            str(tmp_path),
            str(tmp_path / "_build"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


@pytest.fixture(scope="session")
def build(tmp_path_factory):
    path = tmp_path_factory.mktemp("sphinx-copy")
    result = build_fixture_site(
        path,
        body="""# Copy examples

```python
if True:
    print("hello")
```

```console
$ uv run pytest \\
  tests/test_docs_examples.py
```

```xml
<note>hello</note>
```

```{code-block} text
:class: no-copy

expected output only
```
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return path / "_build"


@pytest.fixture(scope="session")
def docs_build():
    path = os.environ.get("PYXSD_DOCS_BUILD")
    if not path:
        pytest.skip("set PYXSD_DOCS_BUILD to a freshly built HTML directory")
    result = Path(path).resolve()
    assert (result / "index.html").is_file()
    return result


def test_copy_buttons_attached_to_runnable_blocks_only(build):
    html = (build / "index.html").read_text(encoding="utf-8")
    assert "_static/copybutton.js" in html
    script = (build / "_static/copybutton.js").read_text(encoding="utf-8")
    assert "div:not(.no-copy) > div.highlight > pre" in script
    assert html.count('class="highlight"') == 4


def test_console_prompts_marked_for_stripping(build):
    html = (build / "index.html").read_text(encoding="utf-8")
    assert '<span class="gp">$ </span>' in html
    script = (build / "_static/copybutton.js").read_text(encoding="utf-8")
    assert "true, false, true, true" in script  # regexp, all lines, strip, keep blanks


def test_prompt_regex_preserves_command_group():
    conf = runpy.run_path(str(ROOT / "docs/conf.py"))
    # The extension wraps this regex in (prompt)(command) and copies group 2.
    pattern = re.compile("^(" + conf["copybutton_prompt_text"] + ")(.*)")
    for text, expected in (
        ("$ uv run pytest \\", "uv run pytest \\"),
        (">>> if True:", "if True:"),
        ('...     print("hello")', '    print("hello")'),
    ):
        assert pattern.match(text).group(2) == expected


def test_no_copy_block_has_no_button(build):
    html = (build / "index.html").read_text(encoding="utf-8")
    container = html.split("no-copy", 1)[1].split("</div>", 1)[0]
    assert "expected output only" in container
    assert "copybtn" not in container


def test_real_site_copy_buttons(docs_build):
    html = (docs_build / "demo.html").read_text(encoding="utf-8")
    assert "_static/copybutton.js" in html
    container = html.split("no-copy", 1)[1].split("</div>", 1)[0]
    assert "color: 2" in container
    assert "copybtn" not in container


def test_nitpicky_build_fails_on_unknown_target(tmp_path):
    result = build_fixture_site(tmp_path, body="See {py:func}`no_such_function`.\n")
    assert result.returncode != 0
    assert "no_such_function" in result.stdout + result.stderr


def test_known_target_resolves(tmp_path):
    result = build_fixture_site(
        tmp_path,
        body="""# API

```{py:function} documented_function()
A documented function.
```

See {py:func}`documented_function`.
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_conf_has_no_regex_suppression():
    conf = runpy.run_path(str(ROOT / "docs/conf.py"))
    assert conf.get("nitpicky") is True
    assert not conf.get("nitpick_ignore_regex")


@pytest.mark.parametrize(
    ("subtype", "message", "visible"),
    [
        (
            "python_import_resolution",
            "Cannot resolve cyclic import: pyxsd.identity, pyxsd.schema_base, "
            "pyxsd.element_representatives.attribute, "
            "pyxsd.element_representatives.element_representative, "
            "pyxsd.element_representatives.attribute",
            False,
        ),
        (
            "python_import_resolution",
            "Cannot resolve cyclic import: pyxsd.batch, "
            "pyxsd.element_representatives.element_representative, pyxsd.batch",
            True,
        ),
        (
            "python_import_resolution",
            "Cannot resolve cyclic import: "
            "pyxsd.element_representatives.element_representative, x, y, x",
            True,
        ),
        ("python_import_resolution", "Cannot resolve import of unknown module x", True),
        ("other", "Other AutoAPI warning", True),
    ],
)
def test_autoapi_filters_only_internal_registry_cycles(subtype, message, visible):
    conf = runpy.run_path(str(ROOT / "docs/conf.py"))
    record = logging.makeLogRecord({"msg": message, "subtype": subtype})
    assert conf["StaticImportFilter"]().filter(record) is visible


_AUTOSUMMARY_TABLE = re.compile(r'<table[^>]*class="[^"]*autosummary[^"]*".*?</table>', re.S)
_LOCAL_ANCHOR_HREF = re.compile(r'href="#([^"]+)"')


def _autosummary_local_anchors(html: str) -> set[str]:
    """Return every same-page anchor an autosummary table links to."""
    tables = _AUTOSUMMARY_TABLE.findall(html)
    assert tables, "api.html must contain at least one autosummary table"
    return {unescape(anchor) for table in tables for anchor in _LOCAL_ANCHOR_HREF.findall(table)}


def _assert_autosummary_anchors_resolve(html: str) -> set[str]:
    """Assert every autosummary local anchor has exactly one target id."""
    anchors = _autosummary_local_anchors(html)
    assert anchors, "autosummary tables must link to at least one local anchor"
    for anchor in sorted(anchors):
        assert html.count(f'id="{anchor}"') == 1, anchor
    return anchors


def test_api_summary_links_resolve_to_unique_anchors(docs_build):
    html = (docs_build / "api.html").read_text(encoding="utf-8")
    anchors = _assert_autosummary_anchors_resolve(html)
    tables = _AUTOSUMMARY_TABLE.findall(html)
    for cls, methods in (
        ("pyxsd.schema.Schema", ["compile", "parse", "iter_parse", "stub", "require_valid"]),
        (
            "pyxsd.document.Document",
            [
                "find",
                "findall",
                "xpath",
                "to_dict",
                "to_json",
                "to_string",
                "transform",
                "revalidate",
                "write",
                "require_valid",
            ],
        ),
    ):
        for name in methods:
            anchor = f"{cls}.{name}"
            assert anchor in anchors
            assert html.count(f'id="{anchor}"') == 1, anchor
            assert f'href="#{anchor}"' in "".join(tables), anchor
    # The third, Schematron autosummary table contributes its own local
    # anchor, so the generalized walk covers every table regardless of count.
    assert "pyxsd.schematron.schematron_error_to_svrl" in anchors


def test_autosummary_anchor_walk_does_not_depend_on_the_table_count() -> None:
    html = "".join(
        f'<table class="autosummary"><tr><td><a href="#extra{i}">x</a></td></tr></table>'
        for i in range(3)
    ) + "".join(f'<span id="extra{i}"></span>' for i in range(3))

    assert _assert_autosummary_anchors_resolve(html) == {"extra0", "extra1", "extra2"}


def test_autosummary_anchor_walk_rejects_duplicate_and_missing_targets() -> None:
    one_table = '<table class="autosummary"><tr><td><a href="#dup">x</a></td></tr></table>'

    with pytest.raises(AssertionError):
        _assert_autosummary_anchors_resolve(
            one_table + '<span id="dup"></span><span id="dup"></span>'
        )
    with pytest.raises(AssertionError):
        _assert_autosummary_anchors_resolve(one_table)


def test_generated_python_api(docs_build):
    for page in ("index.html", "api.html"):
        html = (docs_build / page).read_text(encoding="utf-8")
        assert 'href="autoapi/pyxsd/index.html"' in html

    for module, symbols in (
        ("pyxsd", ("parse", "Schema", "Schema.parse")),
        ("pyxsd.relaxng", ("compile", "RelaxNGSchema.compile")),
        ("pyxsd.schemaless", ("from_json",)),
        (
            "pyxsd.xlink",
            ("attributes", "LinkAttributes.is_simple", "LocalIndex.resolve", "analyze_expansions"),
        ),
        ("pyxsd.css", ("SelectorError", "inspect_declarations", "inspect_stylesheet")),
        ("pyxsd.xslt", ("XsltProcessor",)),
        ("pyxsd.skills", ("list_skills", "export_skill")),
        ("pyxsd.relaxng.datatypes", ("Datatype", "DatatypeLibraryRegistry")),
        ("pyxsd.relaxng.comparison", ("compare_relaxng_structure",)),
        ("pyxsd.relaxng.introspection", ("describe_schema",)),
        ("pyxsd.integrations.pydantic", ("models", "ModelSet")),
        ("pyxsd.integrations.arrow", ("records", "RecordProjection")),
        ("pyxsd.integrations.projection", ("FieldSource",)),
        ("pyxsd.integrations.dataset", ("DatasetResult", "DatasetExportError")),
    ):
        page = docs_build / "autoapi" / module.replace(".", "/") / "index.html"
        html = page.read_text(encoding="utf-8")
        for symbol in symbols:
            assert f'id="{module}.{symbol}"' in html

    assert not (docs_build / "autoapi/pyxsd/xslt/compiler/index.html").exists()
    assert not (docs_build / "autoapi/pyxsd/_lexical/index.html").exists()
    assert not (docs_build / "autoapi/pyxsd/xlink/_analysis/index.html").exists()
    assert not (docs_build / "autoapi/pyxsd/css/_selectors/index.html").exists()
    assert not (docs_build / "autoapi/pyxsd/data_conversion/index.html").exists()

    with (docs_build / "objects.inv").open("rb") as stream:
        inventory = InventoryFile.load(stream, "", urljoin)
    functions = inventory["py:function"]
    assert functions["pyxsd.schemaless.from_json"].uri == "api.html#pyxsd.schemaless.from_json"
    assert inventory["py:method"]["pyxsd.relaxng.RelaxNGSchema.compile"].uri == (
        "autoapi/pyxsd/relaxng/index.html#pyxsd.relaxng.RelaxNGSchema.compile"
    )
    modules = inventory["py:module"]
    assert modules["pyxsd.introspection"].uri == "api.html#module-pyxsd.introspection"


def test_existing_api_page_has_contents(docs_build):
    html = (docs_build / "api.html").read_text(encoding="utf-8")
    contents = re.search(r'<nav[^>]+class="[^"]*\bcontents\b[^"]*"[^>]*>.*?</nav>', html, re.S)
    assert contents is not None
    for target in (
        "schema-and-documents",
        "relax-ng",
        "schemaless-xml-native-json-and-native-toml",
        "transforms",
    ):
        assert f'href="#{target}"' in contents[0]
        assert f'id="{target}"' in html


def test_real_site_channel_banner(docs_build):
    from pyxsd import __version__

    for path in docs_build.rglob("*.html"):
        html = path.read_text(encoding="utf-8")
        banners = re.findall(r'<p class="docs-channel">(.*?)</p>', html, re.S)
        assert len(banners) == 1, path
        text = " ".join(unescape(re.sub(r"<[^>]*>", "", banners[0])).split())
        assert f"Development documentation (develop) · package {__version__}" in text, path
        target = (
            "#release-specific-sources"
            if path == docs_build / "index.html"
            else "index.html#release-specific-sources"
        )
        assert f'{target}"' in banners[0], path
        assert "_static/docs.css" in html, path


def test_llms_files_generated_from_myst(build):
    summary_path = build / "llms.txt"
    full_path = build / "llms-full.txt"
    assert summary_path.is_file()
    assert full_path.is_file()
    summary = summary_path.read_text(encoding="utf-8")
    assert summary.startswith("# pyxsd\n")
    assert "## Docs" in summary
    assert "[Copy examples](https://pyxsd.knorby.com/_sources/index.md.txt)" in summary
    full = full_path.read_text(encoding="utf-8")
    assert "Copy examples" in full
    assert 'print("hello")' in full


def test_real_site_llms_files_and_links(docs_build):
    summary = (docs_build / "llms.txt").read_text(encoding="utf-8")
    assert summary.startswith("# pyxsd\n")
    assert "[Quickstart](https://pyxsd.knorby.com/_sources/quickstart.md.txt)" in summary
    assert "[API reference](https://pyxsd.knorby.com/_sources/api.md.txt)" in summary
    for target in re.findall(r"\]\((https://pyxsd\.knorby\.com/[^)]+)\)", summary):
        relative = target.removeprefix("https://pyxsd.knorby.com/")
        assert (docs_build / relative).is_file(), target
    full = (docs_build / "llms-full.txt").read_text(encoding="utf-8")
    assert "# Quickstart" in full
    assert "# API reference" in full


def test_channel_configuration_is_explicit():
    conf = runpy.run_path(str(ROOT / "docs/conf.py"))
    assert conf.get("html_context", {}).get("docs_channel") == "develop"


def test_diagnostic_reference_prefers_the_using_family():
    conf = runpy.run_path(str(ROOT / "docs/conf.py"))
    prefer = conf["preferred_diagnostic_family"]
    assert prefer("pyxsd.pipeline.native", "ValidationReport") == "pyxsd.pipeline.adapters"
    assert prefer("pyxsd.pipeline", "ValidationIssue") == "pyxsd.pipeline.adapters"
    assert prefer("pyxsd.batch", "ValidationIssue") == "pyxsd.validation"
    assert prefer(None, "ValidationReport") == "pyxsd.validation"
    assert prefer("pyxsd.pipeline.native", "Pipeline") is None
