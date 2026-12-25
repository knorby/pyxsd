"""Shared MCP test isolation for the deferred legacy installed catalog.

The in-tree ``catalog/`` distribution still contains pre-redesign flat
manifests until the catalog migration tasks replace it. MCP pipeline tests
must exercise the version-1 catalog contracts in this repository without that
known-incompatible development install breaking every catalog discover call.
Tests that install their own fixtures override ``entry_points`` locally, and
the isolated worker bootstrap keeps the same filter for subprocess workers.
"""

from __future__ import annotations

import importlib.metadata
from contextlib import ExitStack
from unittest.mock import patch

import pytest

_LEGACY_VALUE = "pyxsd_catalog.manifests"


def _without_legacy(points):
    return [
        point
        for point in points
        if not (
            getattr(point, "group", None) == "pyxsd.catalog"
            and getattr(point, "value", None) == _LEGACY_VALUE
        )
    ]


@pytest.fixture(autouse=True)
def _isolate_legacy_catalog():
    original = importlib.metadata.entry_points

    def entry_points(*args, **kwargs):
        return _without_legacy(original(*args, **kwargs))

    hide = (
        "import importlib.metadata as _md;"
        "_md.entry_points=(lambda _o:(lambda *a,**k:[ep for ep in _o(*a,**k) "
        "if not (getattr(ep,'group',None)=='pyxsd.catalog' and "
        f"getattr(ep,'value',None)=={_LEGACY_VALUE!r})]))(_md.entry_points);"
    )
    with ExitStack() as stack:
        stack.enter_context(patch.object(importlib.metadata, "entry_points", entry_points))
        for module in ("pyxsd.mcp.workers", "pyxsd.mcp.execution"):
            try:
                source = __import__(module, fromlist=["WORKER_BOOTSTRAP"])
            except ImportError:
                continue
            stack.enter_context(
                patch.object(source, "WORKER_BOOTSTRAP", hide + source.WORKER_BOOTSTRAP)
            )
        yield
