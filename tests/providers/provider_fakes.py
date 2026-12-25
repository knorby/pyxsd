"""Shared fixtures for probing providers without external engines."""

import importlib.metadata
import json
from dataclasses import dataclass

from pyxsd.catalog import Catalog, ManifestOffer, ProviderRecord
from pyxsd.pipeline import Remediation
from pyxsd.providers import ProviderProbe


@dataclass
class FakeDistribution:
    name: str | None
    version: str | None


def entry_point(name, value, *, dist=("demo-dist", "1.0"), group="pyxsd.providers"):
    point = importlib.metadata.EntryPoint(name=name, value=value, group=group)
    if dist is not None:
        point._for(FakeDistribution(*dist))
    return point


class Calls:
    def __init__(self, result=None, *, error=None):
        self.arguments = []
        self.result = result
        self.error = error

    def __call__(self, *args):
        self.arguments.append(args)
        if self.error is not None:
            raise self.error
        return self.result


class Point:
    """An entry point whose load can be observed without importing a module."""

    def __init__(self, point, loaded=None, *, error=None):
        self.name = point.name
        self.value = point.value
        self.group = point.group
        if point.dist is not None:
            self.dist = point.dist
        self.load = Calls(loaded, error=error)


class Available:
    def __init__(self, capabilities=("render",), *, details=None):
        self.capabilities = frozenset(capabilities)
        self.details = {} if details is None else details
        self.contexts = []

    def probe(self, context):
        self.contexts.append(context)
        return ProviderProbe(
            context.provider_id,
            True,
            self.capabilities,
            "Demo Renderer",
            "observed-42.99",
            self.details,
            None,
        )


class Unavailable:
    def __init__(self, details):
        self.details = details
        self.remediation = Remediation("Select a working renderer")

    def probe(self, context):
        return ProviderProbe(
            context.provider_id, False, frozenset(), None, None, self.details, self.remediation
        )


class Raising:
    def __init__(self, error):
        self.probe = Calls(error=error)


class ExtraCapability(Available):
    def __init__(self):
        super().__init__(("render", "archive", "write"))


class MissingCapability(Available):
    def __init__(self):
        super().__init__((), details={"coverage": "none"})


def provider(name="render", **overrides):
    fields = {
        "kind": "python",
        "distribution": "demo-dist",
        "entry_point": name,
        "capabilities": ("render",),
    }
    fields.update(overrides)
    return ProviderRecord("demo", name, "1", **fields)


@dataclass
class _Source:
    data: bytes
    overrides: tuple[str, ...] = ()

    def manifests(self):
        yield ManifestOffer(self.data, "providers.toml")


PROFILE = "catalog:demo/profile/locked@1"


def catalog_for(*records, settings=None):
    header = """catalog_version = 1
manifest_id = "providers/provider_fakes/1"
namespace = "demo"
manifest_revision = "1"

[formats.locked]
revision = "1"
representation = "xdm-document"

[profiles.locked]
revision = "1"
source_format = "format/locked@1"
actions = []
"""
    parts = [header]
    for record in records:
        parts.append(
            f"""
[providers.{record.name}]
revision = {json.dumps(record.revision)}
kind = {json.dumps(record.kind)}
distribution = {json.dumps(record.distribution)}
entry_point = {json.dumps(record.entry_point)}
capabilities = {json.dumps(record.capabilities)}
"""
        )
    return Catalog.load([_Source("".join(parts).encode("utf-8"))], settings=settings)
