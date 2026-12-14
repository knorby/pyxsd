"""Render a bound UBL/XRechnung invoice to PDF with ReportLab, when installed.

This adapter ports the XRechnung example's ReportLab layout and its
``invoice_facts`` extraction into the catalog. ReportLab is an optional
dependency of the ``pyxsd-catalog[reportlab]`` extra and is imported lazily,
only when the provider is probed or a transform is prepared; importing this
module never imports ReportLab. Rendering happens in memory (``BytesIO``)
and returns a binary PDF document; nothing is written to a path.

Monetary and quantity values stay the document's exact lexical strings
through fact extraction (``"336.9"`` is never converted to a float);
two-decimal display formatting is a render-time decision applied with
:class:`~decimal.Decimal`, exactly as in the example renderer.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from io import BytesIO
from typing import TYPE_CHECKING, Any, ClassVar

from pyxsd.document import Document
from pyxsd.pipeline.errors import AdapterExecutionError, CapabilityUnavailable, Remediation
from pyxsd.pipeline.values import FormatRef
from pyxsd.providers.base import ProviderProbe
from pyxsd.xdm import as_xdm

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pyxsd.catalog.records import TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.pipeline.adapters import (
        AdapterContext,
        BindingView,
        TransformAdapter,
        TransformInput,
    )
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.providers.base import ProviderContext
    from pyxsd.resource_policy import ResourcePolicy

__all__ = ["ReportLabProvider", "ReportLabTransform", "provider", "render_pdf_bytes"]

_CAPABILITY = "render.xrechnung.pdf"
_ADAPTER_ID = "pyxsd-catalog-xrechnung-reportlab"
_PDF_FORMAT = FormatRef("application/pdf", representation="binary")
_UVX_COMMAND = "uvx --with 'pyxsd[mcp]' --with 'pyxsd-catalog[reportlab]' pyxsd-mcp"

CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"

_DASH = "\u2014"
_INK = "#1f2933"
_ACCENT = "#1f4e79"
_MUTED = "#52606d"
_RULE = "#e4e9ef"
_PANEL = "#f8fafc"
_HEADER_FILL = "#eef2f6"


@dataclass(frozen=True, slots=True)
class _Renderer:
    """The ReportLab callables this adapter uses, loaded on demand."""

    colors: Any
    ta_left: Any
    a4: Any
    paragraph_style: Any
    sample_styles: Any
    mm: Any
    paragraph: Any
    simple_doc_template: Any
    spacer: Any
    table: Any
    table_style: Any


def _load_reportlab() -> _Renderer:
    """Import ReportLab's submodules and return the callables we use."""
    colors = import_module("reportlab.lib.colors")
    enums = import_module("reportlab.lib.enums")
    pagesizes = import_module("reportlab.lib.pagesizes")
    styles = import_module("reportlab.lib.styles")
    platypus = import_module("reportlab.platypus")
    units = import_module("reportlab.lib.units")
    return _Renderer(
        colors=colors,
        ta_left=enums.TA_LEFT,
        a4=pagesizes.A4,
        paragraph_style=styles.ParagraphStyle,
        sample_styles=styles.getSampleStyleSheet,
        mm=units.mm,
        paragraph=platypus.Paragraph,
        simple_doc_template=platypus.SimpleDocTemplate,
        spacer=platypus.Spacer,
        table=platypus.Table,
        table_style=platypus.TableStyle,
    )


def _remediation() -> Remediation:
    return Remediation(
        "Install ReportLab with the pyxsd-catalog[reportlab] extra: " + _UVX_COMMAND,
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
    )


# ---------------------------------------------------------------------------
# Invoice facts (ported from the XRechnung example)
# ---------------------------------------------------------------------------


def _esc(text: object) -> str:
    """Escape text for XML character data and attribute values."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _key(namespace: str, name: str) -> str:
    """Clark-notation key used by ``Document.to_dict``."""
    return f"{{{namespace}}}{name}"


def _first(value: object) -> object:
    """A single export node is a value; repeated children become a list."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _text(value: object) -> str | None:
    """Character data of an exported element (``$`` once it has attributes)."""
    value = _first(value)
    if isinstance(value, dict):
        value = value.get("$")
    return value if isinstance(value, str) else None


def _mapping(value: object) -> dict:
    """The export node for an element-only child (empty when absent)."""
    value = _first(value)
    return value if isinstance(value, dict) else {}


def _elements(container: dict, key: str) -> list[dict]:
    """Every element-only child under *key*, normalizing single to repeated."""
    value = container.get(key)
    items = value if isinstance(value, list) else [value]
    return [item for item in items if isinstance(item, dict)]


def _strings(value: object) -> list[str]:
    """Every non-empty character value of a (possibly repeated) simple child."""
    items = value if isinstance(value, list) else [value]
    texts = (_text(item) for item in items)
    return [text for text in texts if text]


def _address(party: dict) -> list[str]:
    """Postal address as display lines: street, postal code + city, country."""
    address = _mapping(party.get(_key(CAC, "PostalAddress")))
    lines = []
    street = _text(address.get(_key(CBC, "StreetName")))
    if street:
        lines.append(street)
    city = _text(address.get(_key(CBC, "CityName")))
    postal = _text(address.get(_key(CBC, "PostalZone")))
    locality = " ".join(part for part in (postal, city) if part)
    if locality:
        lines.append(locality)
    country = _text(
        _mapping(address.get(_key(CAC, "Country"))).get(_key(CBC, "IdentificationCode"))
    )
    if country:
        lines.append(country)
    return lines


def _party(container: dict) -> dict:
    """Name, address, tax id, and routing endpoint of one invoice party."""
    party = _mapping(container.get(_key(CAC, "Party")))
    legal = _mapping(party.get(_key(CAC, "PartyLegalEntity")))
    name = _text(_mapping(party.get(_key(CAC, "PartyName"))).get(_key(CBC, "Name")))
    if not name:
        name = _text(legal.get(_key(CBC, "RegistrationName")))
    endpoint = _first(party.get(_key(CBC, "EndpointID")))
    return {
        "name": name,
        "address": _address(party),
        "tax_id": _text(
            _mapping(party.get(_key(CAC, "PartyTaxScheme"))).get(_key(CBC, "CompanyID"))
        ),
        "endpoint": _text(endpoint),
        "endpoint_scheme": endpoint.get("@schemeID") if isinstance(endpoint, dict) else None,
    }


def _totals(root: dict) -> dict:
    """The four ``cac:LegalMonetaryTotal`` amounts, exactly as written."""
    total = _mapping(root.get(_key(CAC, "LegalMonetaryTotal")))
    return {
        "line_extension": _text(total.get(_key(CBC, "LineExtensionAmount"))),
        "tax_exclusive": _text(total.get(_key(CBC, "TaxExclusiveAmount"))),
        "tax_inclusive": _text(total.get(_key(CBC, "TaxInclusiveAmount"))),
        "payable": _text(total.get(_key(CBC, "PayableAmount"))),
    }


def _allowances(root: dict) -> list[dict]:
    """Document-level allowances and charges (``cac:AllowanceCharge``)."""
    entries = []
    for charge in _elements(root, _key(CAC, "AllowanceCharge")):
        entries.append(
            {
                "charge": _text(charge.get(_key(CBC, "ChargeIndicator"))) == "true",
                "amount": _text(charge.get(_key(CBC, "Amount"))),
                "reason": _text(charge.get(_key(CBC, "AllowanceChargeReason"))),
            }
        )
    return entries


def _tax_subtotals(root: dict) -> list[dict]:
    """Per-category VAT breakdown from every ``cac:TaxTotal``."""
    entries = []
    for total in _elements(root, _key(CAC, "TaxTotal")):
        for subtotal in _elements(total, _key(CAC, "TaxSubtotal")):
            category = _mapping(subtotal.get(_key(CAC, "TaxCategory")))
            entries.append(
                {
                    "category": _text(category.get(_key(CBC, "ID"))),
                    "percent": _text(category.get(_key(CBC, "Percent"))),
                    "taxable_amount": _text(subtotal.get(_key(CBC, "TaxableAmount"))),
                    "tax_amount": _text(subtotal.get(_key(CBC, "TaxAmount"))),
                }
            )
    return entries


def _lines(root: dict) -> list[dict]:
    """One entry per ``cac:InvoiceLine``; description falls back to item name."""
    lines = []
    for line in _elements(root, _key(CAC, "InvoiceLine")):
        item = _mapping(line.get(_key(CAC, "Item")))
        quantity = _first(line.get(_key(CBC, "InvoicedQuantity")))
        lines.append(
            {
                "id": _text(line.get(_key(CBC, "ID"))),
                "description": _text(item.get(_key(CBC, "Description")))
                or _text(item.get(_key(CBC, "Name"))),
                "quantity": _text(quantity),
                "unit_code": quantity.get("@unitCode") if isinstance(quantity, dict) else None,
                "line_extension": _text(line.get(_key(CBC, "LineExtensionAmount"))),
                "price": _text(
                    _mapping(line.get(_key(CAC, "Price"))).get(_key(CBC, "PriceAmount"))
                ),
            }
        )
    return lines


def _invoice_facts(document: Document) -> dict:
    """Return the invoice's business facts as JSON-safe primitives.

    Monetary and quantity values are the document's **exact lexical
    strings** (``"336.9"``, not ``336.90`` and not a float); formatting
    happens at render time. Missing optional elements are ``None``, and
    ``address`` is a list of display lines.
    """
    root = document.to_dict(typed=False)
    return {
        "id": _text(root.get(_key(CBC, "ID"))),
        "issue_date": _text(root.get(_key(CBC, "IssueDate"))),
        "due_date": _text(root.get(_key(CBC, "DueDate"))),
        "type_code": _text(root.get(_key(CBC, "InvoiceTypeCode"))),
        "currency": _text(root.get(_key(CBC, "DocumentCurrencyCode"))),
        "buyer_reference": _text(root.get(_key(CBC, "BuyerReference"))),
        "notes": _strings(root.get(_key(CBC, "Note"))),
        "supplier": _party(_mapping(root.get(_key(CAC, "AccountingSupplierParty")))),
        "customer": _party(_mapping(root.get(_key(CAC, "AccountingCustomerParty")))),
        "totals": _totals(root),
        "allowances": _allowances(root),
        "tax_subtotals": _tax_subtotals(root),
        "lines": _lines(root),
    }


def money(value: str | None) -> str:
    """Format an exact decimal string with two decimals for display."""
    return _DASH if value is None else f"{Decimal(value):.2f}"


def percent(value: str | None) -> str:
    """Render a percentage without inventing precision (``19.0`` -> ``19``)."""
    return _DASH if value is None else f"{Decimal(value).normalize():f}"


# ---------------------------------------------------------------------------
# ReportLab layout (ported from the XRechnung example)
# ---------------------------------------------------------------------------


def _color(renderer: _Renderer, value: str) -> Any:
    return renderer.colors.HexColor(value)


def _styles(renderer: _Renderer) -> dict[str, Any]:
    sheet = renderer.sample_styles()
    return {
        "title": renderer.paragraph_style(
            "InvoiceTitle",
            parent=sheet["Title"],
            fontSize=22,
            leading=26,
            alignment=renderer.ta_left,
            textColor=_color(renderer, _ACCENT),
        ),
        "label": renderer.paragraph_style(
            "Label",
            parent=sheet["Normal"],
            fontSize=7.5,
            leading=10,
            textColor=_color(renderer, _MUTED),
        ),
        "value": renderer.paragraph_style(
            "Value",
            parent=sheet["Normal"],
            fontSize=10,
            leading=13,
            textColor=_color(renderer, _INK),
        ),
        "heading": renderer.paragraph_style(
            "Section",
            parent=sheet["Heading2"],
            fontSize=10,
            leading=12,
            spaceBefore=10,
            spaceAfter=4,
            textColor=_color(renderer, _ACCENT),
        ),
        "body": renderer.paragraph_style(
            "Body", parent=sheet["Normal"], fontSize=9, leading=12, textColor=_color(renderer, _INK)
        ),
        "small": renderer.paragraph_style(
            "Small",
            parent=sheet["Normal"],
            fontSize=7.5,
            leading=10,
            textColor=_color(renderer, _MUTED),
        ),
    }


def _amount(value: str | None, currency: str | None) -> str:
    text = money(value)
    return f"{text} {currency}" if currency else text


def _party_cell(renderer: _Renderer, title: str, party: dict, styles: dict[str, Any]) -> list:
    """One party block as a list of flowables for a table cell."""
    block = [
        renderer.paragraph(_esc(title), styles["label"]),
        renderer.paragraph(_esc(party["name"] or _DASH), styles["value"]),
    ]
    block.extend(renderer.paragraph(_esc(line), styles["body"]) for line in party["address"])
    if party["tax_id"]:
        block.append(renderer.paragraph("Tax ID: " + _esc(party["tax_id"]), styles["small"]))
    if party["endpoint"]:
        scheme = f" ({_esc(party['endpoint_scheme'])})" if party["endpoint_scheme"] else ""
        block.append(
            renderer.paragraph(
                "E-invoicing endpoint: " + _esc(party["endpoint"]) + scheme, styles["small"]
            )
        )
    return block


def _meta_line(renderer: _Renderer, facts: dict, styles: dict[str, Any]) -> Any:
    parts = []
    for label, value in (
        ("Issue date", facts["issue_date"]),
        ("Due date", facts["due_date"]),
        ("Invoice type", facts["type_code"]),
        ("Buyer reference", facts["buyer_reference"]),
        ("Currency", facts["currency"]),
    ):
        if value:
            parts.append(f"<b>{_esc(label)}:</b> {_esc(value)}")
    return renderer.paragraph(" &nbsp;&nbsp;|&nbsp;&nbsp; ".join(parts), styles["small"])


def _grid_style(renderer: _Renderer, row_count: int, *, numeric: tuple[int, ...]) -> Any:
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), _color(renderer, _HEADER_FILL)),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("TEXTCOLOR", (0, 0), (-1, 0), _color(renderer, _MUTED)),
        ("FONTSIZE", (0, 0), (-1, 0), 7.5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, 0), 1, _color(renderer, _ACCENT)),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]
    style.extend(
        ("LINEBELOW", (0, row), (-1, row), 0.4, _color(renderer, _RULE))
        for row in range(1, row_count)
    )
    style.extend(("ALIGN", (column, 0), (column, -1), "RIGHT") for column in numeric)
    return renderer.table_style(style)


def _parties_table(renderer: _Renderer, facts: dict, styles: dict[str, Any]) -> Any:
    table = renderer.table(
        [
            [
                _party_cell(renderer, "Supplier", facts["supplier"], styles),
                _party_cell(renderer, "Customer", facts["customer"], styles),
            ]
        ],
        colWidths=[87 * renderer.mm, 87 * renderer.mm],
    )
    table.setStyle(
        renderer.table_style(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), _color(renderer, _PANEL)),
                ("BOX", (0, 0), (-1, -1), 0.5, _color(renderer, _RULE)),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, _color(renderer, _RULE)),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return table


def _lines_table(renderer: _Renderer, facts: dict, styles: dict[str, Any]) -> Any:
    rows: list[Any] = [["Line", "Description", "Quantity", "Unit price", "Line total"]]
    for index, line in enumerate(facts["lines"], start=1):
        quantity = line["quantity"] or _DASH
        if line["unit_code"]:
            quantity = f"{quantity} {line['unit_code']}"
        rows.append(
            [
                renderer.paragraph(_esc(line["id"] or str(index)), styles["body"]),
                renderer.paragraph(_esc(line["description"] or _DASH), styles["body"]),
                quantity,
                _amount(line["price"], facts["currency"]),
                _amount(line["line_extension"], facts["currency"]),
            ]
        )
    if len(rows) == 1:
        rows.append(["-", "No invoice lines in this document.", "", "", ""])
    table = renderer.table(
        rows,
        colWidths=[
            30 * renderer.mm,
            74 * renderer.mm,
            24 * renderer.mm,
            23 * renderer.mm,
            23 * renderer.mm,
        ],
        repeatRows=1,
    )
    table.setStyle(_grid_style(renderer, len(rows), numeric=(2, 3, 4)))
    return table


def _allowance_table(renderer: _Renderer, facts: dict, styles: dict[str, Any]) -> Any:
    rows: list[Any] = [["Kind", "Reason", "Amount"]]
    for entry in facts["allowances"]:
        rows.append(
            [
                "Charge" if entry["charge"] else "Allowance",
                renderer.paragraph(_esc(entry["reason"] or _DASH), styles["body"]),
                _amount(entry["amount"], facts["currency"]),
            ]
        )
    table = renderer.table(
        rows, colWidths=[35 * renderer.mm, 105 * renderer.mm, 34 * renderer.mm], repeatRows=1
    )
    table.setStyle(_grid_style(renderer, len(rows), numeric=(2,)))
    return table


def _tax_table(renderer: _Renderer, facts: dict) -> Any:
    rows: list[Any] = [["Category", "Rate", "Taxable amount", "Tax amount"]]
    for subtotal in facts["tax_subtotals"]:
        rows.append(
            [
                subtotal["category"] or _DASH,
                f"{percent(subtotal['percent'])} %",
                _amount(subtotal["taxable_amount"], facts["currency"]),
                _amount(subtotal["tax_amount"], facts["currency"]),
            ]
        )
    table = renderer.table(
        rows,
        colWidths=[30 * renderer.mm, 24 * renderer.mm, 60 * renderer.mm, 60 * renderer.mm],
        repeatRows=1,
    )
    table.setStyle(_grid_style(renderer, len(rows), numeric=(1, 2, 3)))
    return table


def _totals_table(renderer: _Renderer, facts: dict) -> Any:
    totals = facts["totals"]
    rows = [
        ["Line extension", _amount(totals["line_extension"], facts["currency"])],
        ["Tax exclusive", _amount(totals["tax_exclusive"], facts["currency"])],
        ["Tax inclusive", _amount(totals["tax_inclusive"], facts["currency"])],
        ["Payable", _amount(totals["payable"], facts["currency"])],
    ]
    table = renderer.table(rows, colWidths=[110 * renderer.mm, 64 * renderer.mm], hAlign="RIGHT")
    table.setStyle(
        renderer.table_style(
            [
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                ("TEXTCOLOR", (0, -1), (-1, -1), _color(renderer, _ACCENT)),
                ("LINEABOVE", (0, -1), (-1, -1), 1, _color(renderer, _ACCENT)),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return table


def _document_title(facts: dict) -> str:
    return f"Invoice {facts['id']}" if facts["id"] else "Invoice"


def _story(renderer: _Renderer, facts: dict, styles: dict[str, Any]) -> list:
    story = [
        renderer.paragraph(_esc(_document_title(facts)), styles["title"]),
        _meta_line(renderer, facts, styles),
        renderer.spacer(1, 5 * renderer.mm),
        _parties_table(renderer, facts, styles),
        renderer.paragraph("Invoice lines", styles["heading"]),
        _lines_table(renderer, facts, styles),
    ]
    if facts["allowances"]:
        story.extend(
            [
                renderer.paragraph("Allowances and charges", styles["heading"]),
                _allowance_table(renderer, facts, styles),
            ]
        )
    if facts["tax_subtotals"]:
        story.extend(
            [renderer.paragraph("Tax breakdown", styles["heading"]), _tax_table(renderer, facts)]
        )
    story.extend(
        [
            renderer.paragraph("Totals", styles["heading"]),
            _totals_table(renderer, facts),
        ]
    )
    if facts["notes"]:
        story.extend(
            [
                renderer.paragraph("Notes", styles["heading"]),
                renderer.paragraph(
                    "<br/>".join(_esc(note) for note in facts["notes"]), styles["small"]
                ),
            ]
        )
    return story


def _render_pdf_bytes(document: Document, renderer: _Renderer) -> bytes:
    """Render *document* to in-memory PDF bytes with the loaded renderer."""
    facts = _invoice_facts(document)
    styles = _styles(renderer)
    buffer = BytesIO()
    template = renderer.simple_doc_template(
        buffer,
        pagesize=renderer.a4,
        title=_document_title(facts),
        subject="Server-side invoice rendering",
        leftMargin=18 * renderer.mm,
        rightMargin=18 * renderer.mm,
        topMargin=18 * renderer.mm,
        bottomMargin=18 * renderer.mm,
    )
    template.build(_story(renderer, facts, styles))
    return buffer.getvalue()


def render_pdf_bytes(document: Document) -> bytes:
    """Render a bound UBL invoice to PDF bytes with ReportLab."""
    return _render_pdf_bytes(document, _load_reportlab())


def _bind_document(binding: BindingView | None, adapter_id: str) -> Document:
    """Reconstruct the bound ``Document`` a pipeline ``ubl`` binding carries.

    A pipeline XSD binding exposes the typed root element, not the
    ``Document`` the example renderer consumes. The binding's validated
    view retains both the tree that was validated/bound and the compiled
    schema that produced it, so *that* tree — never the transform input's
    possibly different document — is bound again through the public
    ``Schema.parse`` seam. A reconstruction whose report has errors
    (an invalid or mismatched validated tree) is rejected instead of
    rendering its partial facts. The returned document's
    ``to_dict(typed=False)`` export keeps exact lexical values.
    """
    from pyxsd.schema import Schema

    view = binding.validated_view if binding is not None else None
    schema = view.schema_pool if view is not None else None
    if view is None or not isinstance(schema, Schema):
        raise AdapterExecutionError(
            "ReportLab rendering requires the 'ubl' binding to be a Document",
            adapter_id=adapter_id,
            reason="view",
        )
    try:
        from io import StringIO

        from pyxsd.xslt.serialization.parameters import SerializationParameters
        from pyxsd.xslt.serialization.serializer import Serializer

        parameters = SerializationParameters(method="xml", encoding="UTF-8")
        serialized = Serializer.encode(Serializer.serialize((view.xdm,), parameters), parameters)
        document = schema.parse(StringIO(serialized.decode("utf-8")))
    except Exception as exc:
        raise AdapterExecutionError(
            f"ReportLab could not bind the invoice document: {exc}",
            adapter_id=adapter_id,
            reason="conversion",
        ) from exc
    if document.report.has_errors:
        errors = "; ".join(
            issue.message for issue in document.report.issues if issue.severity.value == "error"
        )
        raise AdapterExecutionError(
            f"ReportLab bound an invalid invoice document: {errors or 'schema errors'}",
            adapter_id=adapter_id,
            reason="conversion",
        )
    return document


@dataclass(frozen=True, kw_only=True, slots=True)
class ReportLabTransform:
    """Derive a binary PDF document from the bound ``ubl`` invoice."""

    renderer: _Renderer
    output_format: FormatRef = _PDF_FORMAT
    adapter_id: ClassVar[str] = _ADAPTER_ID
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Return a fresh PDF document or raise an operational adapter error."""
        binding = input.bindings.get("ubl")
        value = binding.value if binding is not None else None
        document = (
            value if isinstance(value, Document) else _bind_document(binding, self.adapter_id)
        )
        try:
            pdf = _render_pdf_bytes(document, self.renderer)
        except Exception as exc:
            raise AdapterExecutionError(
                f"ReportLab could not render PDF: {exc}",
                adapter_id=self.adapter_id,
                reason="conversion",
            ) from exc
        return input.document.replace_xdm(
            as_xdm(pdf), action_id=context.action_id, format=self.output_format
        )


class ReportLabProvider:
    """Probe an installed ReportLab and prepare an in-memory invoice PDF."""

    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Report rendering capability and optional distribution diagnostics."""
        try:
            _load_reportlab()
        except (ImportError, OSError) as exc:
            return ProviderProbe(
                context.provider_id,
                False,
                frozenset(),
                None,
                None,
                {"error": f"{type(exc).__name__}: {exc}"},
                _remediation(),
            )
        try:
            observed_version = version("reportlab")
        except PackageNotFoundError:
            observed_name, observed_version = "ReportLab", None
        else:
            observed_name = "ReportLab"
        return ProviderProbe(
            context.provider_id,
            True,
            frozenset({_CAPABILITY}),
            observed_name,
            observed_version,
            {},
            None,
        )

    def supports_transport(self, transport: str, policy: ResourcePolicy | None = None) -> bool:
        """ReportLab runs in-process in this slice; probing starts no conversion."""
        return transport == "in-process"

    def transform(
        self,
        record: TransformRecord,
        *,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
    ) -> TransformAdapter:
        """Prepare in-memory rendering of the ``ubl`` binding.

        :raises CapabilityUnavailable: ReportLab cannot be imported.
        :raises AdapterExecutionError: The target is not a binary PDF.
        """
        try:
            renderer = _load_reportlab()
        except (ImportError, OSError) as exc:
            remediation = _remediation()
            raise CapabilityUnavailable(
                "capability-unavailable",
                remediation.summary,
                adapter_id=str(record.provider),
                capabilities=(_CAPABILITY,),
                remediation=remediation,
            ) from exc
        target = context.output_format or _PDF_FORMAT
        if target.media_type != "application/pdf" or target.representation != "binary":
            raise AdapterExecutionError(
                "ReportLab requires a binary PDF output format",
                adapter_id=_ADAPTER_ID,
                reason="shape",
            )
        return ReportLabTransform(renderer=renderer, output_format=target)


provider = ReportLabProvider
