"""Read an invoice PDF with Claude and return structured data."""

from __future__ import annotations

import base64
import json
from html.parser import HTMLParser
from pathlib import Path

import anthropic

MODEL = "claude-opus-5-5"

_str = {"type": ["string", "null"]}
_num = {"type": ["number", "null"]}

INVOICE_SCHEMA = {
    "type": "object",
    "properties": {
        "document_type": {"type": "string", "enum": ["invoice", "credit_note", "receipt", "other"]},
        "vendor": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "reg_code": _str,
                "vat_number": _str,
                "address": _str,
                "country": _str,
                "email": _str,
                "iban": _str,
            },
            "required": ["name", "reg_code", "vat_number", "address", "country", "email", "iban"],
            "additionalProperties": False,
        },
        "buyer_name": _str,
        "invoice_number": _str,
        "invoice_date": _str,
        "due_date": _str,
        "reference_number": _str,
        "currency": _str,
        "net_total": _num,
        "vat_total": _num,
        "gross_total": _num,
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit": _str,
                    "unit_price_net": {"type": "number"},
                    "vat_rate": _num,
                    "net_amount": {"type": "number"},
                    "item_type": {"type": "string", "enum": ["PRODUCT", "SERVICE"]},
                },
                "required": ["description", "quantity", "unit", "unit_price_net", "vat_rate", "net_amount",
                             "item_type"],
                "additionalProperties": False,
            },
        },
        "extraction_notes": _str,
    },
    "required": [
        "document_type", "vendor", "buyer_name", "invoice_number", "invoice_date", "due_date",
        "reference_number", "currency", "net_total", "vat_total", "gross_total", "lines",
        "extraction_notes",
    ],
    "additionalProperties": False,
}

INSTRUCTIONS = """Extract the data of this purchase document (most likely an Estonian or EU invoice / arve).

Rules:
- vendor = the seller who issued the document (not the buyer).
- reg_code = company registry code (registrikood / reg. nr), vat_number = KMKR / VAT number (e.g. EE123456789).
- Dates as YYYY-MM-DD. currency as ISO code (EUR if only the € sign is shown).
- lines: one entry per invoice line. unit_price_net and net_amount are WITHOUT VAT.
  If the document only shows VAT-inclusive prices, convert them to net using the VAT rate.
  vat_rate is a percentage number (24, 22, 20, 13, 9, 5, 0); null if the line is outside VAT scope.
  If the document has no line breakdown, create one line per VAT rate with a short description.
  item_type: PRODUCT for physical goods (hardware, parts, consumables), SERVICE for everything else
  (subscriptions, hosting, domains, transport, fees, prepayments).
- Totals: net_total = sum without VAT, vat_total = VAT (käibemaks), gross_total = amount payable incl. VAT.
- Use null for anything not present. Never invent values.
- Taxi / ride-hailing receipts (Bolt, Uber, Forus...): the vendor is whoever the document names as the
  seller / service provider (often the driver or taxi company, not the app). Booking or service fees
  charged by the platform itself are separate lines. Use the ride date as invoice_date.
- Put anything uncertain (unreadable digits, mismatching totals, multiple currencies) in extraction_notes."""


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "table"):
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    t = _Text()
    t.feed(html)
    text = "".join(t.parts)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _document_block(path: Path) -> dict:
    if path.suffix.lower() in (".html", ".htm"):
        text = html_to_text(path.read_text(encoding="utf-8", errors="replace"))
        return {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": text}}
    data = base64.standard_b64encode(path.read_bytes()).decode()
    return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}


def extract_invoice(pdf_path: Path, client: anthropic.Anthropic | None = None, hint: dict | None = None) -> dict:
    """hint: the CSV row this file was downloaded from (used only to cross-check)."""
    client = client or anthropic.Anthropic()
    prompt = INSTRUCTIONS
    if hint:
        prompt += ("\n\nThe file was linked from this row of a ride/expense export. Use it only to fill gaps "
                   "or cross-check; the document itself wins, and note any disagreement in extraction_notes:\n"
                   + json.dumps(hint, ensure_ascii=False))
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # if the model declines, the API retries on a fallback model
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": INVOICE_SCHEMA}},
        messages=[{
            "role": "user",
            "content": [
                _document_block(pdf_path),
                {"type": "text", "text": prompt},
            ],
        }],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError(f"model declined to process {pdf_path.name}")
    if response.stop_reason == "max_tokens":
        raise RuntimeError(f"output truncated for {pdf_path.name} (document too long?)")
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)
