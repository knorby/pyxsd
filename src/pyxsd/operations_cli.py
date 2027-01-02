"""Catalog-aware operation discovery, calls, validation and policy options.

Handlers reuse the shared operation service, catalog resolution and diagnostic
projection. Metadata inspection never executes a supplier or acquires a
resource; only calls and document validation bind the selected target.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.catalog.records import FormatRecord, ResourceRecord, SchemaRecord
from pyxsd.extension_policy import ExtensionPolicy
from pyxsd.extensions import Extensions
from pyxsd.operation_service import OperationItem
from pyxsd.operations import ExtensionInventory, ExtensionSelector
from pyxsd.pipeline.presentation import (
    ValidationReportDTO,
    _rule_location_dto,
    present_validation_report,
)

if TYPE_CHECKING:
    from pyxsd.catalog.extensions import ExtensionClaim
    from pyxsd.catalog.registry import Catalog
    from pyxsd.extension_validation import ExtensionValidation
    from pyxsd.pipeline.adapters import ValidationOutcome
    from pyxsd.pipeline_cli import _Context


def _json_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in sorted(value.items(), key=str)}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if hasattr(value, "__dataclass_fields__"):
        return {name: _json_value(getattr(value, name)) for name in value.__dataclass_fields__}
    return str(value)


def _selector_dict(selector: ExtensionSelector) -> dict[str, object]:
    return {
        "kind": selector.kind,
        "arguments": _json_value(selector.arguments),
        "label": selector._label(),
        "required": selector.required,
        "receiver": selector.receiver,
        "bindings": list(selector.bindings),
    }


def _policy_dict(policy: ExtensionPolicy) -> dict[str, object]:
    return {
        "operations": policy.operations,
        "extension_validation": policy.extension_validation,
        "collections": policy.collections
        if policy.collections == "defaults"
        else list(policy.collections),
        "operation_ids": list(policy.operation_ids),
        "rule_ids": list(policy.rule_ids),
        "exclude": list(policy.exclude),
    }


def _claim_dict(claim: ExtensionClaim, decision: Any = None) -> dict[str, object]:
    blocked = bool(getattr(decision, "blocked", False))
    reason = str(decision.reason) if blocked else claim.reason
    return {
        "collection": claim.collection,
        "target": str(claim.target),
        "binding": claim.binding,
        "supplier": claim.supplier,
        "implementation_revision": claim.implementation_revision,
        "default": claim.default,
        "selected": claim.selected,
        "status": claim.status,
        "reason": reason,
        "authorized": None if decision is None else bool(decision.authorized),
        "effective": None if decision is None else bool(decision.effective),
        "blocked": None if decision is None else blocked,
        "remediation": None if decision is None else decision.remediation,
        "operations_enabled": claim.operations_enabled,
        "validation_enabled": claim.validation_enabled,
        "requirements": [str(item) for item in claim.requirements],
        "source_id": claim.source_id,
        "provenance": _json_value(claim.provenance),
    }


def _decision_map(
    catalog: Catalog,
    record: SchemaRecord | FormatRecord,
    policy: ExtensionPolicy,
    binding: str | None = None,
) -> dict[str, Any]:
    try:
        resolution = catalog.extension_selection(
            record.id, extension_policy=policy, binding=binding
        )
    except CatalogDefinitionError:
        return {}
    return {decision.collection.key: decision for decision in resolution.claims}


def _claims_for(
    catalog: Catalog,
    record: SchemaRecord | FormatRecord,
    policy: ExtensionPolicy,
    binding: str | None = None,
) -> list[dict[str, object]]:
    decisions = _decision_map(catalog, record, policy, binding)
    inventory = catalog.methods_for(record.id, extension_policy=policy)
    return [_claim_dict(claim, decisions.get(claim.collection)) for claim in inventory.claims]


def _inventory_dict(
    inventory: ExtensionInventory,
    *,
    target: object,
    policy: ExtensionPolicy,
    decisions: Mapping[str, Any] | None = None,
) -> dict[str, object]:
    operations = []
    for spec in inventory.operations:
        collection = (
            inventory.selector_collections[spec.registration]
            if spec.registration < len(inventory.selector_collections)
            else None
        )
        operations.append(
            {
                "operation_id": spec.operation_id,
                "name": spec.name,
                "declaration": spec.declaration,
                "documentation": spec.documentation,
                "examples": list(spec.examples),
                "parameters": [
                    {
                        "name": parameter.name,
                        "required": parameter.required,
                        "default": parameter.default,
                        "contract": _json_value(parameter.contract),
                    }
                    for parameter in spec.parameters
                ],
                "result": _json_value(spec.result),
                "selector": _selector_dict(spec.selector),
                "collection": collection,
            }
        )
    rules = [
        {
            "qualified_id": rule.qualified_id,
            "local_id": rule.local_id,
            "collection": rule.collection,
            "revision": rule.revision,
            "requires": rule.requires,
            "selector": None if rule.selector is None else _selector_dict(rule.selector),
        }
        for rule in inventory.rules
    ]
    members = []
    for member in inventory.members:
        collection = (
            inventory.selector_collections[member.registration]
            if member.registration < len(inventory.selector_collections)
            else None
        )
        members.append(
            {
                "name": member.name,
                "declaration": member.declaration,
                "kind": member.kind,
                "selector": _selector_dict(member.selector),
                "collection": collection,
            }
        )
    return {
        "target": str(target),
        "policy": _policy_dict(policy),
        "operations": operations,
        "rules": rules,
        "members": members,
        "prerequisites": list(inventory.prerequisites),
        "claims": [
            _claim_dict(claim, None if decisions is None else decisions.get(claim.collection))
            for claim in inventory.claims
        ],
    }


def _issue_location(source: Any) -> Any:
    from pyxsd.locations import DataLocation, IssueLocation
    from pyxsd.pipeline.adapters import ValidationLocation

    if not isinstance(source, IssueLocation):
        return ValidationLocation(native=source)
    if isinstance(source, DataLocation):
        return ValidationLocation(pointer=source.pointer, native=source)
    return ValidationLocation(path=source.path, native=source)


def _present_report(report: Any) -> ValidationReportDTO:
    from pyxsd.pipeline.adapters import ValidationIssue as PipelineIssue
    from pyxsd.pipeline.adapters import ValidationReport as PipelineReport

    if isinstance(report, PipelineReport):
        return present_validation_report(report)
    converted = PipelineReport(
        PipelineIssue(
            issue.code,
            issue.message,
            location=_issue_location(issue.location),
            native=issue,
        )
        for issue in report
    )
    return present_validation_report(converted)


def _validation_dict(
    validation: ExtensionValidation,
    *,
    target: object,
    policy: ExtensionPolicy | None = None,
    claims: list[dict[str, object]],
) -> dict[str, object]:
    from pyxsd.pipeline.adapters import project_rule_diagnostics

    base_report = validation.base_report
    rule_report = _present_report(project_rule_diagnostics(validation))
    base_payload = None if base_report is None else asdict(_present_report(base_report))
    payload: dict[str, object] = {
        "target": str(target),
        "base_valid": validation.base_valid,
        "rules_valid": validation.rules_valid,
        "effective_valid": validation.effective_valid,
        "operational_gate_failure": validation.required_incomplete or not validation.current,
        "status": validation.status,
        "complete": validation.complete,
        "required_incomplete": validation.required_incomplete,
        "policy": _policy_dict(policy if policy is not None else validation.policy),
        "claims": claims,
        "report": asdict(rule_report),
        "base_report": base_payload,
    }
    return _json_value(payload)  # type: ignore[return-value]


def _location_address(location: Any) -> str:
    if not isinstance(location, Mapping):
        return ""
    if location.get("pointer") is not None:
        return f"pointer={location['pointer']}"
    path = location.get("path")
    if not path:
        return ""
    return "path=" + "".join(
        f"/{step['name']}[{step['index']}]" if step["index"] != 1 else f"/{step['name']}"
        for step in path
    )


def _print_claims(claims: Sequence[Mapping[str, Any]]) -> None:
    for claim in claims:
        state = "selected" if claim["selected"] else claim["status"]
        if claim.get("blocked"):
            state = "blocked"
        print(f"collection: {claim['collection']} ({state})")
        print(f"  reason: {claim['reason']}")
        if claim.get("remediation"):
            print(f"  remediation: {claim['remediation']}")


def _print_validation(payload: Mapping[str, Any]) -> None:
    def verdict(value: object) -> str:
        if value is None:
            return "not_applicable"
        return "true" if value else "false"

    print(f"target: {payload['target']}")
    print(f"base_valid: {verdict(payload['base_valid'])}")
    print(f"rules_valid: {verdict(payload['rules_valid'])}")
    print(f"effective_valid: {verdict(payload['effective_valid'])}")
    print(f"status: {payload['status']}")
    print(f"complete: {verdict(payload['complete'])}")
    policy = payload["policy"]
    print(
        "policy: operations="
        f"{policy['operations']} extension_validation={policy['extension_validation']}"
    )
    _print_claims(payload["claims"])
    for report in (payload.get("base_report"), payload["report"]):
        if not isinstance(report, Mapping):
            continue
        for issue in report["issues"]:
            address = _location_address(issue.get("location"))
            suffix = "" if not address else f" at {address}"
            print(f"  {issue['code']}: {issue['message']}{suffix}")
        if report.get("issues_truncated"):
            print(f"  ({report['total_issues']} findings total; output truncated)")


def _print_inventory(payload: Mapping[str, Any]) -> None:
    print(f"target: {payload['target']}")
    policy = payload["policy"]
    print(
        "policy: operations="
        f"{policy['operations']} extension_validation={policy['extension_validation']}"
    )
    _print_claims(payload["claims"])
    for operation in payload["operations"]:
        print(f"operation: {operation['operation_id']}")
        print(f"  selector: {operation['selector']['label']}")
        for parameter in operation["parameters"]:
            default = "" if parameter["required"] else f" = {json.dumps(parameter['default'])}"
            print(f"  arg: {parameter['name']}{default} ({parameter['contract']['kind']})")
        if operation["documentation"]:
            print(f"  documentation: {operation['documentation']}")
        for example in operation["examples"]:
            print(f"  example: {example}")
    for rule in payload["rules"]:
        print(f"rule: {rule['qualified_id']} ({rule['requires']})")
    for member in payload["members"]:
        print(f"member: {member['name']} ({member['kind']}, {member['selector']['label']})")


def parse_trust_extensions(values: Sequence[str]) -> list[tuple[str, str]]:
    """Parse host-only ``COLLECTION=MODULE:FACTORY`` trust flags.

    Each value names an exact catalog collection key and one installed
    ``pyxsd.bindings`` entry point identity. No grant is inferred from a
    manifest, document or factory return value.

    :raises ValueError: The flag is not one collection and entry value.
    """
    specs: list[tuple[str, str]] = []
    for value in values:
        collection, separator, entry = value.partition("=")
        if (
            not separator
            or not collection
            or not entry
            or "=" in entry
            or ":" not in entry
            or any(character.isspace() for character in value)
        ):
            raise ValueError(
                "--trust-extension requires COLLECTION=MODULE:FACTORY with no whitespace"
            )
        specs.append((collection, entry))
    return specs


def _add_policy_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--operations",
        choices=("off", "auto", "selected"),
        default=None,
        help="Published-operation policy (default: auto)",
    )
    parser.add_argument(
        "--extension-validation",
        choices=("off", "report", "enforce"),
        default=None,
        help="Additive rule policy (default: report)",
    )
    parser.add_argument(
        "--collection",
        dest="collections",
        action="append",
        default=[],
        metavar="COLLECTION",
        help="Select an ordered extension collection; repeatable",
    )
    parser.add_argument(
        "--include-operation",
        dest="include_operations",
        action="append",
        default=[],
        metavar="OPERATION",
        help="Include a published operation ID; repeatable",
    )
    parser.add_argument(
        "--include-rule",
        dest="include_rules",
        action="append",
        default=[],
        metavar="RULE",
        help="Require an additive rule ID; repeatable",
    )
    parser.add_argument(
        "--exclude-rule",
        dest="exclude_rules",
        action="append",
        default=[],
        metavar="RULE",
        help="Exclude an additive rule ID; repeatable",
    )
    parser.add_argument(
        "--trust-extension",
        dest="trust_extensions",
        action="append",
        default=[],
        metavar="COLLECTION=MODULE:FACTORY",
        help="Host grant for one exact collection and installed binding entry point; repeatable",
    )


def _policy_requested(args: argparse.Namespace) -> bool:
    return bool(
        args.operations is not None
        or args.extension_validation is not None
        or args.collections
        or args.include_operations
        or args.include_rules
        or args.exclude_rules
        or getattr(args, "trust_extensions", None)
    )


def policy_from_args(args: argparse.Namespace, *, default_policy: bool) -> ExtensionPolicy | None:
    """Build the requested policy without granting trust or executing suppliers.

    Returns ``None`` for catalog consumers that did not request a policy and
    preserve their legacy behavior. Extension-aware commands use the surface
    defaults (``auto`` and ``report``).
    """
    if not default_policy and not _policy_requested(args):
        return None
    try:
        return ExtensionPolicy(
            operations=args.operations or "auto",
            extension_validation=args.extension_validation or "report",
            collections=tuple(args.collections) if args.collections else "defaults",
            operation_ids=tuple(args.include_operations),
            rule_ids=tuple(args.include_rules),
            exclude=tuple(args.exclude_rules),
        )
    except (TypeError, ValueError) as error:
        raise ValueError(f"extension policy: {error}") from error


def _resolve_target(ctx: _Context, text: str) -> SchemaRecord | FormatRecord:
    from pyxsd import pipeline_cli as pc

    catalog = ctx.catalog()
    completed = pc._catalog_ref(text, catalog)
    try:
        record = catalog.resolve(completed if completed is not None else text)
    except KeyError:
        raise CatalogDefinitionError(f"catalog target {text!r} does not exist") from None
    if not isinstance(record, (SchemaRecord, FormatRecord)):
        raise pc._UsageError(f"--target {text!r} must name a schema or format record")
    return record


def _binding_for(
    record: SchemaRecord | FormatRecord,
    *,
    catalog: Catalog,
    policy: ExtensionPolicy,
) -> str:
    from pyxsd.media_types import XML_MEDIA_TYPES, normalize_media_type

    if isinstance(record, SchemaRecord):
        binding = {"xsd": "xsd", "rng": "rng", "rnc": "rng", "json-schema": "json"}.get(
            record.language
        )
        if binding is None:
            raise CatalogDefinitionError(
                f"schema language {record.language!r} does not support extension selections"
            )
        return binding

    media = normalize_media_type(record.media_type)
    declared = {
        collection.binding
        for collection in catalog.extension_index.collections.values()
        if str(collection.target) == str(record.id)
    }
    native: str | None = None
    if media:
        if "json" in media:
            native = "json"
        elif "yaml" in media or "yml" in media:
            native = "yaml"
        elif "toml" in media:
            native = "toml"
    xml_evidence = media in XML_MEDIA_TYPES or (media is not None and media.endswith("+xml"))
    evidence = native or ("xml" if xml_evidence else None)
    if evidence is not None:
        if evidence == "xml" and record.representation != "xdm-document":
            raise CatalogDefinitionError(
                f"format {record.id} binding 'xml' is incompatible with "
                f"representation {record.representation!r}"
            )
        if declared and evidence not in declared:
            raise CatalogDefinitionError(
                f"format {record.id} media type {media!r} conflicts with declared "
                f"extension bindings {sorted(declared)!r}"
            )
        catalog.extension_selection(record.id, extension_policy=policy, binding=evidence)
        return evidence

    if media is None and declared == {"xml"}:
        if record.representation != "xdm-document":
            raise CatalogDefinitionError(
                f"format {record.id} binding 'xml' is incompatible with "
                f"representation {record.representation!r}"
            )
        catalog.extension_selection(record.id, extension_policy=policy, binding="xml")
        return "xml"
    if media is None and len(declared) > 1:
        catalog.extension_selection(record.id, extension_policy=policy)
    raise CatalogDefinitionError(f"format {record.id} has no supported native inspection binding")


def _extensions_for(
    catalog: Catalog,
    record: SchemaRecord | FormatRecord,
    policy: ExtensionPolicy,
    binding: str,
) -> tuple[Extensions | None, ExtensionPolicy | Literal["off"]]:
    if policy.operations == "off" and policy.extension_validation == "off":
        return None, "off"
    builder = catalog.extensions_for(record.id, extension_policy=policy, binding=binding)
    return builder, getattr(builder, "extension_policy", policy)


def _document_selection(args: argparse.Namespace, binding: str) -> str | tuple[str, ...] | None:
    from pyxsd import pipeline_cli as pc

    xml_target = binding in ("xsd", "rng", "xml")
    if args.select is not None:
        if not xml_target:
            raise pc._UsageError(
                "--select applies to XML schema targets; use --pointer for native data"
            )
        return args.select
    if args.pointers:
        if xml_target:
            raise pc._UsageError("--pointer applies to native data; use --select for XML")
        return tuple(args.pointers)
    return None


def _schema_host_policy(ctx: _Context, catalog: Catalog, record: SchemaRecord) -> Any:
    """Build the CLI's authorized catalog policy for one schema target."""
    from pyxsd import pipeline_cli as pc
    from pyxsd.catalog.schema_source import _origin_key, _origin_text

    args = ctx.args
    origins = set(getattr(args, "allow_origins", None) or ())
    acquisition = record.acquisition
    if acquisition is not None:
        origins.update(acquisition.origins)
    entry = catalog._resolve_ref(record.resource)
    if isinstance(entry, ResourceRecord) and entry.url is not None:
        origins.add(_origin_text(_origin_key(entry.url)))
    remote_records = []
    for reference in cast(tuple[Any, ...], record.closure):
        resolved = catalog._resolve_ref(reference)
        if isinstance(resolved, ResourceRecord) and resolved.url is not None:
            remote_records.append(resolved)
    allow_network = bool(getattr(args, "allow_network", False))
    if allow_network and remote_records:
        ctx.ensure_cache_dirs()
    underlying = pc._make_policy(
        allow_network,
        response_bytes=getattr(args, "max_response_bytes", None),
        allowed_origins=tuple(sorted(origins)),
    )
    return pc._CliCatalogPolicy(
        catalog,
        underlying,
        store=ctx.store(),
        fetch_mode=ctx.settings.fetch_mode,
    )


def _compile_catalog_schema(
    catalog: Catalog,
    record: SchemaRecord,
    *,
    builder: Extensions | None,
    extension_policy: ExtensionPolicy | Literal["off"] | None,
    cache_root: Any = None,
    remote_policy: Any = None,
    resource_policy: Any = None,
    relaxng_limits: Any = None,
    allow_network: bool = False,
    engine_settings: Any = None,
) -> Any:
    source = catalog.schema_source(
        record.id,
        cache_root=cache_root,
        remote_policy=remote_policy,
        resource_policy=resource_policy,
    )
    return source.compile(
        allow_network=allow_network,
        extensions=builder,
        extension_policy=extension_policy,
        relaxng_limits=relaxng_limits,
        engine_settings=engine_settings,
    )


def _load_xml_document(
    ctx: _Context,
    catalog: Catalog,
    record: SchemaRecord,
    policy: ExtensionPolicy,
    path: str,
) -> tuple[ValidationOutcome, str]:
    from hashlib import sha256

    from pyxsd.pipeline.adapters import AdapterContext, AdapterInput
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.native import RelaxNgValidator, XsdValidator
    from pyxsd.pipeline.values import DocumentProvenance, FormatRef, SourceRef
    from pyxsd.xdm.nodes import XdmDocument

    binding = _binding_for(record, catalog=catalog, policy=policy)
    builder, effective = _extensions_for(catalog, record, policy, binding)
    data = Path(path).read_bytes()
    source_uri = getattr(ctx.args, "base_uri", None) or Path(path).absolute().as_uri()
    source = SourceRef(path, source_uri, sha256(data).hexdigest())
    tree = XdmDocument.parse(data, document_uri=source_uri, base_uri=source_uri)
    document = PipelineDocument(
        (tree,),
        FormatRef("application/xml", representation="xdm-document"),
        provenance=DocumentProvenance(source),
    )
    compiled = _compile_catalog_schema(
        catalog,
        record,
        builder=builder,
        extension_policy=effective if builder is None else builder.extension_policy,
        resource_policy=_schema_host_policy(ctx, catalog, record),
        allow_network=bool(getattr(ctx.args, "allow_network", False)),
    )
    validator = XsdValidator(compiled) if record.language == "xsd" else RelaxNgValidator(compiled)
    outcome = validator.validate(
        AdapterInput(document),
        AdapterContext("validate", resource_policy=ctx.catalog_policy()),
    )
    return outcome, binding


def _json_schema_settings(record: SchemaRecord) -> tuple[bool, bool]:
    from pyxsd.catalog.errors import CatalogDefinitionError

    settings = record.engine_settings
    for name, value in settings.items():
        if name not in ("format_assertion", "format_typing") or type(value) is not bool:
            raise CatalogDefinitionError(
                f"json-schema: unsupported or mistyped schema option {name!r}"
            )
    return (
        bool(settings.get("format_assertion", False)),
        bool(settings.get("format_typing", False)),
    )


def _load_native_document(
    ctx: _Context,
    catalog: Catalog,
    record: SchemaRecord | FormatRecord,
    policy: ExtensionPolicy,
    path: str,
) -> tuple[Any, str]:
    from pyxsd.schemaless import from_json, from_toml, from_yaml, parse_xml

    binding = _binding_for(record, catalog=catalog, policy=policy)
    builder, _effective = _extensions_for(catalog, record, policy, binding)
    data = Path(path).read_bytes()
    if binding == "json":
        if isinstance(record, SchemaRecord):
            resource_record = catalog._resolve_ref(record.resource)
            resource = ctx.catalog_policy().read(
                str(resource_record.id), base=None, purpose="schema"
            )
            format_assertion, format_typing = _json_schema_settings(record)
            if builder is None:
                document = from_json(
                    data,
                    json_schema=resource.content.decode("utf-8-sig"),
                    base_uri=resource.source_id,
                    resource_policy=ctx.catalog_policy(),
                    format_assertion=format_assertion,
                    format_typing=format_typing,
                    extension_policy="off",
                )
            else:
                document = from_json(
                    data,
                    json_schema=resource.content.decode("utf-8-sig"),
                    base_uri=resource.source_id,
                    resource_policy=ctx.catalog_policy(),
                    format_assertion=format_assertion,
                    format_typing=format_typing,
                    extensions=builder,
                )
        elif builder is None:
            document = from_json(data, resource_policy=ctx.catalog_policy(), extension_policy="off")
        else:
            document = from_json(data, resource_policy=ctx.catalog_policy(), extensions=builder)
        return document, binding
    if binding == "xml":
        if builder is None:
            return parse_xml(data, extension_policy="off"), binding
        return parse_xml(data, extensions=builder), binding
    if binding == "toml":
        if builder is None:
            return from_toml(data, extension_policy="off"), binding
        return from_toml(data, extensions=builder), binding
    if binding == "yaml":
        if builder is None:
            return from_yaml(data, extension_policy="off"), binding
        return from_yaml(data, extensions=builder), binding
    raise CatalogDefinitionError(f"format {record.id} unsupported reader {binding!r}")


def _validate_document(
    ctx: _Context, record: SchemaRecord | FormatRecord, policy: ExtensionPolicy, path: str
) -> tuple[ExtensionValidation, str]:
    if isinstance(record, SchemaRecord) and record.language in ("xsd", "rng", "rnc"):
        outcome, binding = _load_xml_document(ctx, ctx.catalog(), record, policy, path)
        return cast("ExtensionValidation", outcome.validation), binding
    document, binding = _load_native_document(ctx, ctx.catalog(), record, policy, path)
    return document.validation, binding


def _load_operation_document(
    ctx: _Context,
    catalog: Catalog,
    record: SchemaRecord | FormatRecord,
    policy: ExtensionPolicy,
    path: str,
) -> tuple[Any, str]:
    if isinstance(record, SchemaRecord) and record.language in ("xsd", "rng", "rnc"):
        outcome, binding = _load_xml_document(ctx, catalog, record, policy, path)
        return outcome.native_document, binding
    document, binding = _load_native_document(ctx, catalog, record, policy, path)
    return document, binding


def _parse_call_arguments(
    ctx: _Context,
    record: SchemaRecord | FormatRecord,
    policy: ExtensionPolicy,
    operation_id: str,
    values: Sequence[str],
) -> dict[str, object]:
    from pyxsd import pipeline_cli as pc

    catalog = ctx.catalog()
    inventory = catalog.methods_for(record.id, extension_policy=policy)
    spec = next((item for item in inventory.operations if item.operation_id == operation_id), None)
    if spec is None:
        raise pc._UsageError(
            f"--operation {operation_id!r} is not advertised by {record.id} under this policy"
        )
    contracts = {parameter.name: parameter.contract for parameter in spec.parameters}
    supplied: dict[str, str] = {}
    for value in values:
        name, separator, raw = value.partition("=")
        if not separator or not name:
            raise pc._UsageError("--arg requires NAME=VALUE")
        if name in supplied:
            raise pc._UsageError(f"--arg {name!r} was supplied more than once")
        supplied[name] = raw
    unknown = sorted(set(supplied) - set(contracts))
    if unknown:
        raise pc._UsageError(
            f"--arg names not advertised for {operation_id!r}: {', '.join(unknown)}"
        )
    arguments: dict[str, object] = {}
    for name, raw in supplied.items():
        kind = contracts[name].kind
        if kind == "str":
            parsed: object = raw
        elif kind == "decimal":
            parsed = raw
        elif kind == "null":
            if raw != "null":
                raise pc._UsageError(f"--arg {name} must be null")
            parsed = None
        else:
            try:
                parsed = json.loads(raw)
            except ValueError:
                raise pc._UsageError(
                    f"--arg {name} requires a JSON value for advertised type {kind}"
                ) from None
        arguments[name] = parsed
    return arguments


def _cmd_operations_describe(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd import pipeline_cli as pc
    from pyxsd.operation_service import describe_operations

    if args.many or args.operation is not None or args.arguments:
        raise pc._UsageError("--many, --operation and --arg apply only to 'operations call'")
    if args.input is None and (args.select is not None or args.pointers):
        raise pc._UsageError("--select and --pointer require an input document")
    if args.select is not None and args.pointers:
        raise pc._UsageError("--select and --pointer cannot be combined")
    try:
        policy = policy_from_args(args, default_policy=True)
    except ValueError as error:
        raise pc._UsageError(str(error)) from error
    assert policy is not None
    record = _resolve_target(ctx, args.target)
    catalog = ctx.catalog()
    if args.input is None:
        payload = _inventory_dict(
            describe_operations(catalog.methods_for(record.id, extension_policy=policy)),
            target=record.id,
            policy=policy,
            decisions=_decision_map(catalog, record, policy),
        )
    else:
        binding = _binding_for(record, catalog=catalog, policy=policy)
        selection = _document_selection(args, binding)
        document, _ = _load_operation_document(ctx, catalog, record, policy, args.input)
        try:
            inventory = (
                describe_operations(document)
                if selection is None
                else describe_operations(document, selection=selection)
            )
        except (TypeError, ValueError, KeyError) as error:
            raise pc._UsageError(str(error)) from error
        payload = _inventory_dict(inventory, target=record.id, policy=policy)
    if args.json:
        pc._emit(payload)
    else:
        _print_inventory(payload)
    return 0


def _item_dict(item: OperationItem) -> dict[str, object]:
    error = item.error
    return {
        "location": asdict(_rule_location_dto(item.location)),
        "revision": item.revision,
        "value": _json_value(item.value),
        "error": None if error is None else {"code": error.code, "message": error.message},
    }


def _print_batch(payload: Mapping[str, Any]) -> None:
    print(f"operation: {payload['operation_id']}")
    print(f"total: {payload['total']}")
    print(f"complete: {'true' if payload['complete'] else 'false'}")
    for item in payload["items"]:
        location = item["location"]
        address = (
            f"pointer={location['pointer']}"
            if location.get("pointer") is not None
            else "path="
            + "".join(
                f"/{step['name']}[{step['index']}]" if step["index"] != 1 else f"/{step['name']}"
                for step in location.get("path") or ()
            )
        )
        if item["error"] is not None:
            print(
                f"  {address}: error {item['error']['code']}: {item['error']['message']} "
                f"(revision {item['revision']})"
            )
        else:
            print(
                f"  {address}: {json.dumps(item['value'], ensure_ascii=False)} "
                f"(revision {item['revision']})"
            )


def _cmd_operations_call(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd import pipeline_cli as pc
    from pyxsd.operation_service import call_operation

    if args.select is None and not args.pointers:
        raise pc._UsageError("operations call requires --select PATH or repeated --pointer POINTER")
    if args.select is not None and args.pointers:
        raise pc._UsageError("--select and --pointer cannot be combined")
    if args.operation is None:
        raise pc._UsageError("operations call requires --operation OPERATION_ID")
    if args.operations == "off":
        raise pc._UsageError("--operation cannot be combined with --operations off")
    try:
        policy = policy_from_args(args, default_policy=True)
    except ValueError as error:
        raise pc._UsageError(str(error)) from error
    assert policy is not None
    record = _resolve_target(ctx, args.target)
    catalog = ctx.catalog()
    binding = _binding_for(record, catalog=catalog, policy=policy)
    selection = _document_selection(args, binding)
    assert selection is not None
    arguments = _parse_call_arguments(ctx, record, policy, args.operation, args.arguments)
    document, _ = _load_operation_document(ctx, catalog, record, policy, args.input)
    try:
        batch = call_operation(
            document, args.operation, arguments, selection=selection, many=args.many
        )
    except (TypeError, ValueError) as error:
        raise pc._UsageError(str(error)) from error
    payload = {
        "operation_id": batch.operation_id,
        "items": [_item_dict(item) for item in batch.items],
        "total": batch.total,
        "complete": batch.complete,
    }
    if args.json:
        pc._emit(payload)
    else:
        _print_batch(payload)
    for item in batch.items:
        if item.error is not None:
            return 1
    return 0


def _cmd_validate(ctx: _Context, args: argparse.Namespace) -> int:
    from pyxsd import pipeline_cli as pc

    try:
        policy = policy_from_args(args, default_policy=True)
    except ValueError as error:
        raise pc._UsageError(str(error)) from error
    assert policy is not None
    record = _resolve_target(ctx, args.target)
    catalog = ctx.catalog()
    validation, binding = _validate_document(ctx, record, policy, args.input)
    claims = _claims_for(catalog, record, policy, binding)
    payload = _validation_dict(
        validation, target=record.id, policy=validation.policy, claims=claims
    )
    if args.json:
        pc._emit(payload)
    else:
        _print_validation(payload)
    if payload["operational_gate_failure"]:
        return 3
    if args.strict and payload["effective_valid"] is False:
        return 1
    return 0
