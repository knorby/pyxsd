"""``pipeline``, ``catalog``, and ``providers`` command-line surfaces.

This module implements the D6 CLI contract: one shared catalog/config
parser parent feeds catalog listing and fetching, lock management, provider
probes, and pipeline inspection, route listing, compilation, and runs.

Exit codes are 0 for success or help, 1 for a completed run whose validity
is invalid, 2 for usage errors and ambiguous selections, and 3 for
operational, resource, provider, and I/O failures. Errors are projected
through the same bounded presentation DTOs as the Python surface, so
specific codes (for example D5 association resolution and limit codes)
keep their identity and remediation instead of flattening into a generic
failure.

Only the fetch and lock commands mutate cache or lock state. Inspection,
listing, showing, routing, compilation, verification, and provider probes
create no document output and no lock file. A pipeline run writes only to
explicit ``--output NAME=PATH`` destinations, requires ``--overwrite`` to
replace an existing file, and performs no transform when destination
preflight fails.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from datetime import date, datetime, time
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pyxsd.catalog.ids import CatalogKind, CatalogRef
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.catalog.records import (
    FormatRecord,
    FormulaRecord,
    ProfileRecord,
    ProviderRecord,
    ResourceRecord,
    SchemaRecord,
    TransformRecord,
)
from pyxsd.catalog.settings import FetchMode
from pyxsd.pipeline.errors import Remediation
from pyxsd.pipeline.presentation import (
    ProviderProbeDTO,
    RemediationDTO,
    present_error,
    present_inspection,
    present_plan,
    present_result,
    present_routes,
)
from pyxsd.pipeline.routes import RoutePlanningError
from pyxsd.resource_refs import resolve_reference

if TYPE_CHECKING:
    from pyxsd.catalog.preflight import SetupReport
    from pyxsd.catalog.sources import CatalogSource, FileCatalogSource, ManifestStream

__all__ = ["main"]

_HINTS = ("off", "inspect", "additive", "document")


class _CliError(Exception):
    """A CLI-native failure with a stable code and optional exit override."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        exit_code: int | None = None,
        remediation: str | None = None,
    ) -> None:
        self.code = code
        self.exit_code = exit_code
        self.remediation = Remediation(remediation) if remediation is not None else None
        super().__init__(message or code)


class _UsageError(_CliError):
    """An argument or option-combination error (exit 2)."""

    def __init__(self, message: str) -> None:
        super().__init__("usage", message, exit_code=2)


class _AmbiguousFormat(Exception):
    """Format inspection tied at the top score; carries the inspection DTO."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        super().__init__("ambiguous-format")


class _AmbiguousRoute(Exception):
    """A ``--to`` run without an explicit route or transform choice."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        super().__init__("ambiguous-route")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


def _positive_bytes(text: str) -> int:
    """Parse a positive base-10 byte count for a CLI budget option."""
    try:
        value = int(text, 10)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


class _CliCatalogPolicy(CatalogResourcePolicy):
    """Catalog policy that also reads ``file:`` URIs through local paths.

    Document associations resolve relative hrefs against the document's
    ``file:`` base URI, producing file URIs the HTTPS-capable underlying
    policy refuses. Converting those URIs to plain local paths here keeps
    one authorized read path for local documents while catalog and network
    reads keep their normal policy handling.
    """

    def read(self, source, *, base, purpose):
        if self.fetch_mode is FetchMode.ON_DEMAND:
            # An on-demand miss may store verified bytes; create the cache
            # directories only now that an actual read needs them.
            _ensure_cache_dirs(self.store.cache.root)
        resolved = resolve_reference(source, base=base, resolve_symlinks=False) if base else source
        if isinstance(resolved, str) and resolved.startswith("file:"):
            return super().read(url2pathname(urlsplit(resolved).path), base=None, purpose=purpose)
        return super().read(source, base=base, purpose=purpose)


def _ensure_cache_dirs(root: Path) -> None:
    """Create the verified-cache directory layout under *root* if absent."""
    for directory in ("objects/sha256", "members", "metadata", "locks"):
        (root / directory).mkdir(parents=True, exist_ok=True)


def _make_policy(
    allow_network: bool,
    *,
    response_bytes: int | None = None,
    allowed_origins: tuple[str, ...] = (),
):
    """Build the underlying resource policy for one invocation."""
    from pyxsd.remote import RemoteLimits, RemoteResourcePolicy

    limits = (
        RemoteLimits() if response_bytes is None else RemoteLimits(response_bytes=response_bytes)
    )
    return RemoteResourcePolicy(
        allow_remote_hints=allow_network,
        allow_local_remote=allow_network,
        allowed_origins=allowed_origins,
        limits=limits,
    )


def _make_provider_registry(catalog, settings):
    """Build the provider registry for one invocation.

    The built-in XSLT implementation ships inside pyxsd rather than as a
    ``pyxsd.providers`` entry point. Only the installed core declaration is
    bound explicitly.
    """
    from pyxsd.pipeline.xslt import _register_builtin_xslt
    from pyxsd.providers.registry import ProviderRegistry

    registry = ProviderRegistry(catalog=catalog, settings=settings)
    _register_builtin_xslt(catalog, registry)
    return registry


@dataclass(frozen=True)
class _LocalCatalogSources:
    """Treat explicitly named paths as one source for override selection."""

    primary: FileCatalogSource
    additional: tuple[FileCatalogSource, ...]

    @property
    def overrides(self) -> tuple[str, ...]:
        return self.primary.overrides

    def manifests(self) -> Iterator[ManifestStream]:
        for source in (self.primary, *self.additional):
            yield from source.manifests()


class _Context:
    """Lazily built catalog, store, policies, and pipeline for one command."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self._catalog: Any = None
        self._store: Any = None
        self._policy: Any = None
        self._underlying: Any = None
        self._providers: Any = None
        self._pipeline: Any = None

    @property
    def settings(self):
        from pyxsd.catalog.settings import CatalogSettings, FetchMode

        return CatalogSettings(
            cache_root=self.args.cache_root,
            fetch_mode=FetchMode.ON_DEMAND if self.args.allow_network else FetchMode.OFFLINE,
        )

    def catalog(self):
        if self._catalog is None:
            from pyxsd.catalog.registry import Catalog
            from pyxsd.catalog.sources import FileCatalogSource

            paths = self.args.catalog_paths
            sources: Sequence[CatalogSource]
            if self.args.catalog_overrides:
                path, *additional = paths
                primary = FileCatalogSource(path, overrides=self.args.catalog_overrides)
                if additional:
                    sources = [
                        _LocalCatalogSources(
                            primary, tuple(FileCatalogSource(p) for p in additional)
                        )
                    ]
                else:
                    sources = [primary]
            else:
                sources = [FileCatalogSource(path) for path in paths]
            trust = getattr(self.args, "trust_extensions", None) or ()
            grant_specs: list[tuple[str, str]] = []
            if trust:
                from pyxsd.operations_cli import parse_trust_extensions

                try:
                    grant_specs = parse_trust_extensions(trust)
                except ValueError as error:
                    raise _UsageError(str(error)) from error

            def load(include_grants: tuple[Any, ...] = ()):
                if not paths or self.args.installed_catalogs:
                    return Catalog.discover(
                        sources=sources,
                        installed=True,
                        settings=self.settings,
                        extension_grants=include_grants,
                    )
                return Catalog.load(
                    sources, settings=self.settings, extension_grants=include_grants
                )

            reviewed = load() if grant_specs else None
            grants: list[Any] = []
            if reviewed is not None:
                from pyxsd.catalog.errors import CatalogDefinitionError
                from pyxsd.catalog.settings import ExtensionGrant

                for collection, entry_point in grant_specs:
                    try:
                        grants.append(
                            ExtensionGrant(reviewed, collection, entry_point_value=entry_point)
                        )
                    except KeyError:
                        raise CatalogDefinitionError(
                            f"trusted extension collection {collection!r} is absent from the catalog"
                        ) from None
            self._catalog = load(tuple(grants))
        return self._catalog

    def store(self):
        if self._store is None:
            from pyxsd.catalog.cache import ResourceCache, ResourceLimits, resolve_cache_root
            from pyxsd.catalog.resources import VerifiedResourceStore

            root = resolve_cache_root(self.settings, self.args.cache_root)
            # Bypass ResourceCache.__init__ so building the store creates
            # no directories; _ensure_cache_dirs runs at the first actual
            # fetch/store write, keeping read-only commands side-effect
            # free (and usable against read-only cache roots).
            cache = object.__new__(ResourceCache)
            object.__setattr__(cache, "root", root)
            limits = ResourceLimits()
            if self.args.max_source_bytes is not None:
                limits = replace(limits, source_bytes=self.args.max_source_bytes)
            if self.args.max_member_bytes is not None:
                limits = replace(limits, member_bytes=self.args.max_member_bytes)
            self._store = VerifiedResourceStore(cache, limits)
        return self._store

    def ensure_cache_dirs(self) -> None:
        """Create cache directories now that a mutating operation needs them."""
        _ensure_cache_dirs(self.store().cache.root)

    def underlying(self):
        if self._underlying is None:
            self._underlying = _make_policy(
                bool(self.args.allow_network),
                response_bytes=self.args.max_response_bytes,
                allowed_origins=tuple(self.args.allow_origins or ()),
            )
        return self._underlying

    def catalog_policy(self):
        if self._policy is None:
            self._policy = _CliCatalogPolicy(
                self.catalog(),
                self.underlying(),
                store=self.store(),
                fetch_mode=self.settings.fetch_mode,
            )
        return self._policy

    def providers(self):
        if self._providers is None:
            self._providers = _make_provider_registry(self.catalog(), self.settings)
        return self._providers

    def pipeline(self):
        if self._pipeline is None:
            from pyxsd.pipeline.facade import Pipeline

            self._pipeline = Pipeline(
                catalog=self.catalog(),
                providers=self.providers(),
                resource_policy=self.catalog_policy(),
            )
        return self._pipeline


def _json_text(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _emit(payload: object) -> None:
    print(_json_text(payload))


_LIMIT_OPTIONS = {
    "source_bytes": ("--max-source-bytes", "source byte"),
    "member_bytes": ("--max-member-bytes", "ZIP member byte"),
    "response_bytes": ("--max-response-bytes", "remote response byte"),
}
_ORIGIN_HINT = "Pass --allow-origin ORIGIN to authorize the cross-origin target."


def _budget_hint(exc: BaseException) -> str:
    """Name the CLI option that raises a budget named by the error chain."""
    found: set[str] = set()
    authorize_origin = False
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        remediation = getattr(current, "remediation", None)
        for key in getattr(remediation, "configuration_keys", ()) or ():
            if key == "allowed_origins":
                authorize_origin = True
            elif key in _LIMIT_OPTIONS:
                found.add(key)
        cause = getattr(current, "cause", None)
        if not isinstance(cause, BaseException):
            cause = current.__cause__
        current = cause if isinstance(cause, BaseException) else None
    sentences = [
        f"Pass {option} BYTES to raise the {label} budget."
        for key, (option, label) in _LIMIT_OPTIONS.items()
        if key in found
    ]
    if authorize_origin:
        sentences.append(_ORIGIN_HINT)
    return " ".join(sentences)


def _error_payload(exc: BaseException) -> dict[str, Any]:
    payload = asdict(present_error(exc))
    if isinstance(exc, _CliError) and exc.exit_code is not None:
        payload["exit_code"] = exc.exit_code
        payload["operational"] = exc.exit_code == 3
    hint = _budget_hint(exc)
    if hint:
        remediation = payload.get("remediation")
        if isinstance(remediation, dict):
            summary = remediation.get("summary", "")
            remediation["summary"] = f"{summary} {hint}".strip()
        else:
            payload["remediation"] = asdict(RemediationDTO(hint))
    return payload


def _render_error(
    exc: BaseException, *, json_mode: bool, extra: Mapping[str, Any] | None = None
) -> int:
    payload = _error_payload(exc)
    if json_mode:
        body: dict[str, Any] = {"error": payload}
        if extra is not None:
            body.update(extra)
        print(_json_text(body), file=sys.stderr)
    else:
        print(f"pyxsd: error: {payload['code']}: {payload['message']}", file=sys.stderr)
        remediation = payload["remediation"]
        if remediation is not None:
            print(f"  {remediation['summary']}", file=sys.stderr)
    return int(payload["exit_code"])


def _render_ambiguous_format(error: _AmbiguousFormat, *, json_mode: bool) -> int:
    exc = RoutePlanningError(
        "ambiguous-format",
        "the source format is ambiguous; select one explicitly with --format REF",
        remediation=Remediation(
            "Run 'pipeline inspect' and pass --format with the full catalog "
            "reference of the candidate to use."
        ),
    )
    if json_mode:
        return _render_error(exc, json_mode=True, extra={"inspection": error.payload})
    print(
        "pyxsd: error: ambiguous-format: the source format is ambiguous; "
        "select one explicitly with --format REF",
        file=sys.stderr,
    )
    for candidate in error.payload["candidates"]:
        label = candidate["record_id"] or candidate["format"]["media_type"]
        print(f"  {candidate['candidate_id']} {label} score={candidate['score']}", file=sys.stderr)
    return 2


def _render_ambiguous_route(error: _AmbiguousRoute, *, json_mode: bool) -> int:
    exc = RoutePlanningError(
        "ambiguous-route",
        "--to alone never executes; pass --route ID or --transform REF",
        remediation=Remediation(
            "Run 'pipeline routes' with the same options, then pass one of "
            "the returned route IDs with --route or name the exact "
            "transforms with --transform."
        ),
    )
    if json_mode:
        return _render_error(exc, json_mode=True, extra={"routes": error.payload})
    print(
        "pyxsd: error: ambiguous-route: --to alone never executes; "
        "pass --route ID or --transform REF",
        file=sys.stderr,
    )
    for route in error.payload["available"]:
        steps = " -> ".join(step["transform_id"] for step in route["steps"])
        print(f"  {route['id']}: {steps}", file=sys.stderr)
    print("Run 'pipeline routes' to list routes, then rerun with --route ID.", file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# Catalog record projection


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Mapping):
        return {
            str(key): _json_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _json_value(getattr(value, field.name))
            for field in fields(value)
            if not field.name.startswith("_")
        }
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value)


def _record_dict(record: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field in fields(record):
        result[field.name] = _json_value(getattr(record, field.name))
    result["id"] = str(record.id)
    result["kind"] = record.id.kind.value
    return result


def _probe_dict(probe: Any) -> dict[str, Any]:
    remediation = probe.remediation
    rem_dto = (
        RemediationDTO(
            remediation.summary,
            adapter_id=remediation.adapter_id,
            capabilities=tuple(remediation.capabilities),
            configuration_keys=tuple(remediation.configuration_keys),
            documentation_links=tuple(remediation.documentation_links),
            alternatives=tuple(remediation.alternatives),
        )
        if remediation is not None
        else None
    )
    dto = ProviderProbeDTO(
        str(probe.provider_id),
        available=probe.available,
        capabilities=tuple(sorted(probe.capabilities)),
        observed_name=probe.observed_name,
        observed_version=probe.observed_version,
        details=tuple(sorted(probe.details.items())),
        remediation=rem_dto,
    )
    return asdict(dto)


def _fetch_views(ctx: _Context, refs: Sequence[str], *, mutate: bool):
    """Fetch and eagerly verify resource views, honoring the network gate.

    Bulk catalog fetch can retrieve remotely on a miss, so the CLI gates
    URL-backed records itself: without ``--allow-network`` only verified
    cache hits are served. Local records always read and verify their file.
    Cache directories are created only for mutating callers (fetch and lock
    creation/update); read-only verification never creates them.
    """
    from pyxsd.catalog.errors import ResourceUnavailable

    catalog = ctx.catalog()
    texts: list[str] = []
    for ref in refs:
        completed = _catalog_ref(ref, catalog)
        text = str(completed) if completed is not None else ref
        texts.append(text)
        if not ctx.args.allow_network:
            record = catalog.resolve(text)
            if isinstance(record, ResourceRecord) and record.url is not None:
                object_path = ctx.store().cache.root / "objects" / "sha256" / record.sha256
                if not object_path.exists():
                    summary = (
                        f"the catalog resource {record.url} is not in the verified cache; "
                        "run 'catalog fetch --allow-network' to retrieve it deliberately"
                    )
                    raise ResourceUnavailable(summary, remediation=Remediation(summary))
    if mutate:
        ctx.ensure_cache_dirs()
    views = catalog.fetch(texts, ctx.store(), ctx.catalog_policy())
    for view in views:
        view.read_bytes()
    return views


def _resolve_record(ctx: _Context, text: str):
    catalog = ctx.catalog()
    completed = _catalog_ref(text, catalog)
    return catalog.resolve(completed if completed is not None else text)


# ---------------------------------------------------------------------------
# catalog commands


def _extension_collection_dicts(catalog) -> list[dict[str, Any]]:
    extensions = catalog.extension_index
    entries = []
    for collection in sorted(extensions.collections.values(), key=lambda item: item.key):
        defaults = extensions.defaults_for(collection.target)
        entries.append(
            {
                "key": collection.key,
                "target": str(collection.target),
                "binding": collection.binding,
                "supplier": collection.supplier,
                "implementation_revision": collection.implementation_revision,
                "default": collection.key in defaults,
                "requirements": [str(item) for item in collection.requirements],
                "source_id": collection.provenance.source_id,
            }
        )
    return entries


def _cmd_catalog_list(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.operations_cli import policy_from_args

    try:
        policy_from_args(args, default_policy=True)
    except ValueError as error:
        raise _UsageError(str(error)) from error
    catalog = ctx.catalog()
    records = sorted(catalog.records.values(), key=lambda record: str(record.id))
    if args.kind is not None:
        records = [record for record in records if record.id.kind.value == args.kind]
    collections = _extension_collection_dicts(catalog)
    if args.json:
        _emit(
            {
                "records": [_record_dict(record) for record in records],
                "total": len(records),
                "aliases": dict(catalog.aliases),
                "sources": list(catalog.sources),
                "extensions": collections,
            }
        )
    else:
        for record in records:
            print(f"{record.id} ({record.id.kind.value})")
        for collection in collections:
            print(
                f"extension {collection['key']} ({collection['binding']}) -> {collection['target']}"
            )
    return 0


def _cmd_catalog_show(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.operation_service import describe_operations
    from pyxsd.operations_cli import (
        _decision_map,
        _inventory_dict,
        _print_inventory,
        policy_from_args,
    )

    try:
        policy = policy_from_args(args, default_policy=True)
        assert policy is not None
    except ValueError as error:
        raise _UsageError(str(error)) from error
    record = _resolve_record(ctx, args.ref)
    payload: dict[str, Any] = {"record": _record_dict(record)}
    methods = None
    if isinstance(record, (SchemaRecord, FormatRecord)):
        catalog = ctx.catalog()
        inventory = describe_operations(catalog.methods_for(record.id, extension_policy=policy))
        methods = _inventory_dict(
            inventory,
            target=record.id,
            policy=policy,
            decisions=_decision_map(catalog, record, policy),
        )
        payload["methods"] = methods
    if args.json:
        _emit(payload)
    else:
        for key, value in payload["record"].items():
            text = str(value)
            print(f"{key}: {text[:200]}")
        if methods is not None:
            _print_inventory(methods)
    return 0


def _setup_blocked(report: SetupReport) -> bool:
    return (
        any(
            item.state not in ("available", "declared")
            for group in (report.candidates, report.providers, report.resources)
            for item in group
        )
        or any(item.state == "blocked" for item in report.modes)
        or any(item.state in ("blocked", "ineligible") for item in report.routes)
    )


def _print_setup(report: SetupReport, *, json_mode: bool, checked: bool) -> None:
    if json_mode:
        _emit(asdict(report))
        return
    print(f"formula: {report.formula}")
    if report.profile is not None:
        print(f"profile: {report.profile}")
    print(f"platform: {report.platform}")
    if checked and not _setup_blocked(report):
        print("all requirements available")
    for candidate in report.candidates:
        print(f"{candidate.layer}/{candidate.kind} {candidate.requirement_id} {candidate.state}")
        if candidate.transform_id is not None:
            print(f"  {candidate.transform_id} ({candidate.transport})")
        if candidate.evidence is not None:
            print(f"  {candidate.evidence}")
        for item in candidate.instructions:
            channel = "" if item.channel is None else f"{item.channel}: "
            print(f"    {channel}{item.command}")
    print("providers:")
    for provider in report.providers:
        print(f"  {provider.provider_id} {provider.state}")
        if provider.evidence is not None:
            print(f"    {provider.evidence}")
        for item in provider.instructions:
            channel = "" if item.channel is None else f"{item.channel}: "
            print(f"    {channel}{item.command}")
    print("modes:")
    for mode in report.modes:
        print(f"  {mode.transform_id} ({mode.transport}) {mode.state}")
    if report.resources:
        print("resources:")
        for resource in report.resources:
            print(f"  {resource.resource_id} {resource.state}")
            if resource.evidence:
                print(f"    {resource.evidence}")
            for item in resource.instructions:
                channel = "" if item.channel is None else f"{item.channel}: "
                print(f"    {channel}{item.command}")
    if report.routes:
        print("routes:")
        for route in report.routes:
            chain = " -> ".join(step.transform_id for step in route.steps)
            print(f"  {route.id} {route.state} {chain}")
            print(f"    formats: {' -> '.join(route.intermediate_formats)}")
            print(f"    resources: {', '.join(route.resource_ids) or 'none'}")
            for step in route.steps:
                requirements = ", ".join(step.requirement_ids) or "none"
                print(
                    f"    step {step.transform_id} ({step.transport}) requirements: {requirements}"
                )
            # Structural ineligibility is not a setup problem, so its guidance
            # is labeled apart from the remediation of a blocked route.
            label = "structural" if route.state == "ineligible" else "remediation"
            for item in route.instructions:
                channel = "" if item.channel is None else f"{item.channel}: "
                print(f"    {label}: {channel}{item.command}")


def _cmd_catalog_setup(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.catalog.preflight import FormulaPreflight

    checked = args.catalog_command == "check"
    if checked and args.allow_network:
        raise _UsageError("catalog check is offline-only; remove --allow-network")
    positional = args.formula
    option = getattr(args, "formula_option", None)
    if positional is not None and option is not None:
        raise _UsageError("pass the formula either positionally or with --formula, not both")
    text = option if option is not None else positional
    if text is None:
        raise _UsageError("a formula reference is required")
    record = _resolve_record(ctx, text)
    if not isinstance(record, FormulaRecord):
        raise _UsageError(f"{text} is not a formula record")
    if checked:
        settings = ctx.settings
        search_paths = tuple(
            entry
            for entry in (*settings.provider_paths, *os.environ.get("PATH", "").split(os.pathsep))
            if entry
        )
        preflight = FormulaPreflight(
            ctx.catalog(),
            ctx.store(),
            providers=ctx.providers(),
            policy=ctx.catalog_policy(),
            settings=settings,
            environment=os.environ,
            search_paths=search_paths,
        )
        try:
            report = preflight.check(record, transport=getattr(args, "transport", None))
        except ValueError as error:
            raise _UsageError(str(error)) from error
    else:
        report = FormulaPreflight(ctx.catalog(), ctx.store(), providers=None, policy=None).describe(
            record
        )
    _print_setup(report, json_mode=args.json, checked=checked)
    return 1 if checked and _setup_blocked(report) else 0


def _cmd_catalog_fetch(ctx: _Context, args: argparse.Namespace) -> int:
    views = _fetch_views(ctx, args.refs, mutate=True)
    fetched = [
        {"id": str(view.record_id), "sha256": view.source_digest, "source": view.source}
        for view in views
    ]
    if args.json:
        _emit({"fetched": fetched})
    else:
        for entry in fetched:
            print(f"fetched {entry['id']} sha256={entry['sha256'][:12]}")
    return 0


def _cmd_catalog_verify(ctx: _Context, args: argparse.Namespace) -> int:
    if args.allow_network:
        raise _UsageError("catalog verify is offline-only; remove --allow-network")
    entries: list[dict[str, Any]] = []
    for ref in args.refs:
        record = _resolve_record(ctx, ref)
        if isinstance(record, ResourceRecord):
            view = _fetch_views(ctx, [str(record.id)], mutate=False)[0]
            entries.append(
                {
                    "id": str(record.id),
                    "kind": "resource",
                    "sha256": view.source_digest,
                    "source": view.source,
                }
            )
        elif isinstance(record, SchemaRecord):
            view = _fetch_views(ctx, [str(record.resource.to_id())], mutate=False)[0]
            entries.append(
                {
                    "id": str(record.id),
                    "kind": "schema",
                    "sha256": view.source_digest,
                    "source": view.source,
                }
            )
        else:
            entries.append(
                {"id": str(record.id), "kind": record.id.kind.value, "sha256": None, "source": None}
            )
    if args.json:
        _emit({"verified": entries, "total": len(entries)})
    else:
        for entry in entries:
            print(f"verified {entry['id']} sha256={entry['sha256'] or 'present'}")
    return 0


def _formula_transform_selection(ctx: _Context, record: FormulaRecord, values: Sequence[str]):
    from pyxsd.catalog.errors import CatalogDefinitionError
    from pyxsd.catalog.formulas import _route_transforms
    from pyxsd.catalog.preflight import FormulaPreflight
    from pyxsd.catalog.records import TransformRecord

    catalog = ctx.catalog()
    if values:
        selected = []
        for text in values:
            item = _resolve_record(ctx, text)
            if not isinstance(item, TransformRecord):
                raise _UsageError(
                    f"--transform must name a transform record; {text} is a {item.id.kind.value}"
                )
            selected.append(item)
    else:
        report = FormulaPreflight(catalog, ctx.store(), providers=None, policy=None).describe(
            record
        )
        routes = report.routes
        if not routes:
            raise _CliError(
                "route-unavailable",
                f"no route is discovered for formula {record.id}",
                exit_code=3,
                remediation="Add transform records connecting the formula input and output formats.",
            )
        sequences = {tuple(step.transform_id for step in route.steps) for route in routes}
        if len(sequences) != 1:
            rendered = " ; ".join(" -> ".join(sequence) for sequence in sorted(sequences))
            raise _UsageError(
                f"formula {record.id} has multiple discovered routes ({rendered}); "
                "pass --transform REF for each step to select one"
            )
        selected = [catalog.resolve(step.transform_id) for step in routes[0].steps]
    try:
        return _route_transforms(catalog, record, selected)
    except (CatalogDefinitionError, KeyError) as error:
        raise _UsageError(str(error)) from error


def _cmd_catalog_bundle_build(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.catalog.bundles import build_bundle
    from pyxsd.catalog.formulas import resolve_formula

    if args.allow_network:
        raise _UsageError("catalog bundle build is offline-only; remove --allow-network")
    record = _resolve_record(ctx, args.formula)
    if not isinstance(record, FormulaRecord):
        raise _UsageError(f"{args.formula} is not a formula record")
    from pyxsd.catalog.formulas import _select_route_transports

    resolved = resolve_formula(ctx.catalog(), record)
    transforms = _formula_transform_selection(ctx, record, args.transform)
    transports = _select_route_transports(
        ctx.catalog(),
        resolved,
        transforms,
        providers=ctx.providers(),
        policy=ctx.catalog_policy(),
    )
    index = build_bundle(
        resolved,
        ctx.store(),
        Path(args.output),
        catalog=ctx.catalog(),
        transforms=transforms,
        transports=transports,
    )
    if args.json:
        _emit(asdict(index))
    else:
        print(f"bundle: {index.formula}")
        print(f"output: {args.output}")
        print(f"records: {len(index.records)}")
        print(f"resources: {len(index.resources)}")
    return 0


def _cmd_catalog_import(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.catalog.bundles import import_bundle

    if args.allow_network:
        raise _UsageError("catalog import is offline-only; remove --allow-network")
    ctx.ensure_cache_dirs()
    report = import_bundle(Path(args.path), catalog=ctx.catalog(), store=ctx.store())
    if args.json:
        _emit(asdict(report))
    else:
        print(f"imported bundle: {report.formula}")
        print(
            f"resources: {len(report.resources)} imported={len(report.imported)} "
            f"existing={len(report.existing)}"
        )
        for resource_id in report.imported:
            print(f"imported {resource_id}")
        for resource_id in report.existing:
            print(f"existing {resource_id}")
    return 0


def _cmd_catalog_install(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.catalog.bundles import install_bundle
    from pyxsd.catalog.formulas import resolve_formula

    if not args.allow_network:
        raise _UsageError("catalog install requires --allow-network to download a release bundle")
    record = _resolve_record(ctx, args.formula)
    if not isinstance(record, FormulaRecord):
        raise _UsageError(f"{args.formula} is not a formula record")
    resolved = resolve_formula(ctx.catalog(), record)
    policy = ctx.catalog_policy()
    ctx.ensure_cache_dirs()
    report = install_bundle(resolved, catalog=ctx.catalog(), store=ctx.store(), policy=policy)
    if args.json:
        _emit(asdict(report))
    else:
        print(f"installed bundle: {report.formula}")
        print(
            f"resources: {len(report.resources)} imported={len(report.imported)} "
            f"existing={len(report.existing)}"
        )
        for resource_id in report.imported:
            print(f"imported {resource_id}")
        for resource_id in report.existing:
            print(f"existing {resource_id}")
    return 0


def _read_lock(path_text: str):
    from pyxsd.catalog.lock import CatalogLock

    return CatalogLock.from_json(Path(path_text).read_text(encoding="utf-8"))


def _lock_change_dicts(changes) -> list[dict[str, Any]]:
    return [
        {
            "pointer": change.pointer,
            "kind": change.kind,
            "before": change.before,
            "after": change.after,
        }
        for change in changes
    ]


def _cmd_lock_create(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.catalog.lock import CatalogLock, select_lock
    from pyxsd.catalog.records import FormulaRecord

    lock_path = Path(args.lock)
    if lock_path.exists():
        raise _CliError(
            "lock-exists",
            f"lock file already exists: {lock_path}",
            exit_code=3,
            remediation="Remove the existing lock file or run 'catalog lock update' to refresh it.",
        )
    catalog = ctx.catalog()
    record = _resolve_record(ctx, args.refs[0])
    if not isinstance(record, (ProfileRecord, FormulaRecord)):
        raise _UsageError("the first REF for 'catalog lock create' must be a profile or a formula")
    if args.transform and not isinstance(record, FormulaRecord):
        raise _UsageError("--transform requires a formula selection")
    transforms = (
        _formula_transform_selection(ctx, record, args.transform)
        if isinstance(record, FormulaRecord)
        else ()
    )
    # Selection problems are argument errors in every surface; a formula that
    # does not resolve is a catalog problem and keeps its own diagnostic.
    try:
        target = select_lock(catalog, record)
    except ValueError as error:
        raise _UsageError(str(error)) from error
    views = _fetch_views(ctx, args.refs[1:], mutate=True) if len(args.refs) > 1 else ()
    view_ids = {str(view.record_id) for view in views}
    aliases = [
        key
        for key, target in sorted(catalog.aliases.items())
        if target == str(record.id) or target in view_ids
    ]
    selection_options: dict[str, Any] = {}
    if isinstance(record, FormulaRecord):
        selection_options = {"providers": ctx.providers(), "policy": ctx.catalog_policy()}
    lock = CatalogLock._record_selection(
        catalog,
        target,
        aliases,
        None,
        views,
        transforms=transforms,
        **selection_options,
    )
    lock_path.write_text(lock.to_json(), encoding="utf-8")
    locked = sorted(json.loads(lock.to_json())["resources"])
    if isinstance(record, FormulaRecord):
        selection = {
            "formula": str(record.id),
            "transforms": [str(item.id) for item in transforms],
        }
        summary = f"formula={record.id} transforms={','.join(selection['transforms'])}"
    else:
        selection = {"profile": str(record.id)}
        summary = f"profile={record.id}"
    if args.json:
        _emit(
            {"lock": str(lock_path), **selection, "resources": locked, "lock_json": lock.to_json()}
        )
    else:
        print(f"created {lock_path} {summary} resources={len(locked)}")
    return 0


def _cmd_lock_verify(ctx: _Context, args: argparse.Namespace) -> int:
    if args.allow_network:
        raise _UsageError("catalog lock verify is offline-only; remove --allow-network")
    lock = _read_lock(args.lock)
    changes = lock.verify(ctx.catalog())
    if lock.version == 1:
        lock.resolve(ctx.catalog(), policy=ctx.catalog_policy())
    if args.json:
        _emit({"lock": args.lock, "changes": _lock_change_dicts(changes)})
    else:
        print(f"lock ok: {args.lock} changes={len(changes)}")
    return 0


def _cmd_lock_update(ctx: _Context, args: argparse.Namespace) -> int:
    lock = _read_lock(args.lock)
    if lock.version == 1 and not args.refs and json.loads(lock.to_json())["resources"]:
        raise _UsageError("the following arguments are required: REF")
    views = _fetch_views(ctx, args.refs, mutate=True) if args.refs else ()
    updated = lock.update(ctx.catalog(), resources=views)
    Path(args.lock).write_text(updated.lock.to_json(), encoding="utf-8")
    changes = _lock_change_dicts(updated.changes)
    if args.json:
        _emit({"lock": args.lock, "changes": changes, "lock_json": updated.lock.to_json()})
    else:
        print(f"updated {args.lock} changes={len(changes)}")
        for change in updated.changes:
            print(f"  {change.pointer} {change.kind}")
    return 0


# ---------------------------------------------------------------------------
# providers commands


def _cmd_providers_list(ctx: _Context, args: argparse.Namespace) -> int:
    catalog = ctx.catalog()
    registry = ctx.providers()
    records = sorted(
        (record for record in catalog.records.values() if isinstance(record, ProviderRecord)),
        key=lambda record: str(record.id),
    )
    entries = []
    for record in records:
        probe = registry.probe(record)
        entries.append({"record": _record_dict(record), "probe": _probe_dict(probe)})
    if args.json:
        _emit({"providers": entries, "total": len(entries)})
    else:
        for entry in entries:
            probe = entry["probe"]
            print(
                f"{entry['record']['id']} available={probe['available']} "
                f"capabilities={','.join(probe['capabilities'])}"
            )
            if probe["remediation"] is not None:
                print(f"  remediation: {probe['remediation']['summary']}")
    return 0


def _cmd_providers_show(ctx: _Context, args: argparse.Namespace) -> int:
    record = _resolve_record(ctx, args.ref)
    if not isinstance(record, ProviderRecord):
        raise _UsageError(f"{args.ref} is not a provider record")
    probe = _probe_dict(ctx.providers().probe(record))
    if args.json:
        _emit({"record": _record_dict(record), "probe": probe})
    else:
        print(
            f"{record.id} available={probe['available']} capabilities={','.join(probe['capabilities'])}"
        )
        if probe["remediation"] is not None:
            print(f"  remediation: {probe['remediation']['summary']}")
    return 0


# ---------------------------------------------------------------------------
# pipeline shared helpers


def _catalog_ref(text: str, catalog) -> CatalogRef | None:
    if text.startswith("catalog:"):
        return CatalogRef.parse(text)
    if "@" in text and "/" in text:
        namespaces = {record.namespace for record in catalog.records.values()}
        if len(namespaces) == 1:
            return CatalogRef.parse(text, next(iter(namespaces)))
        raise _CliError(
            "ambiguous-namespace",
            f"relative reference {text!r} is ambiguous across catalog namespaces",
            exit_code=2,
            remediation="Pass a full catalog: reference naming one namespace.",
        )
    return None


def _format_ref(record: FormatRecord):
    from pyxsd.pipeline.values import FormatRef

    return FormatRef(
        record.media_type or "application/octet-stream",
        catalog_id=str(record.id),
        representation=record.representation,
    )


def _format_from_text(ctx: _Context, text: str):
    catalog = ctx.catalog()
    ref = _catalog_ref(text, catalog)
    if ref is not None:
        record = catalog.resolve(ref)
        if not isinstance(record, FormatRecord):
            raise _UsageError(f"{text} is not a format record")
        return _format_ref(record)
    matches = [
        record
        for record in catalog.records.values()
        if isinstance(record, FormatRecord) and (record.media_type or "") == text.strip().lower()
    ]
    if len(matches) == 1:
        return _format_ref(matches[0])
    if len(matches) > 1:
        ids = ", ".join(sorted(str(record.id) for record in matches))
        raise _CliError(
            "ambiguous-format",
            f"media type {text!r} matches multiple catalog formats: {ids}",
            exit_code=2,
            remediation="Pass a full catalog format reference such as "
            "catalog:<namespace>/format/<name>@<revision>.",
        )
    from pyxsd.pipeline.values import FormatRef

    return FormatRef(text.strip().lower())


def _profile_ref(ctx: _Context, text: str) -> CatalogRef:
    ref = _catalog_ref(text, ctx.catalog())
    if ref is None:
        raise _UsageError(
            "--profile expects a catalog reference such as catalog:<namespace>/profile/<name>@<revision>"
        )
    return ref


def _settings(args: argparse.Namespace, default: str):
    from pyxsd.associations.model import AssociationSettings, HintMode

    return AssociationSettings(
        hints=HintMode(args.hints or default),
        group=args.group,
        allow_document_catalogs=bool(args.allow_document_catalogs),
    )


def _load_document(ctx: _Context, text: str, declared):
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.xdm import as_xdm
    from pyxsd.xdm.nodes import XdmDocument

    path = Path(text)
    data = path.read_bytes()
    base = ctx.args.base_uri or path.absolute().as_uri()
    source = SourceRef(text, base, sha256(data).hexdigest())
    if declared is not None and declared.representation == "binary":
        return PipelineDocument(as_xdm(data), declared, provenance=DocumentProvenance(source))
    try:
        tree = XdmDocument.parse(BytesIO(data), document_uri=base, base_uri=base)
    except Exception:
        if data.lstrip()[:1] == b"<":
            raise
        fallback = declared or FormatRef("application/octet-stream", representation="binary")
        return PipelineDocument(as_xdm(data), fallback, provenance=DocumentProvenance(source))
    fmt = declared or FormatRef("application/xml", representation="xdm-document")
    return PipelineDocument((tree,), fmt, provenance=DocumentProvenance(source))


def _select_source(ctx: _Context, pipeline, document, declared):
    if declared is not None:
        return declared
    inspection = pipeline.inspect(document)
    candidates = inspection.formats.candidates
    if not candidates:
        raise _CliError(
            "format-not-detected",
            "no catalog format record matches the input document",
            exit_code=3,
            remediation="Pass --format REF with an explicit catalog format, "
            "or declare matching format records in the catalog.",
        )
    if inspection.formats.ambiguous:
        raise _AmbiguousFormat(asdict(present_inspection(inspection)))
    return inspection.select(candidates[0].candidate_id)


def _association_program(ctx: _Context, document, profile, settings):
    from pyxsd.associations.compiler import AssociationCompiler

    return AssociationCompiler(
        catalog=ctx.catalog(),
        verified_store=ctx.store(),
        resource_policy=ctx.catalog_policy(),
    ).compile(document, profile=profile, settings=settings)


def _resolved_profile(ctx: _Context, text: str):
    from pyxsd.catalog.overlays import ProfileOverlay

    record = ctx.catalog().resolve(_profile_ref(ctx, text))
    if not isinstance(record, ProfileRecord):
        raise _UsageError(f"{text} is not a profile record")
    return ProfileOverlay(str(record.id), (), overlay_id="pipeline").apply(record)


# ---------------------------------------------------------------------------
# pipeline inspect / routes / compile


def _cmd_pipeline_inspect(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd.associations.model import AssociationSettings, HintMode
    from pyxsd.pipeline.facade import Pipeline

    hints = args.hints or "inspect"
    if hints not in ("off", "inspect"):
        raise _UsageError(
            "pipeline inspect accepts --hints off or --hints inspect (INSPECT mode); "
            "enabled hints resolve resources and belong to pipeline routes, run, or compile"
        )
    declared = _format_from_text(ctx, args.format) if args.format is not None else None
    document = _load_document(ctx, args.input, declared)
    pipeline = Pipeline(catalog=ctx.catalog())
    inspection = pipeline.inspect(
        document,
        source_format=declared,
        association_settings=AssociationSettings(hints=HintMode(hints), group=args.group),
    )
    dto = present_inspection(inspection)
    if args.json:
        _emit(asdict(dto))
    else:
        print(f"source: {dto.source.source_id}")
        for candidate in dto.candidates:
            label = candidate.record_id or candidate.format.media_type
            print(f"  {candidate.candidate_id} {label} score={candidate.score}")
        if dto.selected is not None:
            print(f"selected: {dto.selected.candidate.candidate_id}")
        elif dto.ambiguous:
            print("ambiguous: select a format explicitly with --format REF")
        assert dto.associations is not None
        print(f"associations: {dto.associations.total_associations}")
    return 0


def _routes_human(payload: dict[str, Any]) -> None:
    if payload["omitted_available"] or payload["omitted_blocked"]:
        print(
            f"omitted routes: {payload['omitted_available']} available, "
            f"{payload['omitted_blocked']} blocked"
        )
    # Structurally ineligible routes are blocked, but their reasons are not
    # setup blockers, so they get their own section and label.
    ineligible = [route for route in payload["blocked"] if route["eligibility"] == "ineligible"]
    blocked = [route for route in payload["blocked"] if route["eligibility"] != "ineligible"]
    for label, routes, reason in (
        ("available", payload["available"], "remediation"),
        ("blocked", blocked, "remediation"),
        ("ineligible", ineligible, "structural"),
    ):
        print(f"{label} routes: {len(routes)}")
        for route in routes:
            steps = " -> ".join(step["transform_id"] for step in route["steps"])
            print(f"  {route['id']}: {steps}")
            if route["formula_id"] is not None:
                print(f"    formula: {route['formula_id']}")
            formats = " -> ".join(
                item.get("catalog_id") or item["media_type"]
                for item in route.get("intermediate_formats", ())
            )
            print(f"    formats: {formats}")
            transports = route.get("step_transports", ())
            for index, step in enumerate(route["steps"]):
                transport = transports[index] if index < len(transports) else "unspecified"
                requirements = ", ".join(step.get("requirement_ids", ())) or "none"
                print(f"    step {step['transform_id']} ({transport}) requirements: {requirements}")
            for item in route["remediation"]:
                print(f"    {reason}: {item['summary']}")


def _extension_policy(args: argparse.Namespace):
    from pyxsd.operations_cli import policy_from_args

    try:
        return policy_from_args(args, default_policy=False)
    except ValueError as error:
        raise _UsageError(str(error)) from error


def _cmd_pipeline_routes(ctx: _Context, args: argparse.Namespace) -> int:
    policy = _extension_policy(args)
    pipeline = ctx.pipeline()
    declared = _format_from_text(ctx, args.format) if args.format is not None else None
    document = _load_document(ctx, args.input, declared)
    source = _select_source(ctx, pipeline, document, declared)
    target = _format_from_text(ctx, args.to)
    profile = _profile_ref(ctx, args.profile) if args.profile is not None else None
    routes = pipeline.routes(
        document,
        target,
        source=source,
        profile=profile,
        association_settings=_settings(args, "off"),
        extension_policy=policy,
        **_formula_filters(ctx, args),
    )
    payload = asdict(present_routes(routes))
    if args.json:
        _emit(payload)
    else:
        _routes_human(payload)
    return 0


def _formula_filters(ctx: _Context, args: argparse.Namespace) -> dict[str, CatalogRef | str | None]:
    text = args.formula
    return {"formula": None if text is None else _catalog_ref(text, ctx.catalog()) or text}


def _cmd_pipeline_compile(ctx: _Context, args: argparse.Namespace) -> int:
    policy = _extension_policy(args)
    pipeline = ctx.pipeline()
    document = _load_document(ctx, args.input, None)
    if policy is not None and args.nvdl is not None:
        raise _UsageError("extension policy options cannot be combined with --nvdl")
    if policy is not None and (
        args.association or (args.hints or "off") in ("additive", "document")
    ):
        raise _UsageError(
            "extension policy options require a catalog profile compiled with --profile"
        )
    if args.nvdl is not None:
        if args.hints in ("additive", "document"):
            raise _UsageError("--hints additive|document cannot be combined with --nvdl")
        from pyxsd.nvdl import compile as nvdl_compile

        program = nvdl_compile(
            args.nvdl,
            resource_policy=ctx.catalog_policy(),
            catalog=ctx.catalog(),
            resource_store=ctx.store(),
        )
        plan = pipeline.compile(program, document=document)
    elif args.association:
        hints = args.hints or "document"
        if hints != "document":
            raise _UsageError(
                "--association is shorthand for --hints document and cannot be "
                "combined with a different --hints mode"
            )
        program = _association_program(ctx, document, None, _settings(args, "document"))
        plan = pipeline.compile(program, document=document)
    elif (args.hints or "off") in ("additive", "document"):
        program = _association_program(
            ctx, document, _resolved_profile(ctx, args.profile), _settings(args, "off")
        )
        plan = pipeline.compile(program, document=document)
    else:
        plan = pipeline.compile(
            _profile_ref(ctx, args.profile),
            document=document,
            extension_policy=policy,
        )
    payload = asdict(present_plan(plan))
    if args.json:
        _emit(payload)
    else:
        print(f"plan: {payload['identity']}")
        print(f"terminal: {payload['terminal']}")
        print(f"nodes: {payload['total_nodes']}")
        for node in payload["nodes"]:
            print(f"  {node['id']} ({node['kind']})")
    return 0


# ---------------------------------------------------------------------------
# pipeline run


def _parse_destinations(values: Sequence[str], overwrite: bool) -> list[tuple[str, Path]]:
    parsed: list[tuple[str, Path]] = []
    seen_names: set[str] = set()
    seen_paths: set[str] = set()
    for value in values:
        name, separator, path_text = value.partition("=")
        if not separator or not name or not path_text:
            raise _UsageError(f"--output expects NAME=PATH, got {value!r}")
        if name in seen_names:
            raise _UsageError(f"duplicate --output name {name!r}")
        if path_text in seen_paths:
            raise _UsageError(f"duplicate --output path {path_text!r}")
        seen_names.add(name)
        seen_paths.add(path_text)
        parsed.append((name, Path(path_text)))
    for _name, path in parsed:
        if path.is_dir():
            raise _CliError(
                "destination-is-directory",
                f"output destination is a directory: {path}",
                exit_code=3,
                remediation="Choose a file path for --output, not a directory.",
            )
        if path.exists() and not overwrite:
            raise _CliError(
                "destination-exists",
                f"output destination already exists: {path}",
                exit_code=3,
                remediation="Pass --overwrite to replace it or choose a different --output path.",
            )
        if not path.parent.exists():
            raise _CliError(
                "destination-parent-missing",
                f"output destination parent directory does not exist: {path.parent}",
                exit_code=3,
                remediation="Create the parent directory or choose an --output path inside an existing directory.",
            )
    return parsed


def _formats_match(left, right) -> bool:
    if left.catalog_id is not None and right.catalog_id is not None:
        return left.catalog_id == right.catalog_id
    if left.media_type != right.media_type:
        return False
    return (
        left.representation is None
        or right.representation is None
        or left.representation == right.representation
    )


def _chain_output_format(ctx: _Context, ref_text: str):
    try:
        record = ctx.catalog().resolve(ref_text)
    except Exception:
        return None
    if not isinstance(record, TransformRecord):
        return None
    return _format_ref(ctx.catalog().resolve(record.output))


def _precheck_chain_output(ctx: _Context, transforms: Sequence[str], target) -> None:
    output = _chain_output_format(ctx, transforms[-1])
    if output is not None and not _formats_match(output, target):
        raise _CliError(
            "output-mismatch",
            f"the transform chain ends at {output.catalog_id or output.media_type}, "
            f"not the requested --to target {target.catalog_id or target.media_type}",
            exit_code=3,
            remediation="Run 'pipeline routes' for the requested target or adjust "
            "--to/--transform so the chain ends at the target format.",
        )


def _write_output(document, name: str, path: Path) -> dict[str, Any]:
    from pyxsd.pipeline.adapters import AdapterContext
    from pyxsd.pipeline.sinks import BinaryFileSink, FileDestination, XmlFileSink

    representation = document.format.representation
    if representation == "binary":
        sink: Any = BinaryFileSink()
    elif representation == "xdm-document":
        sink = XmlFileSink()
    else:
        raise _CliError(
            "output-representation-unsupported",
            f"cannot write a {representation!r} document to {path}",
            exit_code=3,
            remediation="Transform to a binary or xdm-document format before writing output.",
        )
    context = AdapterContext(
        f"pipeline.output.{name}",
        provenance=document.provenance,
        destination_key=name,
    )
    receipt = sink.write(document, FileDestination(path), context)
    return {
        "name": name,
        "path": str(path),
        "bytes": receipt.bytes_written,
        "media_type": receipt.media_type,
    }


def _cmd_pipeline_run(ctx: _Context, args: argparse.Namespace) -> int:
    policy = _extension_policy(args)
    if policy is not None and args.transform:
        raise _UsageError("extension policy options cannot be combined with --transform")
    if args.route is not None and args.transform:
        raise _UsageError(
            "--route and --transform are mutually exclusive execution choices; pass exactly one"
        )
    if args.transform and args.formula is not None:
        raise _UsageError("--formula is a route filter, not a --transform option")
    destinations = _parse_destinations(args.output, bool(args.overwrite))
    pipeline = ctx.pipeline()
    declared = _format_from_text(ctx, args.format) if args.format is not None else None
    document = _load_document(ctx, args.input, declared)
    source = _select_source(ctx, pipeline, document, declared)
    target = _format_from_text(ctx, args.to)
    profile = _profile_ref(ctx, args.profile) if args.profile is not None else None
    settings = _settings(args, "off")
    filters = _formula_filters(ctx, args)
    if args.route is None and not args.transform:
        routes = pipeline.routes(
            document,
            target,
            source=source,
            profile=profile,
            association_settings=settings,
            extension_policy=policy,
            **filters,
        )
        raise _AmbiguousRoute(asdict(present_routes(routes)))
    if args.route is not None:
        candidate = pipeline._select_route(
            args.route,
            document,
            target,
            source=source,
            profile=profile,
            association_settings=settings,
            extension_policy=policy,
            **filters,
        )
        if candidate.formula_id is None:
            ctx.ensure_cache_dirs()
        result = pipeline.run_route(candidate, document, extension_policy=policy)
    else:
        ctx.ensure_cache_dirs()
        _precheck_chain_output(ctx, list(args.transform), target)
        result = pipeline.run_transforms(
            document,
            list(args.transform),
            source=source,
            profile=profile,
            association_settings=settings,
        )
    dto = present_result(result)
    payload = asdict(dto)
    if dto.validity == "invalid":
        if args.json:
            _emit({"result": payload, "outputs": []})
        else:
            print("validity: invalid")
            assert dto.provenance is not None
            print(f"route: {dto.provenance.route_id}")
        return 1
    outputs = [_write_output(result.final_document, name, path) for name, path in destinations]
    if args.json:
        _emit({"result": payload, "outputs": outputs})
    else:
        print("validity: valid" if dto.validity == "valid" else f"validity: {dto.validity}")
        assert dto.provenance is not None
        print(f"route: {dto.provenance.route_id}")
        if dto.provenance.formula_id is not None:
            print(f"formula: {dto.provenance.formula_id}")
            print(f"transforms: {' -> '.join(dto.provenance.transform_ids)}")
            print(f"transports: {', '.join(dto.provenance.step_transports)}")
        for output in outputs:
            print(f"{output['name']}: {output['path']} ({output['bytes']} bytes)")
    return 0


# ---------------------------------------------------------------------------
# parser and entry point


def _add_pipeline_hints(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--hints",
        choices=_HINTS,
        default=None,
        metavar="off|inspect|additive|document",
        help="Association hint mode (default: off; inspect defaults to inspect)",
    )
    parser.add_argument(
        "--allow-document-catalogs",
        action="store_true",
        help="Honor document-authored catalog hints (enabled hints only)",
    )


def _validate_remote_options(args: argparse.Namespace) -> None:
    """Reject malformed remote-origin and response-budget values as usage errors."""
    from pyxsd.remote import RemoteLimits, _allowed_origin

    if args.max_response_bytes is not None:
        ceiling = RemoteLimits().closure_bytes
        if args.max_response_bytes > ceiling:
            raise _UsageError(
                f"--max-response-bytes {args.max_response_bytes} exceeds the remote "
                f"closure budget of {ceiling} bytes"
            )
    for origin in args.allow_origins or ():
        try:
            _allowed_origin(origin)
        except ValueError as error:
            raise _UsageError(f"--allow-origin: {error}") from error


def _build_parser() -> argparse.ArgumentParser:
    parent = _Parser(add_help=False, allow_abbrev=False)
    parent.add_argument(
        "--catalog",
        dest="catalog_paths",
        action="append",
        default=[],
        metavar="PATH",
        help="Catalog manifest file or directory; repeatable",
    )
    parent.add_argument(
        "--installed-catalogs",
        action="store_true",
        help="Include installed catalogs alongside explicitly supplied manifests",
    )
    parent.add_argument(
        "--catalog-override",
        dest="catalog_overrides",
        action="append",
        default=[],
        metavar="FULL_ID",
        help="Select the local definition of a full catalog ID; repeatable, requires --catalog",
    )
    parent.add_argument("--cache-root", metavar="PATH", help="Verified resource cache root")
    parent.add_argument(
        "--max-source-bytes",
        type=_positive_bytes,
        metavar="BYTES",
        help="Maximum source resource bytes; positive integer (default: library limit)",
    )
    parent.add_argument(
        "--max-member-bytes",
        type=_positive_bytes,
        metavar="BYTES",
        help="Maximum bytes in one ZIP member; positive integer (default: library limit)",
    )
    parent.add_argument(
        "--max-response-bytes",
        type=_positive_bytes,
        dest="max_response_bytes",
        default=None,
        metavar="BYTES",
        help="Remote response byte budget for one downloaded resource",
    )
    parent.add_argument(
        "--allow-origin",
        action="append",
        dest="allow_origins",
        default=None,
        metavar="ORIGIN",
        help="Authorize cross-origin remote retrieval to ORIGIN (repeatable)",
    )
    parent.add_argument("--group", metavar="GROUP", help="Association group selection")
    parent.add_argument("--base-uri", metavar="URI", help="Document base URI override")
    network = parent.add_mutually_exclusive_group()
    network.add_argument(
        "--allow-network", action="store_true", help="Allow remote resource retrieval"
    )
    network.add_argument(
        "--offline", action="store_true", help="Serve only local and cached resources"
    )
    parent.add_argument("--json", action="store_true", help="Emit bounded JSON")

    root = _Parser(
        prog="pyxsd",
        allow_abbrev=False,
        description="Catalog, provider, and pipeline commands.",
    )
    commands = root.add_subparsers(dest="command", required=True, parser_class=_Parser)

    catalog = commands.add_parser("catalog", help="Inspect and maintain catalogs")
    catalog_commands = catalog.add_subparsers(
        dest="catalog_command", required=True, parser_class=_Parser
    )

    def leaf(parser_class_parser, handler):
        parser_class_parser.set_defaults(handler=handler)
        return parser_class_parser

    list_parser = leaf(
        catalog_commands.add_parser("list", parents=[parent], help="List catalog records"),
        _cmd_catalog_list,
    )
    list_parser.add_argument(
        "--kind",
        choices=[kind.value for kind in CatalogKind],
        default=None,
        metavar="KIND",
        help="Only list records of this kind",
    )
    from pyxsd import operations_cli as operation_cli

    operation_cli._add_policy_options(list_parser)
    show_parser = leaf(
        catalog_commands.add_parser("show", parents=[parent], help="Show one record"),
        _cmd_catalog_show,
    )
    show_parser.add_argument("ref", metavar="REF")
    operation_cli._add_policy_options(show_parser)
    info_parser = leaf(
        catalog_commands.add_parser(
            "info", parents=[parent], help="Describe declared formula setup"
        ),
        _cmd_catalog_setup,
    )
    info_parser.add_argument("formula", nargs="?", metavar="REF")
    info_parser.add_argument("--formula", dest="formula_option", metavar="REF")
    check_parser = leaf(
        catalog_commands.add_parser("check", parents=[parent], help="Check formula setup offline"),
        _cmd_catalog_setup,
    )
    check_parser.add_argument("formula", nargs="?", metavar="REF")
    check_parser.add_argument("--formula", dest="formula_option", metavar="REF")
    check_parser.add_argument("--transport", choices=("in-process", "cli", "runner", "http"))
    leaf(
        catalog_commands.add_parser(
            "fetch", parents=[parent], help="Fetch resources into the cache"
        ),
        _cmd_catalog_fetch,
    ).add_argument("refs", nargs="+", metavar="REF")
    leaf(
        catalog_commands.add_parser("verify", parents=[parent], help="Verify resources offline"),
        _cmd_catalog_verify,
    ).add_argument("refs", nargs="+", metavar="REF")

    bundle = catalog_commands.add_parser("bundle", help="Build verified content bundles")
    bundle_commands = bundle.add_subparsers(
        dest="bundle_command", required=True, parser_class=_Parser
    )
    build_bundle_parser = leaf(
        bundle_commands.add_parser(
            "build", parents=[parent], help="Build a formula content bundle offline"
        ),
        _cmd_catalog_bundle_build,
    )
    build_bundle_parser.add_argument("formula", metavar="REF")
    build_bundle_parser.add_argument("--output", required=True, metavar="PATH")
    build_bundle_parser.add_argument(
        "--transform",
        action="append",
        default=[],
        metavar="REF",
        help="Selected route transform; repeatable in execution order",
    )
    leaf(
        catalog_commands.add_parser(
            "import", parents=[parent], help="Import a verified content bundle offline"
        ),
        _cmd_catalog_import,
    ).add_argument("path", metavar="PATH")
    leaf(
        catalog_commands.add_parser(
            "install",
            parents=[parent],
            help="Install a version-matched release bundle for one formula",
        ),
        _cmd_catalog_install,
    ).add_argument("formula", metavar="REF")

    lock = catalog_commands.add_parser("lock", help="Create and verify catalog locks")
    lock_commands = lock.add_subparsers(dest="lock_command", required=True, parser_class=_Parser)
    create_parser = leaf(
        lock_commands.add_parser("create", parents=[parent], help="Create a lock file"),
        _cmd_lock_create,
    )
    create_parser.add_argument("lock", metavar="LOCK")
    create_parser.add_argument("refs", nargs="+", metavar="REF")
    create_parser.add_argument(
        "--transform",
        action="append",
        default=[],
        metavar="REF",
        help="Selected route transform; repeatable in execution order, requires a formula",
    )
    verify_lock_parser = leaf(
        lock_commands.add_parser("verify", parents=[parent], help="Verify a lock file"),
        _cmd_lock_verify,
    )
    verify_lock_parser.add_argument("lock", metavar="LOCK")
    update_parser = leaf(
        lock_commands.add_parser("update", parents=[parent], help="Refresh a lock file"),
        _cmd_lock_update,
    )
    update_parser.add_argument("lock", metavar="LOCK")
    update_parser.add_argument("refs", nargs="*", metavar="REF")

    providers = commands.add_parser("providers", help="Probe provider adapters")
    provider_commands = providers.add_subparsers(
        dest="providers_command", required=True, parser_class=_Parser
    )
    leaf(
        provider_commands.add_parser("list", parents=[parent], help="List providers and probes"),
        _cmd_providers_list,
    )
    leaf(
        provider_commands.add_parser("show", parents=[parent], help="Show one provider probe"),
        _cmd_providers_show,
    ).add_argument("ref", metavar="REF")

    pipeline = commands.add_parser("pipeline", help="Inspect, route, compile, and run documents")
    pipeline_commands = pipeline.add_subparsers(
        dest="pipeline_command", required=True, parser_class=_Parser
    )

    inspect_parser = leaf(
        pipeline_commands.add_parser("inspect", parents=[parent], help="Inspect a document"),
        _cmd_pipeline_inspect,
    )
    inspect_parser.add_argument("input", metavar="INPUT")
    inspect_parser.add_argument("--format", metavar="REF", help="Explicit source format reference")
    inspect_parser.add_argument(
        "--hints",
        choices=_HINTS,
        default=None,
        metavar="off|inspect|additive|document",
        help="Association hint mode (default: inspect)",
    )
    inspect_parser.set_defaults(allow_document_catalogs=False)

    routes_parser = leaf(
        pipeline_commands.add_parser("routes", parents=[parent], help="List typed routes"),
        _cmd_pipeline_routes,
    )
    routes_parser.add_argument("input", metavar="INPUT")
    routes_parser.add_argument(
        "--to", required=True, metavar="FORMAT", help="Target format reference"
    )
    routes_parser.add_argument("--format", metavar="REF", help="Explicit source format reference")
    routes_parser.add_argument("--profile", metavar="REF", help="Profile catalog reference")
    _add_pipeline_hints(routes_parser)

    compile_parser = leaf(
        pipeline_commands.add_parser("compile", parents=[parent], help="Compile a plan"),
        _cmd_pipeline_compile,
    )
    compile_parser.add_argument("input", metavar="INPUT")
    source_group = compile_parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--profile", metavar="REF", help="Profile catalog reference")
    source_group.add_argument(
        "--association",
        action="store_true",
        help="Compile the document-derived association program (DOCUMENT hints)",
    )
    source_group.add_argument("--nvdl", metavar="FILE", help="NVDL script file")
    _add_pipeline_hints(compile_parser)

    run_parser = leaf(
        pipeline_commands.add_parser("run", parents=[parent], help="Run one selected route"),
        _cmd_pipeline_run,
    )
    run_parser.add_argument("input", metavar="INPUT")
    run_parser.add_argument("--route", metavar="ID", help="Route ID from 'pipeline routes'")
    run_parser.add_argument(
        "--transform",
        action="append",
        default=[],
        metavar="REF",
        help="Exact transform catalog reference; repeatable, in execution order",
    )
    run_parser.add_argument("--to", required=True, metavar="FORMAT", help="Target format reference")
    run_parser.add_argument("--format", metavar="REF", help="Explicit source format reference")
    run_parser.add_argument("--profile", metavar="REF", help="Profile catalog reference")
    for route_parser in (routes_parser, run_parser):
        route_parser.add_argument("--formula", metavar="REF", help="Filter by formula reference")
    run_parser.add_argument(
        "--output",
        action="append",
        required=True,
        metavar="NAME=PATH",
        help="Explicit output destination; repeatable",
    )
    run_parser.add_argument(
        "--overwrite", action="store_true", help="Replace existing output files"
    )
    _add_pipeline_hints(run_parser)
    for extension_parser in (routes_parser, compile_parser, run_parser):
        operation_cli._add_policy_options(extension_parser)

    operations = commands.add_parser("operations", help="Inspect and call published operations")
    operation_commands = operations.add_subparsers(
        dest="operations_command", required=True, parser_class=_Parser
    )
    describe_parser = leaf(
        operation_commands.add_parser(
            "describe", parents=[parent], help="Describe published operations and rules"
        ),
        operation_cli._cmd_operations_describe,
    )
    call_parser = leaf(
        operation_commands.add_parser(
            "call", parents=[parent], help="Call one published operation"
        ),
        operation_cli._cmd_operations_call,
    )
    for operation_parser, input_required in ((describe_parser, False), (call_parser, True)):
        operation_parser.add_argument(
            "input", nargs=None if input_required else "?", metavar="INPUT"
        )
        operation_parser.add_argument(
            "--target", required=True, metavar="REF", help="Catalog schema or format target"
        )
        operation_parser.add_argument("--select", metavar="PATH", help="XML occurrence path")
        operation_parser.add_argument(
            "--pointer",
            dest="pointers",
            action="append",
            default=[],
            metavar="POINTER",
            help="Native RFC 6901 pointer; repeatable",
        )
        operation_parser.add_argument(
            "--many", action="store_true", help="Allow zero or many matching occurrences"
        )
        operation_parser.add_argument("--operation", metavar="ID", help="Published operation ID")
        operation_parser.add_argument(
            "--arg",
            dest="arguments",
            action="append",
            default=[],
            metavar="NAME=VALUE",
            help="Named operation argument; repeatable",
        )
        operation_cli._add_policy_options(operation_parser)

    validate_parser = leaf(
        commands.add_parser(
            "validate",
            parents=[parent],
            help="Validate a document through a catalog target and selected rules",
        ),
        operation_cli._cmd_validate,
    )
    validate_parser.add_argument("input", metavar="INPUT")
    validate_parser.add_argument(
        "--target", required=True, metavar="REF", help="Catalog schema or format target"
    )
    validate_parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when the selected effective verdict is invalid",
    )
    operation_cli._add_policy_options(validate_parser)
    return root


def main(argv: Sequence[str]) -> int:
    """Run the ``pipeline``, ``catalog``, or ``providers`` command tree.

    ``argv`` includes the root command word (``pipeline``, ``catalog``, or
    ``providers``) as its first element. Returns 0 for success or help, 1
    for a completed invalid run, 2 for usage errors and ambiguous
    selections, and 3 for operational, resource, provider, and I/O
    failures.
    """
    arguments = list(argv)
    json_mode = "--json" in arguments
    parser = _build_parser()
    try:
        args = parser.parse_args(arguments)
        if args.catalog_overrides and not args.catalog_paths:
            raise _UsageError("--catalog-override requires --catalog")
        _validate_remote_options(args)
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 0
    except _UsageError as error:
        return _render_error(error, json_mode=json_mode)
    ctx = _Context(args)
    try:
        return int(args.handler(ctx, args))
    except _AmbiguousFormat as error:
        return _render_ambiguous_format(error, json_mode=bool(args.json))
    except _AmbiguousRoute as error:
        return _render_ambiguous_route(error, json_mode=bool(args.json))
    except _CliError as error:
        return _render_error(error, json_mode=bool(args.json))
    except Exception as error:
        return _render_error(error, json_mode=bool(args.json))
