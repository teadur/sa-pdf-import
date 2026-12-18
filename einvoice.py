"""Write extracted invoices as Estonian e-invoice XML (E_Invoice, standard version 1.2).

The file can be loaded into accounting software that imports e-invoices, e.g. SmartAccounts
"Arvete import" ("Laadi üles uus XML fail").  Schema and description: https://www.itl.ee/e-arve-kirjeldus/
Element order below follows e-invoice_ver1.2.xsd; the schema is strict about it.
"""

from __future__ import annotations

import base64
import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

VERSION = "1.2"


def _txt(parent: ET.Element, tag: str, value, limit: int | None = None) -> ET.Element:
    el = ET.SubElement(parent, tag)
    text = "" if value is None else str(value)
    el.text = text[:limit] if limit else text
    return el


def _dec(x, digits: int = 2) -> str:
    return f"{round(float(x) + 0.0, digits):.{digits}f}"


def _latin(text: str, limit: int) -> str:
    """PaymentDescription only allows Latin-1 plus Š/š/Ž/ž."""
    return "".join(c if (" " <= c <= "ÿ" or c in "ŠšŽž") else "?" for c in text)[:limit]


def _party(parent: ET.Element, tag: str, name: str, reg: str | None, vat: str | None,
           address: str | None = None, country: str | None = None, email: str | None = None,
           iban: str | None = None, reg_required: bool = False) -> None:
    p = ET.SubElement(parent, tag)
    _txt(p, "Name", name, 100)
    if reg or reg_required:
        # sellers must have a RegNumber: foreign companies have none, so their VAT number stands in
        _txt(p, "RegNumber", reg or vat or "", 15)
    if vat:
        _txt(p, "VATRegNumber", vat, 15)
    if email or address:
        c = ET.SubElement(p, "ContactData")
        if email:
            _txt(c, "E-mailAddress", email)
        if address:
            a = ET.SubElement(c, "LegalAddress")
            _txt(a, "PostalAddress1", address, 100)
            _txt(a, "City", "", 100)  # the extracted address is one line; City is mandatory in the schema
            if country:
                _txt(a, "Country", country, 100)
    if iban:
        acc = re.sub(r"[^0-9A-Z]", "", iban.upper())[:35]
        info = ET.SubElement(p, "AccountInfo")
        _txt(info, "AccountNumber", acc)
        _txt(info, "IBAN", acc)


def invoice_element(inv: dict, buyer: dict, account: str | None = None, article: str | None = None,
                    attachment: Path | None = None) -> ET.Element:
    v = inv["vendor"]
    number = inv["invoice_number"]
    currency = inv.get("currency") or "EUR"
    seller_reg = (v.get("reg_code") or v.get("vat_number") or "")[:15]
    buyer_name = buyer.get("name") or inv.get("buyer_name") or ""

    el = ET.Element("Invoice", {"invoiceId": number[:100], "regNumber": (buyer.get("reg_code") or "")[:15],
                                "sellerRegnumber": seller_reg})
    parties = ET.SubElement(el, "InvoiceParties")
    _party(parties, "SellerParty", v["name"], v.get("reg_code"), v.get("vat_number"), v.get("address"),
           v.get("country"), v.get("email"), v.get("iban"), reg_required=True)
    _party(parties, "BuyerParty", buyer_name, buyer.get("reg_code"), buyer.get("vat_number"))

    info = ET.SubElement(el, "InvoiceInformation")
    ET.SubElement(info, "Type", {"type": "CRE" if inv.get("document_type") == "credit_note" else "DEB"})
    _txt(info, "DocumentName", "KREEDITARVE" if inv.get("document_type") == "credit_note" else "ARVE")
    _txt(info, "InvoiceNumber", number, 100)
    ref = re.sub(r"\D", "", inv.get("reference_number") or "")[:20]
    if ref:
        _txt(info, "PaymentReferenceNumber", ref)
    _txt(info, "InvoiceDate", inv["invoice_date"])
    if inv.get("due_date"):
        _txt(info, "DueDate", inv["due_date"])

    lines = inv["lines"]
    net = inv.get("net_total")
    net = sum(l["net_amount"] for l in lines) if net is None else net
    gross = inv.get("gross_total")
    vat_total = inv.get("vat_total")
    if vat_total is None:
        vat_total = (gross - net) if gross is not None else sum(
            l["net_amount"] * (l.get("vat_rate") or 0) / 100 for l in lines)
    gross = net + vat_total if gross is None else gross

    sums = ET.SubElement(el, "InvoiceSumGroup")
    _txt(sums, "InvoiceSum", _dec(net, 4))
    by_rate: dict[float, float] = {}
    for l in lines:
        if l.get("vat_rate") is not None:
            by_rate[float(l["vat_rate"])] = by_rate.get(float(l["vat_rate"]), 0.0) + l["net_amount"]
    for rate, base in sorted(by_rate.items()):
        # one VAT rate on the invoice: use the printed VAT total, so rounding matches the document
        vat_sum = vat_total if len(by_rate) == 1 else base * rate / 100
        vat = ET.SubElement(sums, "VAT", {"vatId": "TAX"})
        _txt(vat, "SumBeforeVAT", _dec(base, 4))
        _txt(vat, "VATRate", _dec(rate))
        _txt(vat, "VATSum", _dec(vat_sum, 4))
        _txt(vat, "Currency", currency)
    _txt(sums, "TotalVATSum", _dec(vat_total))
    _txt(sums, "TotalSum", _dec(gross))
    _txt(sums, "TotalToPay", _dec(gross))
    _txt(sums, "Currency", currency)

    group = ET.SubElement(ET.SubElement(el, "InvoiceItem"), "InvoiceItemGroup")
    for i, l in enumerate(lines, 1):
        item = ET.SubElement(group, "ItemEntry")
        _txt(item, "RowNo", i)
        if article and len(article) <= 20:
            _txt(item, "SellerProductId", article)
        if account:
            journal = ET.SubElement(ET.SubElement(item, "Accounting"), "JournalEntry")
            _txt(journal, "GeneralLedger", account, 20)
            _txt(journal, "Sum", _dec(l["net_amount"], 4))
        _txt(item, "Description", l["description"] or "-", 500)
        qty = l.get("quantity") or 1
        price = l["unit_price_net"]
        if abs(qty * price - l["net_amount"]) > 0.01:  # discounts etc.: keep the row total right
            qty, price = 1, l["net_amount"]
        detail = ET.SubElement(item, "ItemDetailInfo")
        if l.get("unit"):
            _txt(detail, "ItemUnit", l["unit"], 20)
        _txt(detail, "ItemAmount", _dec(qty, 4))
        _txt(detail, "ItemPrice", _dec(price, 4))
        _txt(item, "ItemSum", _dec(l["net_amount"], 4))
        row_vat = 0.0
        if l.get("vat_rate") is not None:
            row_vat = l["net_amount"] * float(l["vat_rate"]) / 100
            vat = ET.SubElement(item, "VAT", {"vatId": "TAX"})
            _txt(vat, "SumBeforeVAT", _dec(l["net_amount"], 4))
            _txt(vat, "VATRate", _dec(l["vat_rate"]))
            _txt(vat, "VATSum", _dec(row_vat, 4))
            _txt(vat, "Currency", currency)
        _txt(item, "ItemTotal", _dec(l["net_amount"] + row_vat, 4))

    if attachment and attachment.exists():
        data = attachment.read_bytes()
        att = ET.SubElement(el, "AttachmentFile")
        _txt(att, "FileName", attachment.name, 100)
        _txt(att, "FileBase64", base64.b64encode(data).decode())
        _txt(att, "FileSize", len(data))

    iban = re.sub(r"[^0-9A-Z]", "", (v.get("iban") or "").upper())[:35]
    pay = ET.SubElement(el, "PaymentInfo")
    _txt(pay, "Currency", currency)
    if ref:
        _txt(pay, "PaymentRefId", ref)
    _txt(pay, "PaymentDescription", _latin(f"Arve {number}", 210))
    _txt(pay, "Payable", "YES" if iban else "NO")  # no bank account on the document: paid by card / cash
    if inv.get("due_date"):
        _txt(pay, "PayDueDate", inv["due_date"])
    _txt(pay, "PaymentTotalSum", _dec(gross))
    _txt(pay, "PayerName", buyer_name, 100)
    _txt(pay, "PaymentId", number, 100)
    _txt(pay, "PayToAccount", iban)
    _txt(pay, "PayToName", v["name"], 100)
    return el


def build_file(invoices: list[ET.Element], file_id: str) -> ET.ElementTree:
    root = ET.Element("E_Invoice")
    header = ET.SubElement(root, "Header")
    _txt(header, "Date", date.today().isoformat())
    _txt(header, "FileId", file_id[:20])
    _txt(header, "Version", VERSION)
    total = 0.0
    for el in invoices:
        root.append(el)
        total += float(el.findtext("InvoiceSumGroup/TotalSum"))
    footer = ET.SubElement(root, "Footer")
    _txt(footer, "TotalNumberInvoices", len(invoices))
    _txt(footer, "TotalAmount", _dec(total))
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return tree


def write_file(tree: ET.ElementTree, path: Path) -> None:
    tree.write(path, encoding="UTF-8", xml_declaration=True)
