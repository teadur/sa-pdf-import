"""Download invoice files linked from a CSV export (e.g. Bolt / Bolt Business ride report)."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests

MANIFEST = "_downloads.json"
LINK_HINTS = ("invoice", "arve", "receipt", "kviitung", "pdf", "document", "link", "url")
ID_HINTS = ("invoice number", "invoice no", "arve nr", "order id", "ride id", "trip id", "id")


def read_csv(path: Path) -> tuple[list[str], list[dict]]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1257", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    try:
        dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(text.splitlines(), dialect=dialect)
    rows = [r for r in reader if any((v or "").strip() for v in r.values())]
    return reader.fieldnames or [], rows


def find_link_columns(headers: list[str], rows: list[dict]) -> list[str]:
    cols = [h for h in headers if any(str(r.get(h) or "").strip().startswith("http") for r in rows[:50])]
    # columns whose name looks like an invoice link first
    return sorted(cols, key=lambda h: not any(k in h.lower() for k in LINK_HINTS))


def find_id_column(headers: list[str]) -> str | None:
    low = {h.lower().strip(): h for h in headers}
    for hint in ID_HINTS:
        for name, orig in low.items():
            if name == hint or name.startswith(hint):
                return orig
    return None


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")[:80]


def download_from_csv(csv_path: Path, out_dir: Path, column: str | None = None,
                      cookie: str | None = None, delay: float = 0.5) -> None:
    headers, rows = read_csv(csv_path)
    if not rows:
        raise SystemExit(f"{csv_path}: no rows")
    if column:
        if column not in headers:
            raise SystemExit(f"column '{column}' not found. Columns: {', '.join(headers)}")
        link_cols = [column]
    else:
        link_cols = find_link_columns(headers, rows)
        if not link_cols:
            raise SystemExit(f"No column with http links found. Columns: {', '.join(headers)}")
        if len(link_cols) > 1:
            print(f"Link columns found: {link_cols} - using '{link_cols[0]}' (choose another with --column)")
        link_cols = link_cols[:1]
    col = link_cols[0]
    id_col = find_id_column(headers)
    print(f"{len(rows)} rows, links from column '{col}'" + (f", file names from '{id_col}'" if id_col else ""))

    out_dir.mkdir(parents=True, exist_ok=True)
    man_path = out_dir / MANIFEST
    manifest = json.loads(man_path.read_text()) if man_path.exists() else {}
    sess = requests.Session()
    sess.headers["User-Agent"] = "Mozilla/5.0 (invoice-downloader)"
    if cookie:
        sess.headers["Cookie"] = cookie

    ok = skipped = failed = 0
    for i, row in enumerate(rows, 1):
        url = (row.get(col) or "").strip()
        if not url.startswith("http"):
            continue
        if url in manifest and (out_dir / manifest[url]["file"]).exists():
            skipped += 1
            continue
        base = safe_name(row.get(id_col) or "") if id_col else ""
        base = base or safe_name(parse_qs(urlparse(url).query).get("i", [""])[0])  # Bolt doclink invoice id
        base = base or f"{i:04d}_{hashlib.sha1(url.encode()).hexdigest()[:8]}"
        try:
            r = sess.get(url, timeout=60, allow_redirects=True)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"FAILED row {i}: {e}")
            failed += 1
            continue
        body = r.content
        ctype = r.headers.get("Content-Type", "").lower()
        if body[:5] == b"%PDF-":
            ext = ".pdf"
        elif "html" in ctype or body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
            ext = ".html"
            low = body.lower()
            if (b"password" in low and b"<form" in low) or "login" in urlparse(r.url).path.lower():
                print(f"FAILED row {i}: link leads to a login page ({r.url}) - see README (--cookie)")
                failed += 1
                continue
        else:
            print(f"FAILED row {i}: unexpected content type '{ctype}' from {url}")
            failed += 1
            continue
        fname = base + ext
        n = 2
        while (out_dir / fname).exists():
            fname = f"{base}_{n}{ext}"
            n += 1
        (out_dir / fname).write_bytes(body)
        manifest[url] = {"file": fname, "row": row}
        man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        print(f"saved  {fname}")
        ok += 1
        time.sleep(delay)
    print(f"\nDownloads: {ok} new, {skipped} already there, {failed} failed -> {out_dir}")


# ---------------------------------------------------------------- Bolt Business report -> invoice JSON
BOLT_COLUMNS = {"user_invoice_link", "total_price", "ride_start", "driver_official_name"}


def is_bolt_report(row: dict | None) -> bool:
    return bool(row) and BOLT_COLUMNS <= set(row)


def _num(x) -> float | None:
    x = (x or "").strip().replace(",", ".")
    return float(x) if x else None


def local_day(ts: str, tz: str = "Europe/Tallinn") -> str:
    """'2026-10-01T21:48:27.000Z' -> '2026-10-02': Bolt reports times in UTC, invoices use local dates."""
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return ts[:10]
    if dt.tzinfo is None:
        return dt.date().isoformat()
    return dt.astimezone(ZoneInfo(tz)).date().isoformat()


def bolt_row_to_invoice(row: dict, file_name: str | None) -> dict:
    """Build the same JSON the PDF extractor produces, straight from a Bolt invoicing-report row."""
    link = row["user_invoice_link"]
    invoice_id = parse_qs(urlparse(link).query).get("i", [""])[0]
    gross = _num(row["total_price"])
    vat = _num(row.get("vat")) or 0.0
    net = round(gross - vat, 2)
    rate = round(vat / net * 100) if vat and net else None
    # The issuer is the driver / taxi company unless the report names another issuer
    name = (row.get("invoice_from_name") or "").strip() or row["driver_official_name"].strip()
    vat_code = (row.get("invoice_from_vat_code") or "").strip() or (row.get("driver_vat_code") or "").strip()
    day = local_day(row["ride_start"])
    route = " → ".join(x for x in ((row.get("from") or "").split(",")[0], (row.get("to") or "").split(",")[0]) if x)
    notes = []
    if _num(row.get("ride_price")) not in (None, gross):
        notes.append(f"ride_price {row['ride_price']} differs from total_price {row['total_price']}")
    return {
        "document_type": "invoice",
        "vendor": {"name": name, "reg_code": None, "vat_number": vat_code or None, "address": None,
                   "country": "EE" if (row.get("country_name") or "") == "Estonia" else None,
                   "email": None, "iban": None},
        "buyer_name": None,
        "invoice_number": invoice_id or link,
        "invoice_date": day,
        "due_date": day,  # already paid through Bolt
        "reference_number": None,
        "currency": (row.get("currency") or "EUR").upper(),
        "net_total": net,
        "vat_total": vat,
        "gross_total": gross,
        "lines": [{
            "description": f"Taxi {day} {route} ({row.get('search_category') or 'Bolt'})".strip(),
            "quantity": 1, "unit": None, "unit_price_net": net, "vat_rate": rate, "net_amount": net,
            "item_type": "SERVICE",
        }],
        "extraction_notes": "; ".join(notes) or None,
        "_source": {"file": file_name or invoice_id, "from_csv": True, "link": link},
    }


def bolt_csv_to_json(folder: Path) -> int:
    """Write _extracted/*.json for every downloaded file that came from a Bolt report row."""
    man_path = folder / MANIFEST
    if not man_path.exists():
        return 0
    out_dir = folder / "_extracted"
    out_dir.mkdir(exist_ok=True)
    n = 0
    for url, entry in json.loads(man_path.read_text()).items():
        if not is_bolt_report(entry.get("row")):
            continue
        out = out_dir / (Path(entry["file"]).stem + ".json")
        if out.exists():
            continue
        inv = bolt_row_to_invoice(entry["row"], entry["file"])
        inv["_source"]["sha256"] = hashlib.sha256((folder / entry["file"]).read_bytes()).hexdigest()
        out.write_text(json.dumps(inv, ensure_ascii=False, indent=2))
        print(f"csv    {entry['file']}: {inv['vendor']['name']} {inv['invoice_date']} {inv['gross_total']} {inv['currency']}")
        n += 1
    return n
