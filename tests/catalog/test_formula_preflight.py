"""Setup reports use the selected formula's declarations and local evidence."""

import ctypes.util
import importlib.metadata
import importlib.util
import os
import shutil
import subprocess
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace

import pytest
from tests.catalog.test_formula_records import (
    BAR_DATA,
    BASE,
    DIRECT,
    DIRECT_CLI,
    FIXTURES,
    FORMULA,
    PROFILE,
    PROVIDER,
    ref,
)
from tests.test_remote_policy import _no_real_network as _no_real_network

import pyxsd.catalog as api
from pyxsd.catalog import (
    Catalog,
    CatalogLock,
    CatalogResourcePolicy,
    CatalogSettings,
    FetchMode,
    FileCatalogSource,
    ProviderProbeError,
    ResourceCache,
    VerifiedResourceStore,
)
from pyxsd.pipeline import Remediation
from pyxsd.providers import ProviderProbe, ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.resource_policy import ResourceData, ResourcePolicyError

EXTRA = """
[requirements.distribution]
revision = "1"
layer = "python"
kind = "distribution"
requires = { distribution = "Demo_Tools", version = "~=2.1" }
setup = { summary = "Use the worker's Python environment.", extra = "render", package = "demo-tools", uvx = "uvx demo-tools" }

[requirements.runner]
revision = "1"
layer = "python"
kind = "runner"
requires = { distribution = "demo-tools", extra = "runner", module = "preflight_demo.worker", protocol = "stdio/1" }
setup = { summary = "Set up the runner." }

[requirements.library]
revision = "1"
layer = "non-python"
kind = "native-library"
requires = { library = "demo-native" }
setup = { summary = "Install the library.", channels = { brew = "brew install demo", apt = "apt install demo", manual = "https://example.invalid/demo" } }

[requirements.service]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "DEMO_URL" }
setup = { summary = "Set up the local configuration." }

[requirements.chain]
revision = "1"
layer = "non-python"
kind = "executable"
requires = { executable = "demo-chain" }
setup = { summary = "Install the second executable." }

[implementations.alternative]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["transform/bar-to-foo-direct@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [{ transport = "runner", requirements = ["requirement/runner@1",
  "requirement/library@1", "requirement/service@1"] }]
"""

ALTERNATIVE = ref("implementation", "alternative")


def _write_catalog(tmp_path, text):
    for filename in ("bar.xsd", "bar-to-foo.xsl"):
        shutil.copyfile(FIXTURES / filename, tmp_path / filename)
    path = tmp_path / "preflight.toml"
    path.write_text(text, encoding="utf-8")
    return Catalog.load([FileCatalogSource(path)])


@pytest.fixture
def catalog_text():
    return (
        BASE.replace(
            '"requirement/direct-python@1"]',
            '"requirement/direct-python@1", "requirement/distribution@1"]',
        ).replace(
            '"requirement/direct-cli@1"]', '"requirement/direct-cli@1", "requirement/chain@1"]'
        )
        + EXTRA
    )


@pytest.fixture
def store(tmp_path):
    return VerifiedResourceStore(ResourceCache(tmp_path / "cache"))


def _forbidden(*args, **kwargs):
    pytest.fail("unexpected preflight side effect")


def _candidate(report, name):
    identity = ref("requirement", name)
    return next(item for item in report.candidates if item.requirement_id == identity)


def _modes(report):
    return {(mode.implementation_id, mode.transport): mode.state for mode in report.modes}


def _providers(catalog, callback, *, supports=None):
    registry = ProviderRegistry(catalog=catalog, entry_points=lambda: ())
    support = supports or (lambda transport, policy: True)

    class Adapter:
        probe = staticmethod(callback)
        supports_transport = staticmethod(support)
        transform = staticmethod(_forbidden)

    registry.register(catalog.resolve(PROVIDER), Adapter)
    return registry


def _available(context):
    return ProviderProbe(
        context.provider_id,
        True,
        frozenset({"render", "convert"}),
        "Demo runtime",
        "2.1",
        {"runtime": "test runtime"},
        None,
    )


def test_describe_is_declaration_only(tmp_path, store, catalog_text, monkeypatch):
    catalog = _write_catalog(tmp_path, catalog_text)
    with monkeypatch.context() as patch:
        for module, name in (
            (ProviderRegistry, "probe"),
            (importlib.metadata, "version"),
            (importlib.util, "find_spec"),
            (shutil, "which"),
            (subprocess, "run"),
            (ctypes.util, "find_library"),
            (VerifiedResourceStore, "read_local"),
            (VerifiedResourceStore, "cached"),
            (CatalogResourcePolicy, "read"),
        ):
            patch.setattr(module, name, _forbidden)
        report = api.FormulaPreflight(
            catalog,
            store,
            policy=CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store),
            providers=ProviderRegistry(catalog=catalog, entry_points=_forbidden),
            platform="darwin",
        ).describe(FORMULA)
    assert (report.formula, report.profile, report.platform) == (FORMULA, PROFILE, "darwin")
    assert len(report.candidates) == 8
    assert all(item.state == "declared" and item.evidence is None for item in report.candidates)
    assert report.candidates[0].requirement_id == BAR_DATA
    assert (report.candidates[0].implementation_id, report.candidates[0].transport) == (None, None)
    assert report.providers == (api.SetupProvider(PROVIDER, "declared", None, ()),)
    assert list(_modes(report).items()) == [
        ((ALTERNATIVE, "runner"), "declared"),
        ((DIRECT, "cli"), "declared"),
        ((DIRECT, "in-process"), "declared"),
    ]
    assert [instruction.channel for instruction in _candidate(report, "library").instructions] == [
        None,
        "brew",
        "manual",
    ]
    assert _candidate(report, "library").instructions[-1] == api.SetupInstruction(
        "manual", "Download from https://example.invalid/demo", "https://example.invalid/demo"
    )
    assert [item.command for item in _candidate(report, "distribution").instructions] == [
        "Use the worker's Python environment.",
        "uvx demo-tools",
        'pip install "demo-tools[render]"',
    ]


def test_data_checks_bytes_even_with_a_lock(tmp_path, store, catalog_text):
    catalog = _write_catalog(tmp_path, catalog_text)
    lock = CatalogLock.create(catalog, FORMULA)
    (tmp_path / "formula.lock.json").write_text(lock.to_json(), encoding="utf-8")
    path = tmp_path / "bar.xsd"
    path.unlink()
    assert not lock.verify(catalog)
    preflight = api.FormulaPreflight(catalog, store)
    candidate = _candidate(preflight.check(FORMULA, transport="cli"), "bar-data")
    assert (candidate.state, candidate.instructions[-1].command) == (
        "missing",
        f"pyxsd catalog fetch {ref('resource', 'bar-xsd')}",
    )
    path.write_bytes(b"corrupt")
    candidate = _candidate(preflight.check(FORMULA, transport="cli"), "bar-data")
    assert candidate.state == "incompatible"
    assert "SHA-256" in candidate.evidence


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(None, "unverified"), (FetchMode.ON_DEMAND, "unverified"), (FetchMode.OFFLINE, "missing")],
)
def test_remote_resource_requires_authorized_offline_cache(
    tmp_path, store, catalog_text, monkeypatch, mode, expected
):
    catalog = _write_catalog(
        tmp_path,
        catalog_text.replace('path = "bar.xsd"', 'url = "https://example.invalid/bar.xsd"'),
    )
    policy = (
        None
        if mode is None
        else CatalogResourcePolicy(catalog, RemoteResourcePolicy(), store=store, fetch_mode=mode)
    )
    if mode is not FetchMode.OFFLINE:
        monkeypatch.setattr(CatalogResourcePolicy, "read", _forbidden)
    report = api.FormulaPreflight(catalog, store, policy=policy).check(FORMULA, transport="cli")
    assert _candidate(report, "bar-data").state == expected
    if expected == "unverified":
        assert "never fetches" in _candidate(report, "bar-data").evidence


@pytest.mark.parametrize("evidence", ["valid", "corrupt", "denied", "no-authorization"])
def test_offline_cache_evidence_is_verified_and_authorized(
    tmp_path, store, catalog_text, monkeypatch, evidence
):
    url = "https://example.invalid/bar.xsd"
    catalog = _write_catalog(tmp_path, catalog_text.replace('path = "bar.xsd"', f'url = "{url}"'))
    record = catalog.resolve(ref("resource", "bar-xsd"))
    content = (tmp_path / "bar.xsd").read_bytes()
    store.put(record, ResourceData(url, content), provenance=record.provenance)
    monkeypatch.setattr(VerifiedResourceStore, "put", _forbidden)
    monkeypatch.setattr(RemoteResourcePolicy, "_fetch_authorized", _forbidden)
    underlying = RemoteResourcePolicy()
    if evidence == "corrupt":
        store.cache._object_path(record.sha256).write_bytes(b"corrupt")
    if evidence == "denied":

        def deny(self, source, *, base, purpose):
            assert (source, base, purpose) == (url, None, "schema")
            raise ResourcePolicyError("resource denied by the offline executor")

        monkeypatch.setattr(RemoteResourcePolicy, "authorize", deny)
    if evidence == "no-authorization":
        underlying = SimpleNamespace(read=_forbidden, parse=_forbidden)
    policy = CatalogResourcePolicy(catalog, underlying, store=store)
    result = _candidate(
        api.FormulaPreflight(catalog, store, policy=policy).check(FORMULA, transport="cli"),
        "bar-data",
    )
    assert (
        result.state
        == {
            "valid": "available",
            "corrupt": "incompatible",
            "denied": "unverified",
            "no-authorization": "unverified",
        }[evidence]
    )
    if evidence == "valid":
        assert result.evidence == url


def test_bundle_checks_only_named_resources_and_profile_validation(tmp_path, store, catalog_text):
    bundle = """
[formulas.bundle-input]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bar-profile@1"
resources = { template = "resource/stylesheet@1" }
requirements = ["requirement/ignored@1"]

[requirements.ignored]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/bundle-input@1" }
setup = { summary = "Do not follow this bundle." }

[requirements.bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/bundle-input@1" }
setup = { summary = "Prepare the formula data." }

[requirements.cycle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/bar-to-foo@1" }
setup = { summary = "Self-bundle." }
"""
    text = catalog_text.replace(
        'requirements = ["requirement/bar-data@1"]',
        'requirements = ["requirement/bundle@1", "requirement/cycle@1"]',
    )
    catalog = _write_catalog(tmp_path, text + bundle)
    preflight = api.FormulaPreflight(catalog, store)
    report = preflight.check(FORMULA, transport="cli")
    assert _candidate(report, "bundle").state == "available"
    assert _candidate(report, "cycle").state == "unverified"
    assert f"{FORMULA} -> {FORMULA}" in _candidate(report, "cycle").evidence
    assert [instruction.command for instruction in _candidate(report, "bundle").instructions] == [
        "Prepare the formula data.",
        f"pyxsd catalog install {ref('formula', 'bundle-input')}",
        "pyxsd catalog import <bundle.tar.zst>",
    ]
    (tmp_path / "bar.xsd").unlink()
    (tmp_path / "bar-to-foo.xsl").write_bytes(b"corrupt")
    failed = _candidate(preflight.check(FORMULA, transport="cli"), "bundle")
    assert failed.state == "incompatible"
    assert "bar-xsd" in failed.evidence and "stylesheet" in failed.evidence


def test_bundle_candidate_reports_codec_state(tmp_path, store, catalog_text, monkeypatch):
    from types import SimpleNamespace

    from pyxsd.catalog import bundles as bundle_module

    bundle = """

[formulas.bundle-input]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
profile = "profile/bar-profile@1"
resources = { template = "resource/stylesheet@1" }

[requirements.bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/bundle-input@1" }
setup = { summary = "Prepare the formula data." }
"""
    text = catalog_text.replace(
        'requirements = ["requirement/bar-data@1"]',
        'requirements = ["requirement/bundle@1"]',
    )
    catalog = _write_catalog(tmp_path, text + bundle)
    preflight = api.FormulaPreflight(catalog, store)

    monkeypatch.setattr(
        bundle_module,
        "_load_codec",
        lambda: SimpleNamespace(zstd_version="1.6.0"),
    )
    available = _candidate(preflight.check(FORMULA, transport="cli"), "bundle")
    assert available.state == "available"
    assert "bundle codec 1.6.0" in available.evidence

    def unavailable():
        raise api.BundleCodecUnavailable(
            "Zstandard codec is not installed for Python 3.11.\n"
            'Install it with: python -m pip install "pyxsd[bundles]"\n'
            "For an offline environment, provision the wheel for backports.zstd and install:\n"
            '  python -m pip install --no-index --find-links <wheel-dir> "pyxsd[bundles]"'
        )

    monkeypatch.setattr(bundle_module, "_load_codec", unavailable)
    missing = _candidate(preflight.check(FORMULA, transport="cli"), "bundle")
    assert missing.state == "missing"
    assert 'python -m pip install "pyxsd[bundles]"' in missing.evidence
    assert "--no-index --find-links <wheel-dir>" in missing.evidence


@pytest.mark.parametrize(
    ("version", "state"),
    [
        (None, "missing"),
        ("1.9", "incompatible"),
        ("bad version", "incompatible"),
        ("2.3", "available"),
        ("", "incompatible"),
        (OSError("bad metadata"), "incompatible"),
    ],
)
def test_python_distribution_metadata(tmp_path, store, catalog_text, monkeypatch, version, state):
    catalog = _write_catalog(tmp_path, catalog_text)

    def installed(name):
        if version is None:
            raise importlib.metadata.PackageNotFoundError(name)
        if isinstance(version, OSError):
            raise version
        return version

    monkeypatch.setattr(importlib.metadata, "version", installed)
    report = api.FormulaPreflight(catalog, store).check(FORMULA, transport="in-process")
    assert _candidate(report, "distribution").state == state
    extra_state = state if not version or isinstance(version, OSError) else "available"
    assert _candidate(report, "direct-python").state == extra_state
    assert report.providers[0].evidence == "no provider registry"


def test_runner_spec_does_not_import_parent_or_runner(tmp_path, store, catalog_text, monkeypatch):
    catalog = _write_catalog(tmp_path, catalog_text)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    preflight = api.FormulaPreflight(catalog, store)
    package = tmp_path / "preflight_demo"
    package.mkdir()
    (package / "__init__.py").write_text(
        "raise AssertionError('parent imported')", encoding="utf-8"
    )
    candidate = _candidate(preflight.check(FORMULA, transport="runner"), "runner")
    assert candidate.state == "missing"
    assert "stdio/1" in candidate.evidence
    (package / "worker.py").write_text("raise AssertionError('runner imported')", encoding="utf-8")
    importlib.invalidate_caches()
    assert _candidate(preflight.check(FORMULA, transport="runner"), "runner").state == "available"


def test_runner_mode_is_blocked_when_only_in_process_provider_is_available(
    tmp_path, store, catalog_text, monkeypatch
):
    catalog = _write_catalog(tmp_path, catalog_text)
    monkeypatch.syspath_prepend(str(tmp_path))
    package = tmp_path / "preflight_demo"
    package.mkdir()
    (package / "worker.py").touch()
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libdemo.so")
    providers = _providers(
        catalog,
        _available,
        supports=lambda transport, policy: transport == "in-process",
    )
    preflight = api.FormulaPreflight(
        catalog, store, providers=providers, environment={"DEMO_URL": "configured"}
    )
    report = preflight.check(FORMULA)
    assert [item.provider_id for item in report.providers] == [PROVIDER]
    assert report.providers[0].state == "available"
    assert _modes(report)[(ALTERNATIVE, "runner")] == "blocked"
    assert _modes(report)[(DIRECT, "in-process")] == "available"
    runner = _candidate(report, "runner")
    assert runner.state == "available"
    assert runner.instructions[0].command == "Set up the runner."
    assert any(
        "runner is unavailable under the resource policy" in item.command
        for item in runner.instructions
    )
    assert _modes(preflight.check(FORMULA, transport="runner")) == {
        (ALTERNATIVE, "runner"): "blocked"
    }


def test_prepared_runner_mode_uses_configured_provider_context(
    tmp_path, store, catalog_text, monkeypatch
):
    catalog = _write_catalog(tmp_path, catalog_text)
    monkeypatch.syspath_prepend(str(tmp_path))
    package = tmp_path / "preflight_demo"
    package.mkdir()
    (package / "worker.py").touch()
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libdemo.so")
    contexts = []

    class RunnerAdapter:
        def probe(self, context):
            contexts.append(context)
            ready = context.paths.get("runner") == "ready"
            return ProviderProbe(
                context.provider_id,
                ready,
                frozenset({"render", "convert"}),
                "Runner runtime",
                None,
                {},
                None if ready else Remediation("Prepare the runner."),
            )

        def supports_transport(self, transport, policy, context=None):
            return (
                transport == "runner"
                and context is not None
                and context.paths.get("runner") == "ready"
            )

        transform = staticmethod(_forbidden)

    record = catalog.resolve(PROVIDER)
    providers = ProviderRegistry(
        catalog=catalog,
        entry_points=lambda: (),
        paths={str(record.id): {"runner": "ready"}},
    )
    providers.register(record, RunnerAdapter)
    report = api.FormulaPreflight(
        catalog, store, providers=providers, environment={"DEMO_URL": "configured"}
    ).check(FORMULA)
    assert report.providers[0].state == "available"
    assert contexts and contexts[0].paths["runner"] == "ready"
    assert _modes(report)[(ALTERNATIVE, "runner")] == "available"
    assert _modes(report)[(DIRECT, "in-process")] == "blocked"


def test_transport_check_error_is_reported_in_provider_evidence(
    tmp_path, store, catalog_text, monkeypatch
):
    catalog = _write_catalog(tmp_path, catalog_text)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")

    def broken(transport, policy):
        raise RuntimeError("broken transport check")

    preflight = api.FormulaPreflight(
        catalog,
        store,
        providers=_providers(catalog, _available, supports=broken),
    )
    report = preflight.check(FORMULA, implementation=DIRECT, transport="in-process")
    assert _modes(report) == {(DIRECT, "in-process"): "blocked"}
    provider = report.providers[0]
    assert provider.state == "available"
    assert "could not check in-process: broken transport check" in provider.evidence
    assert "in-process is unavailable under the resource policy" in provider.evidence
    assert [item.command for item in provider.instructions] == [
        f"{PROVIDER} could not check in-process: broken transport check",
        "in-process is unavailable under the resource policy for "
        f"{PROVIDER}. Configure a provider that supports this transport "
        "under the current policy.",
    ]


def test_missing_transform_capability_blocks_provider_and_mode(
    tmp_path, store, catalog_text, monkeypatch
):
    catalog = _write_catalog(
        tmp_path,
        catalog_text.replace('capabilities = ["convert", "render"]', 'capabilities = ["render"]'),
    )
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")

    def render_only(context):
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({"render"}),
            "Demo runtime",
            "2.1",
            {"runtime": "test runtime"},
            None,
        )

    preflight = api.FormulaPreflight(catalog, store, providers=_providers(catalog, render_only))
    report = preflight.check(FORMULA, implementation=DIRECT, transport="in-process")
    assert _modes(report) == {(DIRECT, "in-process"): "blocked"}
    provider = report.providers[0]
    message = f"Provider {PROVIDER} does not provide 'convert'."
    assert provider.state == "incompatible"
    assert message in provider.evidence
    assert [item.command for item in provider.instructions] == [message]
    candidate = _candidate(report, "direct-python")
    assert candidate.state == "incompatible"
    assert message in candidate.evidence
    assert message in [item.command for item in candidate.instructions]


@pytest.mark.parametrize(
    ("spec", "state"), [(None, "missing"), (ValueError("invalid module spec"), "incompatible")]
)
def test_runner_parent_spec_errors_are_diagnostic(
    tmp_path, store, catalog_text, monkeypatch, spec, state
):
    catalog = _write_catalog(tmp_path, catalog_text)

    def find(name):
        assert name == "preflight_demo"
        if isinstance(spec, ValueError):
            raise spec
        return spec

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(importlib.util, "find_spec", find)
    result = _candidate(
        api.FormulaPreflight(catalog, store).check(FORMULA, transport="runner"), "runner"
    )
    assert result.state == state and "stdio/1" in result.evidence


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("library-load-failed", "incompatible"),
        ("executable-not-found", "missing"),
        ("distribution-not-installed", "missing"),
        ("entry-point-not-installed", "missing"),
        (None, "incompatible"),
    ],
)
def test_provider_probe_evidence_and_remediation(
    tmp_path, store, catalog_text, monkeypatch, reason, expected
):
    catalog = _write_catalog(tmp_path, catalog_text)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libdemo.so")
    calls = []
    remediation = Remediation(
        "Fix the runtime.",
        configuration_keys=("DEMO_HOME",),
        documentation_links=("https://example.invalid/guide",),
        alternatives=("another provider",),
    )

    def probe(context):
        calls.append(context.provider_id)
        if reason is None:
            raise ProviderProbeError("broken probe", remediation=remediation)
        return ProviderProbe(
            context.provider_id,
            False,
            frozenset(),
            "Demo runtime",
            "2.0",
            {"reason": reason, "library": "demo-native"},
            remediation,
        )

    report = api.FormulaPreflight(catalog, store, providers=_providers(catalog, probe)).check(
        FORMULA
    )
    assert [str(identity) for identity in calls] == [PROVIDER]
    provider = report.providers[0]
    assert provider.state == expected
    assert _candidate(report, "distribution").state == expected
    assert (reason or "broken probe") in _candidate(report, "distribution").evidence
    if reason is None:
        assert "broken probe" in provider.instructions[0].command
    else:
        assert [item.command for item in provider.instructions] == [
            "Fix the runtime.",
            "Configure DEMO_HOME",
            "https://example.invalid/guide",
            "Alternative: another provider",
        ]
    assert (
        _candidate(report, "direct-python").instructions[-len(provider.instructions) :]
        == provider.instructions
    )
    if reason == "library-load-failed":
        assert "Demo runtime 2.0" in provider.evidence
        assert _candidate(report, "library").state == "incompatible"


def test_alternatives_paths_chained_programs_and_filters(
    tmp_path, store, catalog_text, monkeypatch
):
    catalog = _write_catalog(tmp_path, catalog_text)
    monkeypatch.syspath_prepend(str(tmp_path))
    package = tmp_path / "preflight_demo"
    package.mkdir()
    (package / "worker.py").touch()
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libdemo.so")
    override = str(tmp_path / "override")

    def which(name, *, path):
        assert path == os.pathsep.join(("/explicit", "/worker"))
        return "/worker/outdated" if name == "demo-direct" else None

    def run(args, *, shell, timeout, capture_output, text, check, **kwargs):
        assert (shell, timeout, capture_output, text, check) == (False, 3, True, True, False)
        assert args[1:] == ["--version"]
        return subprocess.CompletedProcess(
            args, 0, "version 2.1" if args[0] == override else "1.0", ""
        )

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(subprocess, "run", run)
    settings = CatalogSettings(provider_paths=("/explicit",))
    options = {
        "providers": _providers(catalog, _available),
        "settings": settings,
        "platform": "linux",
        "environment": {
            "PATH": os.pathsep.join(("", "/worker")),
            "DEMO_URL": "https://not-read.invalid",
        },
        "probe_timeout": 3,
    }
    report = api.FormulaPreflight(catalog, store, **options).check(FORMULA)
    assert _candidate(report, "direct-cli").state == "incompatible"
    assert _candidate(report, "chain").state == "missing"
    assert _candidate(report, "library").state == "available"
    assert [item.channel for item in _candidate(report, "library").instructions] == [
        None,
        "apt",
        "manual",
    ]
    assert _candidate(report, "service").evidence == "configured"
    assert "https://" not in _candidate(report, "service").evidence
    service_instruction = _candidate(report, "service").instructions[-1].command
    assert "DEMO_URL" in service_instruction and "no network probe" in service_instruction
    assert _modes(report) == {
        (ALTERNATIVE, "runner"): "available",
        (DIRECT, "cli"): "blocked",
        (DIRECT, "in-process"): "available",
    }
    assert "runtime: test runtime" in _candidate(report, "distribution").evidence
    preflight = api.FormulaPreflight(
        catalog, store, executable_paths={"demo-direct": override}, **options
    )
    report = preflight.check(FORMULA, implementation=DIRECT, transport="cli")
    assert _candidate(report, "direct-cli").state == "available"
    assert override in _candidate(report, "direct-cli").evidence
    assert _modes(report) == {(DIRECT, "cli"): "blocked"}
    assert {item.requirement_id for item in report.candidates} == {
        BAR_DATA,
        DIRECT_CLI,
        ref("requirement", "chain"),
    }
    with pytest.raises(ValueError, match="implementation"):
        preflight.check(FORMULA, implementation=FORMULA)
    with pytest.raises(ValueError, match="implementation"):
        preflight.check(FORMULA, implementation=ref("implementation", "unknown"))
    with pytest.raises(ValueError, match="runner"):
        preflight.check(FORMULA, implementation=DIRECT, transport="runner")
    with pytest.raises(ValueError, match="not the catalog"):
        preflight.check(FORMULA, implementation=replace(catalog.resolve(DIRECT)))


def test_native_library_and_service_can_be_missing(tmp_path, store, catalog_text, monkeypatch):
    catalog = _write_catalog(tmp_path, catalog_text)
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)
    report = api.FormulaPreflight(catalog, store, environment={}).check(FORMULA, transport="runner")
    assert _candidate(report, "library").state == _candidate(report, "service").state == "missing"
    assert _modes(report) == {(ALTERNATIVE, "runner"): "blocked"}


def test_parent_mode_depends_on_nested_mode_and_formula_requirements(
    tmp_path, store, catalog_text, monkeypatch
):
    nested = """
[formulas.nested]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
required_bindings = ["bar"]
requirements = ["requirement/service@1"]

[implementations.child]
revision = "1"
formula = "formula/nested@1"
steps = ["transform/bar-to-foo-direct@1"]
modes = [{ transport = "http", requirements = ["requirement/library@1"] }]

[implementations.mode-less]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["transform/bar-to-foo-direct@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
"""
    catalog = _write_catalog(
        tmp_path,
        catalog_text.replace(
            'steps = ["transform/bar-to-foo-direct@1"]', 'steps = ["implementation/child@1"]', 1
        )
        + nested,
    )
    child = ref("implementation", "child")
    providers = _providers(catalog, _available)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libdemo.so")
    preflight = api.FormulaPreflight(catalog, store, providers=providers, environment={})
    report = preflight.check(
        FORMULA, implementation=catalog.resolve(DIRECT), transport="in-process"
    )
    assert _modes(report) == {(DIRECT, "in-process"): "blocked"}
    assert ref("requirement", "service") in report.modes[0].requirement_ids
    candidate = _candidate(report, "library")
    assert (candidate.implementation_id, candidate.transport) == (child, "http")
    assert _modes(preflight.check(FORMULA, implementation=DIRECT, transport="http")) == {
        (child, "http"): "blocked"
    }
    mode_less = preflight.check(FORMULA, implementation=ref("implementation", "mode-less"))
    assert mode_less.modes == ()
    assert [item.provider_id for item in mode_less.providers] == [PROVIDER]
    assert [item.requirement_id for item in mode_less.candidates] == [BAR_DATA]
    configured = api.FormulaPreflight(
        catalog, store, providers=providers, environment={"DEMO_URL": ""}
    )
    assert _modes(configured.check(FORMULA, implementation=DIRECT, transport="in-process")) == {
        (DIRECT, "in-process"): "available"
    }


def test_nested_formula_uses_eligible_mode_when_alternative_is_unavailable(
    tmp_path, store, monkeypatch
):
    nested = """
[requirements.child-runner]
revision = "1"
layer = "python"
kind = "runner"
requires = { distribution = "demo-tools", extra = "child", module = "missing_runner.worker", protocol = "1" }
setup = { summary = "Prepare the unavailable child runner." }

[requirements.child-http]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "CHILD_READY" }
setup = { summary = "Configure the child service." }

[formulas.nested]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
required_bindings = ["bar"]

[implementations.child]
revision = "1"
formula = "formula/nested@1"
steps = ["transform/bar-to-foo-direct@1"]
modes = [
  { transport = "runner", requirements = ["requirement/child-runner@1"] },
  { transport = "http", requirements = ["requirement/child-http@1"] },
]
"""
    catalog = _write_catalog(
        tmp_path,
        BASE.replace(
            'steps = ["transform/bar-to-foo-direct@1"]', 'steps = ["implementation/child@1"]', 1
        )
        + nested,
    )
    child = ref("implementation", "child")
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)
    providers = _providers(
        catalog,
        _available,
        supports=lambda transport, policy: transport in {"in-process", "http"},
    )
    preflight = api.FormulaPreflight(
        catalog, store, providers=providers, environment={"CHILD_READY": "yes"}
    )
    report = preflight.check(FORMULA, implementation=DIRECT)
    assert _modes(report)[(child, "runner")] == "blocked"
    assert _modes(report)[(child, "http")] == "available"
    assert _modes(report)[(DIRECT, "in-process")] == "available"
    assert _candidate(report, "child-runner").state == "missing"
    explicit = preflight.check(FORMULA, implementation=DIRECT, transport="in-process")
    assert _modes(explicit) == {(DIRECT, "in-process"): "available"}
    assert ref("requirement", "child-runner") not in explicit.modes[0].requirement_ids


def test_nested_formula_delegated_and_composed_modes(tmp_path, store, monkeypatch):
    extension = """
[requirements.child-http]
revision = "1"
layer = "non-python"
kind = "service"
requires = { configuration_key = "CHILD_READY" }
setup = { summary = "Configure the child service." }

[transforms.pass]
revision = "1"
input = "format/bar-xml@1"
output = "format/bar-xml@1"
provider = "provider/demo@1"
capability = "convert"

[formulas.nested]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
required_bindings = ["bar"]

[implementations.child]
revision = "1"
formula = "formula/nested@1"
steps = ["transform/bar-to-foo-direct@1"]
modes = [{ transport = "http", requirements = ["requirement/child-http@1"] }]

[implementations.delegated]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["transform/pass@1", "implementation/child@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]

[implementations.composed]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["implementation/child@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
"""
    catalog = _write_catalog(tmp_path, BASE + extension)
    child = ref("implementation", "child")
    delegated = ref("implementation", "delegated")
    composed = ref("implementation", "composed")
    providers = _providers(
        catalog,
        _available,
        supports=lambda transport, policy: transport in {"in-process", "http"},
    )
    preflight = api.FormulaPreflight(
        catalog, store, providers=providers, environment={"CHILD_READY": "yes"}
    )
    assert _modes(preflight.check(FORMULA, implementation=delegated)) == {
        (child, "http"): "available"
    }
    assert _modes(preflight.check(FORMULA, implementation=composed)) == {
        (child, "http"): "available"
    }
    missing = api.FormulaPreflight(catalog, store, providers=providers, environment={})
    assert _modes(missing.check(FORMULA, implementation=delegated)) == {(child, "http"): "blocked"}


def test_nested_bundle_cycle_only_blocks_modes_that_nest_it(tmp_path, store, monkeypatch):
    nested = """
[requirements.bundle]
revision = "1"
layer = "data"
kind = "bundle"
requires = { formula = "formula/nested@1" }
setup = { summary = "Prepare nested data." }

[formulas.nested]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
required_bindings = ["bar"]
requirements = ["requirement/bundle@1"]

[implementations.child]
revision = "1"
formula = "formula/nested@1"
steps = ["transform/bar-to-foo-direct@1"]

[implementations.nesting]
revision = "1"
formula = "formula/bar-to-foo@1"
steps = ["implementation/child@1"]
guarantees = ["keeps-bar-ids", "keeps-values"]
modes = [{ transport = "in-process" }]
"""
    catalog = _write_catalog(
        tmp_path,
        BASE.replace(
            '"requirement/bar-data@1"]', '"requirement/bar-data@1", "requirement/bundle@1"]'
        )
        + nested,
    )
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")
    report = api.FormulaPreflight(catalog, store, providers=_providers(catalog, _available)).check(
        FORMULA, transport="in-process"
    )
    assert {
        item.state
        for item in report.candidates
        if item.requirement_id == ref("requirement", "bundle")
    } == {"available", "unverified"}
    assert _modes(report) == {
        (DIRECT, "in-process"): "available",
        (ref("implementation", "nesting"), "in-process"): "blocked",
    }


@pytest.mark.parametrize("distribution", ["demo-tools", "other-tools"])
def test_failed_shared_python_runtime_does_not_block_unrelated_provider(
    tmp_path, store, catalog_text, monkeypatch, distribution
):
    second = f"""
[providers.independent]
revision = "1"
kind = "python"
distribution = "{distribution}"
entry_point = "demo:independent"
capabilities = ["convert", "render"]

[transforms.independent]
revision = "1"
input = "format/bar-xml@1"
output = "format/foo@1"
provider = "provider/independent@1"
capability = "convert"
"""
    text = catalog_text.replace(
        'requirements = ["requirement/bar-data@1"]',
        'requirements = ["requirement/bar-data@1", "requirement/distribution@1"]',
    )
    start = text.index("[implementations.alternative]")
    catalog = _write_catalog(
        tmp_path,
        text[:start]
        + (
            '[implementations.alternative]\nrevision = "1"\nformula = "formula/bar-to-foo@1"\n'
            'steps = ["transform/independent@1"]\nguarantees = ["keeps-bar-ids", "keeps-values"]\n'
            'modes = [{ transport = "runner" }]\n'
        )
        + second,
    )
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.1")

    def broken(context):
        return ProviderProbe(
            context.provider_id,
            False,
            frozenset(),
            None,
            None,
            {"reason": "native-error"},
            Remediation("Fix the first runtime."),
        )

    registry = _providers(catalog, broken)

    class Independent:
        @staticmethod
        def probe(context):
            return ProviderProbe(
                context.provider_id, True, frozenset({"render", "convert"}), None, None, {}, None
            )

        supports_transport = staticmethod(lambda transport, policy: True)
        transform = staticmethod(_forbidden)

    independent = ref("provider", "independent")
    registry.register(catalog.resolve(independent), Independent)
    preflight = api.FormulaPreflight(catalog, store, providers=registry)
    report = preflight.check(FORMULA)
    assert _candidate(report, "distribution").state == "incompatible"
    assert _modes(report)[(ALTERNATIVE, "runner")] == "available"
    assert _modes(report)[(DIRECT, "in-process")] == "blocked"
    selected = preflight.check(FORMULA, implementation=ALTERNATIVE)
    assert [item.provider_id for item in selected.providers] == [independent]
    assert _candidate(selected, "distribution").state == "available"


@pytest.mark.parametrize(
    ("result", "state", "detail"),
    [
        ("missing", "missing", "was not found"),
        ("unparseable", "unverified", "no version found"),
        ("timeout", "incompatible", "timed out"),
        ("os-error", "incompatible", "permission denied"),
        ("stderr", "available", "2.3"),
        ("specifier", "incompatible", "Invalid specifier"),
    ],
)
def test_executable_version_outcomes(
    tmp_path, store, catalog_text, monkeypatch, result, state, detail
):
    if result == "specifier":
        catalog_text = catalog_text.replace('version = ">=2"', 'version = "broken??"')
    catalog = _write_catalog(tmp_path, catalog_text)
    target = os.path.abspath("configured-demo")

    def lookup(name, *, path):
        assert path == "configured"
        return target if name == "demo-direct" and result != "missing" else None

    def run(args, *, timeout, **options):
        assert args == [target, "--version"]
        if result == "timeout":
            raise subprocess.TimeoutExpired(args, timeout)
        if result == "os-error":
            raise OSError("permission denied")
        output = "unknown version" if result == "unparseable" else "version 2.3 (using API 1.0)"
        return subprocess.CompletedProcess(args, 0, "", output)

    monkeypatch.setattr(shutil, "which", lookup)
    monkeypatch.setattr(subprocess, "run", run)
    preflight = api.FormulaPreflight(catalog, store, search_paths=("", "configured"))
    candidate = _candidate(preflight.check(FORMULA, transport="cli"), "direct-cli")
    assert candidate.state == state and detail in candidate.evidence


def test_executable_with_no_version_requirement_is_not_run(
    tmp_path, store, catalog_text, monkeypatch
):
    catalog = _write_catalog(tmp_path, catalog_text)
    program = tmp_path / "demo-chain"
    monkeypatch.setattr(shutil, "which", lambda name, *, path: None)
    monkeypatch.setattr(subprocess, "run", _forbidden)
    preflight = api.FormulaPreflight(catalog, store, executable_paths={"demo-chain": str(program)})
    assert _candidate(preflight.check(FORMULA, transport="cli"), "chain").state == "missing"
    program.touch(mode=0o700)
    result = _candidate(preflight.check(FORMULA, transport="cli"), "chain")
    assert (result.state, result.evidence) == ("available", str(program))
    monkeypatch.setattr(
        shutil, "which", lambda name, *, path: str(program) if name == "demo-chain" else None
    )
    assert (
        _candidate(api.FormulaPreflight(catalog, store).check(FORMULA, transport="cli"), "chain")
        == result
    )


@pytest.mark.parametrize(
    "timeout", [(0, ValueError), (float("inf"), ValueError), (True, TypeError)]
)
def test_invalid_probe_timeout_is_rejected(tmp_path, store, catalog_text, timeout):
    catalog = _write_catalog(tmp_path, catalog_text)
    invalid, error = timeout
    with pytest.raises(error, match="probe_timeout"):
        api.FormulaPreflight(catalog, store, probe_timeout=invalid)


def test_report_copies_and_sorts_collections():
    instructions = [api.SetupInstruction(None, "Install")]
    candidate = api.SetupCandidate("a", "data", "resource", "available", None, instructions)
    other = api.SetupCandidate("b", "data", "resource", "available", None, ())
    modes = [api.SetupMode("i", "cli", "blocked", ["b", "a"])]
    providers = [
        api.SetupProvider("z", "missing", None, ()),
        api.SetupProvider("a", "available", None, ()),
    ]
    report = api.SetupReport("f", None, "linux", [other, candidate], providers, modes)
    instructions.clear()
    providers.clear()
    modes.clear()
    assert report.candidates == (candidate, other)
    assert candidate.instructions == (api.SetupInstruction(None, "Install"),)
    assert tuple(item.provider_id for item in report.providers) == ("a", "z")
    assert report.modes[0].requirement_ids == ("b", "a")
    with pytest.raises(FrozenInstanceError):
        candidate.state = "missing"
    with pytest.raises(TypeError):
        api.SetupReport(1, None, "linux", (), (), ())
    with pytest.raises(TypeError):
        api.SetupProvider("p", "unknown", None, ())
    with pytest.raises(TypeError, match="collection"):
        api.SetupMode("i", "cli", "available", "a")
    with pytest.raises(TypeError, match="only SetupProvider"):
        api.SetupReport("f", None, "linux", (), (candidate,), ())
