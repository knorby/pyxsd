"""The provider facade exposes only its supported lazy exports."""

import os
import subprocess
import sys

import pytest

import pyxsd.providers as providers
from pyxsd.catalog import errors
from pyxsd.providers import base, local, registry

EXPORTS = {
    base: ("ProviderAdapter", "ProviderContext", "ProviderProbe"),
    registry: ("ProviderEntry", "ProviderRegistry"),
    errors: ("ProviderProbeError", "ProviderRegistryError"),
    local: ("ConfinementProfile", "confine_local"),
}


@pytest.fixture
def _fresh_import():
    # The child interpreter tests a fresh import before the subprocess guard applies.
    return subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
import pyxsd
before = set(sys.modules)
import pyxsd.providers
added = set(sys.modules) - before
assert added == {"pyxsd.providers"}, added
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch, request):
    if "_fresh_import" in request.fixturenames:
        request.getfixturevalue("_fresh_import")

    def deny(*args, **kwargs):
        raise AssertionError("a provider test attempted to start a process")

    for name in ("Popen", "run", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, deny)
    monkeypatch.setattr(os, "system", deny)


def test_import_only_loads_provider_facade(_fresh_import):
    assert _fresh_import.returncode == 0, _fresh_import.stderr


def test_facade_exports_and_unknown_attribute():
    assert providers.__all__ == sorted(name for names in EXPORTS.values() for name in names)
    for module, names in EXPORTS.items():
        for name in names:
            assert getattr(providers, name) is getattr(module, name)
    assert base.__all__ == sorted(EXPORTS[base])
    assert registry.__all__ == sorted(EXPORTS[registry])
    assert local.__all__ == sorted(local.__all__)
    with pytest.raises(AttributeError, match=r"pyxsd\.providers.*unknown_export"):
        _ = providers.unknown_export
