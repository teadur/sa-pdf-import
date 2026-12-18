#!/usr/bin/env python3
"""Turn a folder of invoice PDFs into purchase invoices (ostuarved) in SmartAccounts.

  python sa_import.py extract  ./pdfs            # PDF -> ./pdfs/_extracted/<name>.json (review/edit these)
  python sa_import.py upload   ./pdfs --dry-run  # show what would be sent
  python sa_import.py upload   ./pdfs            # create vendors + purchase invoices
  python sa_import.py run      ./pdfs            # extract + upload in one go
  python sa_import.py download bolt.csv ./bolt   # download every invoice linked in a CSV into ./bolt
  python sa_import.py run-csv  bolt.csv ./bolt   # download + extract + upload
  python sa_import.py xml      ./pdfs            # Estonian e-invoice XML (./pdfs/e-arved.xml) for import in the web UI
  python sa_import.py vat-codes                  # list VAT codes in your SmartAccounts company
  python sa_import.py accounts                   # list ledger accounts

Credentials (env vars or a .env file next to this script):
  SA_API_KEY, SA_API_SECRET   - SmartAccounts: Seaded -> API
  ANTHROPIC_API_KEY           - only for extract/run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from smartaccounts import DEFAULT_BASE_URL, SmartAccounts, SmartAccountsError

HERE = Path(__file__).resolve().parent
EXTRACT_DIR = "_extracted"
STATE_FILE = "_uploaded.json"

DEFAULT_CONFIG = {
    "default_account": None,           # ledger account code for expense rows, e.g. "4000"
    "vendor_accounts": {},             # per-vendor override: {"<regCode, VAT no. or name>": "<account>"}
    "vendor_vat": {},                  # per-vendor VAT code for every row, e.g. {"Anthropic, PBC": "24REV"}
    "row_account_field": "accountPurchase",
    "article_code": None,              # SmartAccounts article code for rows (the API requires one)
    "vendor_articles": {},             # per-vendor article code, e.g. {"Anthropic, PBC": "CLAUDE-1"}
    "buyer": {},                       # your company, for the XML export: {"name", "reg_code", "vat_number"}
    "bolt_report": {},                 # rows built from a Bolt Business CSV: {"account": "...", "article": "..."}
    "auto_articles": True,             # vendor not in vendor_articles: create an article per invoice row
    "vat_map": {},                     # {"24": "<vatPc code>"}; empty = auto from settings/vatpcs
    "no_vat_code": None,               # vatPc code for rows without VAT (seller not VAT-registered)
    "vendor_override": None,           # e.g. {"name": "Bolt"}: book every invoice under this one vendor
    "default_due_days": 14,
    "total_tolerance": 0.05,
    "base_url": DEFAULT_BASE_URL,
}


# ---------------------------------------------------------------- helpers
def load_env():
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config(path: Path | None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = path or HERE / "config.json"
    if path.exists():
        cfg.update(json.loads(path.read_text()))
    return cfg


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def pdfs_in(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir()
                  if p.is_file() and p.suffix.lower() in (".pdf", ".html", ".htm"))


def sa_client(cfg) -> SmartAccounts:
    key, secret = os.environ.get("SA_API_KEY"), os.environ.get("SA_API_SECRET")
    if not key or not secret:
        sys.exit("Set SA_API_KEY and SA_API_SECRET (env or .env file).")
    return SmartAccounts(key, secret, cfg["base_url"])


def to_sa_date(iso: str | None) -> str | None:
    if not iso:
        return None
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d.%m.%Y")


def fmt_num(x: float) -> float:
    return round(float(x), 4)


LEGAL_FORMS = {"OU", "AS", "MTU", "SA", "FIE", "TU", "UU", "OY", "OYJ", "AB", "PBC", "INC", "LTD", "LLC",
               "GMBH", "AG", "BV", "SIA", "UAB", "SRL", "SL", "SAS", "SPA", "PLC", "CORP", "CO"}


def vendor_slug(name: str) -> str:
    """'L2 OÜ' -> 'L2', 'Zone Media OÜ' -> 'ZONE-MEDIA', 'Anthropic, PBC' -> 'ANTHROPIC'."""
    import re
    import unicodedata
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().upper()
    words = [w for w in re.split(r"[^A-Z0-9]+", ascii_name) if w and w not in LEGAL_FORMS]
    return "-".join(words[:2])[:20] or "VENDOR"


def article_code_for(inv: dict, idx: int) -> str:
    import re
    number = re.sub(r"[^A-Za-z0-9-]+", "", inv.get("invoice_number") or "")[:30]
    code = f"{vendor_slug(inv['vendor']['name'])}-{number}"
    return f"{code}-{idx}" if len(inv["lines"]) > 1 else code


# ---------------------------------------------------------------- extract
def cmd_extract(folder: Path, force: bool = False, read_pdfs: bool = False):
    from download import bolt_csv_to_json
    if not read_pdfs:
        bolt_csv_to_json(folder)  # Bolt report rows already hold all the data: no need to read those PDFs
    from download import MANIFEST
    client = None  # created only if some file really has to be read
    man = folder / MANIFEST
    hints = {v["file"]: v.get("row") for v in json.loads(man.read_text()).values()} if man.exists() else {}
    out_dir = folder / EXTRACT_DIR
    out_dir.mkdir(exist_ok=True)
    for pdf in pdfs_in(folder):
        out = out_dir / (pdf.stem + ".json")
        if not read_pdfs:
            from download import is_bolt_report
            if is_bolt_report(hints.get(pdf.name)):
                continue  # built from the CSV row above
        if out.exists() and not force:
            print(f"skip   {pdf.name} (already extracted)")
            continue
        print(f"read   {pdf.name} ...", end=" ", flush=True)
        try:
            if client is None:
                import anthropic
                from extract import extract_invoice
                client = anthropic.Anthropic()
            data = extract_invoice(pdf, client, hints.get(pdf.name))
        except Exception as e:  # keep going with the other files
            print(f"FAILED: {e}")
            continue
        data["_source"] = {"file": pdf.name, "sha256": sha256(pdf)}
        out.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        problems = validate(data, DEFAULT_CONFIG["total_tolerance"])
        v = data["vendor"]["name"]
        print(f"ok  {v} #{data.get('invoice_number')} {data.get('gross_total')} {data.get('currency')}"
              + (f"  [CHECK: {'; '.join(problems)}]" if problems else ""))


# ---------------------------------------------------------------- validate
def validate(inv: dict, tol: float) -> list[str]:
    problems = []
    if inv.get("document_type") not in ("invoice", "receipt"):
        problems.append(f"document_type={inv.get('document_type')} (only invoices/receipts are uploaded)")
    if not inv.get("invoice_date"):
        problems.append("missing invoice_date")
    if not inv.get("invoice_number"):
        problems.append("missing invoice_number")
    if not inv.get("lines"):
        problems.append("no lines")
    if (inv.get("currency") or "EUR") != "EUR":
        problems.append(f"currency {inv.get('currency')} - check exchange rate in SmartAccounts")
    net = sum(l["net_amount"] for l in inv.get("lines", []))
    vat = sum(l["net_amount"] * (l["vat_rate"] or 0) / 100 for l in inv.get("lines", []))
    if inv.get("net_total") is not None and abs(net - inv["net_total"]) > tol:
        problems.append(f"lines sum {net:.2f} != net_total {inv['net_total']}")
    if inv.get("gross_total") is not None and abs(net + vat - inv["gross_total"]) > max(tol, 0.01 * len(inv.get("lines", []))):
        problems.append(f"lines+VAT {net + vat:.2f} != gross_total {inv['gross_total']}")
    return problems


# ---------------------------------------------------------------- upload
class Uploader:
    def __init__(self, sa: SmartAccounts | None, cfg: dict, dry_run: bool):
        self.sa, self.cfg, self.dry = sa, cfg, dry_run
        self._vat_map = None
        self._vendor_cache: dict[str, str] = {}
        self._article_cache: set[str] = set()

    def vat_code(self, rate) -> str | None:
        if rate is None:
            return self.cfg.get("no_vat_code")
        key = f"{float(rate):g}"
        if self.cfg["vat_map"]:
            if key not in self.cfg["vat_map"]:
                raise ValueError(f"VAT rate {key}% not in config vat_map")
            return self.cfg["vat_map"][key]
        if self._vat_map is None:
            self._vat_map = {}
            if self.sa:
                for v in self.sa.vat_pcs():
                    pc = v.get("pc")
                    if pc is not None:
                        self._vat_map.setdefault(f"{float(pc):g}", v["vatPc"])
        if key not in self._vat_map:
            if self.dry and not self.sa:
                return f"<vatPc for {key}%>"
            raise ValueError(f"no SmartAccounts VAT code with {key}% - add it to config vat_map "
                             f"(see: python sa_import.py vat-codes)")
        return self._vat_map[key]

    def vendor_id(self, v: dict) -> str:
        if self.cfg.get("vendor_override"):
            v = {"name": None, "reg_code": None, **self.cfg["vendor_override"]}
        key = v.get("reg_code") or v["name"]
        if key in self._vendor_cache:
            return self._vendor_cache[key]
        found = []
        if self.sa:
            for q in filter(None, [v.get("reg_code"), v["name"]]):
                found = [x for x in self.sa.find_vendors(q)
                         if (v.get("reg_code") and x.get("regCode") == v["reg_code"])
                         or x.get("name", "").strip().lower() == v["name"].strip().lower()]
                if found:
                    break
        if found:
            vid = found[0]["id"]
            print(f"         vendor exists: {found[0].get('name')} ({vid})")
        else:
            payload = {"name": v["name"]}
            if v.get("reg_code"):
                payload["regCode"] = v["reg_code"]
            if v.get("vat_number"):
                payload["vatNumber"] = v["vat_number"]
            if v.get("address") or v.get("country"):
                payload["address"] = {k: val for k, val in
                                      {"country": v.get("country"), "address1": v.get("address")}.items() if val}
            if v.get("email"):
                payload["contacts"] = [{"type": "EMAIL", "value": v["email"]}]
            if self.dry:
                print(f"         would create vendor: {json.dumps(payload, ensure_ascii=False)}")
                vid = "<new-vendor-id>"
            else:
                vid = self.sa.add_vendor(payload)["vendorId"]
                print(f"         created vendor {v['name']} ({vid})")
        self._vendor_cache[key] = vid
        return vid

    def per_vendor(self, table: dict, v: dict) -> str | None:
        """Look a vendor up in a config table by registry code, VAT number or exact name."""
        if self.cfg.get("vendor_override"):
            v = {"name": None, "reg_code": None, **self.cfg["vendor_override"]}
        for key in (v.get("reg_code"), v.get("vat_number"), v.get("name")):
            if key and key in table:
                return table[key]
        return None

    def ensure_article(self, inv: dict, line: dict, idx: int, vat: str | None, account: str | None) -> str:
        """Find or create the article for one invoice row: <VENDOR>-<invoice no>[-<row>]."""
        code = article_code_for(inv, idx)
        if code in self._article_cache:
            return code
        if self.sa and self.sa.find_article(code):
            print(f"         article exists: {code}")
        else:
            payload = {
                "code": code,
                "description": line["description"][:250],
                "type": (line.get("item_type") or "SERVICE").upper(),
                "activePurchase": True,
                "activeSales": False,
            }
            if line.get("unit"):
                payload["unit"] = line["unit"]
            # no vatPc on the article: the API rejects purchase-only codes (e.g. 24REV) there,
            # and the invoice row carries its own VAT code anyway
            if account:
                payload["accountPurchase"] = account
            if self.dry:
                print(f"         would create article: {json.dumps(payload, ensure_ascii=False)}")
            else:
                self.sa.add_article(payload)
                print(f"         created article {code} ({payload['type']})")
        self._article_cache.add(code)
        return code

    def account_for(self, v: dict) -> str | None:
        return self.per_vendor(self.cfg["vendor_accounts"], v) or self.cfg["default_account"]

    def build_invoice(self, inv: dict, vendor_id: str) -> dict:
        # rides built from a Bolt report have many one-off issuers: one account/article for all of them
        bolt = (self.cfg.get("bolt_report") or {}) if inv.get("_source", {}).get("from_csv") else {}
        account = self.per_vendor(self.cfg["vendor_accounts"], inv["vendor"]) or bolt.get("account") \
            or self.cfg["default_account"]
        vendor_vat = self.per_vendor(self.cfg.get("vendor_vat") or {}, inv["vendor"])
        fixed_article = self.per_vendor(self.cfg.get("vendor_articles") or {}, inv["vendor"]) or bolt.get("article")
        rows = []
        for i, line in enumerate(inv["lines"], 1):
            row = {
                "description": line["description"][:250],
                "quantity": fmt_num(line["quantity"] or 1),
                "price": fmt_num(line["unit_price_net"]),
            }
            # fall back to net_amount if quantity*price doesn't match (e.g. discounts)
            if abs(row["quantity"] * row["price"] - line["net_amount"]) > 0.01:
                row["quantity"], row["price"] = 1, fmt_num(line["net_amount"])
            if line.get("unit"):
                row["unit"] = line["unit"]
            vat = vendor_vat or self.vat_code(line.get("vat_rate"))
            if vat:
                row["vatPc"] = vat
            if account:
                row[self.cfg["row_account_field"]] = account
            article = fixed_article
            if not article and self.cfg.get("auto_articles"):
                article = self.ensure_article(inv, line, i, vat, account)
            article = article or self.cfg["article_code"]
            if article:
                row["code"] = article
            rows.append(row)
        due = inv.get("due_date") or (
            date.fromisoformat(inv["invoice_date"]) + timedelta(days=self.cfg["default_due_days"])).isoformat()
        payload = {
            "vendorId": vendor_id,
            "date": to_sa_date(inv["invoice_date"]),
            "dueDate": to_sa_date(due),
            "invoiceNumber": inv["invoice_number"],
            "currency": inv.get("currency") or "EUR",
            "isCalculateVat": True,
            "rows": rows,
        }
        if inv.get("reference_number"):
            payload["referenceNumber"] = inv["reference_number"]
        payload["comment"] = f"Imported from {inv['_source']['file']}"
        return payload

    def upload(self, inv: dict) -> str | None:
        vid = self.vendor_id(inv["vendor"])
        if self.sa and not vid.startswith("<"):
            existing = self.sa.find_vendor_invoices(vid, inv["invoice_number"])
            if self.cfg.get("vendor_override"):
                # many issuers under one vendor: an equal invoice number alone doesn't mean a duplicate
                existing = [e for e in existing if e.get("date") == to_sa_date(inv["invoice_date"])
                            and (e.get("totalAmount") is None or inv.get("gross_total") is None
                                 or abs(float(e["totalAmount"]) - inv["gross_total"]) < 0.01)]
            if existing:
                print(f"         already in SmartAccounts (id {existing[0].get('id')}) - skipped")
                return existing[0].get("id")
        payload = self.build_invoice(inv, vid)
        if self.dry:
            print("         would create purchase invoice:\n"
                  + "\n".join("           " + l for l in json.dumps(payload, ensure_ascii=False, indent=2).splitlines()))
            return None
        res = self.sa.add_vendor_invoice(payload)
        print(f"         created purchase invoice id={res.get('invoiceId')} total={res.get('totalAmount')}")
        expected = inv.get("gross_total")
        if expected is not None and res.get("totalAmount") is not None \
                and abs(float(res["totalAmount"]) - expected) > self.cfg["total_tolerance"]:
            print(f"         WARNING: SmartAccounts total {res['totalAmount']} != document total {expected} - check VAT codes")
        return res.get("invoiceId")


MIME = {".pdf": "application/pdf", ".html": "text/html", ".htm": "text/html"}


def attach_source(sa: SmartAccounts, folder: Path, file_name: str, invoice_id: str) -> str:
    """Attach the original document to the purchase invoice, unless a file with that name is already there."""
    path = folder / file_name
    if not path.exists():
        return f"source file {file_name} not found - not attached"
    # SmartAccounts rewrites some characters in stored names (ZONE.EU.x.pdf -> ZONE_EU_x.pdf)
    norm = lambda n: re.sub(r"[^a-z0-9]+", "_", Path(n).stem.lower()) + Path(n).suffix.lower()
    if any(norm(f.get("fileName") or "") == norm(file_name) for f in sa.list_files("VENDOR_INVOICE", invoice_id)):
        return f"{file_name} already attached"
    sa.add_file("VENDOR_INVOICE", invoice_id, file_name, path.read_bytes(),
                MIME.get(path.suffix.lower()), "Original document")
    return f"attached {file_name}"


def cmd_attach(folder: Path, cfg: dict):
    """Attach the source files to invoices uploaded earlier (recorded in _uploaded.json)."""
    state_path = folder / STATE_FILE
    if not state_path.exists():
        sys.exit(f"No {state_path} - nothing uploaded from this folder yet.")
    state = json.loads(state_path.read_text())
    sa = sa_client(cfg)
    for digest, entry in state.items():
        if entry.get("attached"):
            continue
        try:
            msg = attach_source(sa, folder, entry["file"], entry["invoiceId"])
        except SmartAccountsError as e:
            msg = f"FAILED: {e}"
        print(f"{entry['file']}: {msg}")
        if msg.startswith(("attached", "already")):
            entry["attached"] = True
            state_path.write_text(json.dumps(state, indent=2))


def cmd_xml(folder: Path, cfg: dict, out: Path | None = None, include_uploaded: bool = False,
            split: bool = False, embed_pdf: bool = True, force: bool = False):
    """Write the extracted invoices as Estonian e-invoice XML (standard 1.2), for import in the web UI."""
    import einvoice
    ex_dir = folder / EXTRACT_DIR
    if not ex_dir.exists():
        sys.exit(f"No {ex_dir} - run 'extract' first.")
    state_path = folder / STATE_FILE
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    up = Uploader(None, cfg, True)  # only for the config lookups; nothing is sent anywhere
    buyer = cfg.get("buyer") or {}
    if not buyer.get("reg_code"):
        print('NOTE: no "buyer" in config.json - the buyer registry code is left empty in the XML.\n')
    elements = []
    skipped = failed = 0
    for jf in sorted(ex_dir.glob("*.json")):
        inv = json.loads(jf.read_text())
        name = inv["_source"]["file"]
        if inv["_source"].get("sha256") in state and not include_uploaded:
            print(f"skip   {name} (already uploaded over the API; use --all to include it)")
            skipped += 1
            continue
        problems = validate(inv, cfg["total_tolerance"])
        hard = [x for x in problems if x.startswith(("document_type", "missing", "no lines"))]
        if problems and (hard or not force):
            print(f"review {name}: {'; '.join(problems)}" + ("" if hard else "  (fix the JSON or use --force)"))
            failed += 1
            continue
        bolt = (cfg.get("bolt_report") or {}) if inv["_source"].get("from_csv") else {}
        account = up.per_vendor(cfg["vendor_accounts"], inv["vendor"]) or bolt.get("account") or cfg["default_account"]
        article = up.per_vendor(cfg.get("vendor_articles") or {}, inv["vendor"]) or bolt.get("article")
        el = einvoice.invoice_element(inv, buyer, account, article, (folder / name) if embed_pdf else None)
        elements.append((jf.stem, el))
        print(f"xml    {name}: {inv['vendor']['name']} #{inv['invoice_number']} {inv.get('gross_total')} "
              f"{inv.get('currency') or 'EUR'}")
    if not elements:
        print(f"\nNothing to write: {skipped} skipped, {failed} need attention.")
        return
    if split:
        out_dir = out or folder / "_einvoice"
        out_dir.mkdir(parents=True, exist_ok=True)
        for stem, el in elements:
            einvoice.write_file(einvoice.build_file([el], stem), out_dir / f"{stem}.xml")
        where = f"{len(elements)} files in {out_dir}"
    else:
        out = out or folder / "e-arved.xml"
        einvoice.write_file(einvoice.build_file([el for _, el in elements], folder.resolve().name), out)
        where = str(out)
    print(f"\nDone: {len(elements)} invoices -> {where}; {skipped} skipped, {failed} need attention.")


def cmd_upload(folder: Path, cfg: dict, dry_run: bool, offline: bool = False, force: bool = False):
    ex_dir = folder / EXTRACT_DIR
    if not ex_dir.exists():
        sys.exit(f"No {ex_dir} - run 'extract' first.")
    state_path = folder / STATE_FILE
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    sa = None if offline else sa_client(cfg)
    up = Uploader(sa, cfg, dry_run)
    if not cfg["default_account"] and not cfg["vendor_accounts"] and not cfg["article_code"]:
        print("NOTE: no default_account/article_code in config.json - rows go in without a ledger account.\n")
    ok = skipped = failed = 0
    for jf in sorted(ex_dir.glob("*.json")):
        inv = json.loads(jf.read_text())
        digest = inv["_source"]["sha256"]
        name = inv["_source"]["file"]
        if digest in state and not dry_run:
            print(f"skip   {name} (uploaded before: {state[digest]['invoiceId']})")
            skipped += 1
            continue
        problems = validate(inv, cfg["total_tolerance"])
        print(f"{'plan' if dry_run else 'upload'} {name}: {inv['vendor']['name']} #{inv.get('invoice_number')} "
              f"{inv.get('gross_total')} {inv.get('currency') or 'EUR'}")
        hard = [p for p in problems if p.startswith(("document_type", "missing", "no lines"))]
        if problems and (hard or not force):
            print(f"         NEEDS REVIEW: {'; '.join(problems)}"
                  + ("" if hard else "  (fix the JSON or use --force)"))
            failed += 1
            continue
        try:
            inv_id = up.upload(inv)
        except (SmartAccountsError, ValueError) as e:
            print(f"         FAILED: {e}")
            failed += 1
            continue
        if inv_id and not dry_run:
            entry = {"file": name, "invoiceId": inv_id, "at": datetime.now().isoformat(timespec="seconds")}
            try:
                msg = attach_source(sa, folder, name, inv_id)
                entry["attached"] = msg.startswith(("attached", "already"))
            except SmartAccountsError as e:
                msg = f"attaching {name} FAILED: {e} (retry with: attach {folder})"
            print(f"         {msg}")
            state[digest] = entry
            state_path.write_text(json.dumps(state, indent=2))
        elif dry_run and not offline:
            print(f"         would attach {name}")
        ok += 1
    print(f"\nDone: {ok} {'planned' if dry_run else 'uploaded'}, {skipped} skipped, {failed} need attention.")


# ---------------------------------------------------------------- main
def main():
    load_env()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, help="config.json path (default: next to this script)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("extract", "upload", "run"):
        p = sub.add_parser(name)
        p.add_argument("folder", type=Path)
        if name != "upload":
            p.add_argument("--read-pdfs", action="store_true",
                           help="read every file with Claude, even when the CSV row already has the data")
        p.add_argument("--force", action="store_true",
                       help="extract: re-read already extracted PDFs; upload: upload despite total mismatches")
        if name != "extract":
            p.add_argument("--dry-run", action="store_true", help="print payloads, create nothing")
            p.add_argument("--offline", action="store_true", help="with --dry-run: don't call SmartAccounts at all")
    for name in ("download", "run-csv"):
        p = sub.add_parser(name, help="download invoices linked in a CSV" + (" and import them" if name == "run-csv" else ""))
        p.add_argument("csv", type=Path)
        p.add_argument("folder", type=Path, help="where to save the downloaded invoices")
        p.add_argument("--column", help="CSV column with the links (default: auto-detect)")
        p.add_argument("--cookie", help="Cookie header value, if the links need you to be logged in")
        if name == "run-csv":
            p.add_argument("--force", action="store_true")
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--offline", action="store_true")
            p.add_argument("--read-pdfs", action="store_true")
    sub.add_parser("attach", help="attach the source files to invoices uploaded earlier").add_argument("folder", type=Path)
    p = sub.add_parser("xml", help="write Estonian e-invoice XML (standard 1.2) for import in the web UI")
    p.add_argument("folder", type=Path)
    p.add_argument("--out", type=Path, help="output file (or folder with --split); default <folder>/e-arved.xml")
    p.add_argument("--all", action="store_true", help="include invoices already uploaded over the API")
    p.add_argument("--split", action="store_true", help="one XML file per invoice, in <folder>/_einvoice/")
    p.add_argument("--no-pdf", action="store_true", help="don't embed the original document in the XML")
    p.add_argument("--force", action="store_true", help="include invoices whose totals don't add up")
    sub.add_parser("vat-codes")
    sub.add_parser("accounts")
    a = ap.parse_args()
    cfg = load_config(a.config)

    if a.cmd == "vat-codes":
        for v in sa_client(cfg).vat_pcs():
            print(f"{v.get('vatPc'):<12} {v.get('pc')!s:>6}%  {v.get('descriptionEt') or v.get('descriptionEn') or ''}")
    elif a.cmd == "accounts":
        for acc in sa_client(cfg).accounts():
            print(f"{acc.get('code'):<10} {acc.get('type', ''):<10} {acc.get('descriptionEt') or acc.get('descriptionEn') or ''}")
    elif a.cmd == "download":
        from download import download_from_csv
        download_from_csv(a.csv, a.folder, a.column, a.cookie or os.environ.get("DOWNLOAD_COOKIE"))
    elif a.cmd == "xml":
        cmd_xml(a.folder, cfg, a.out, a.all, a.split, not a.no_pdf, a.force)
    elif a.cmd == "attach":
        cmd_attach(a.folder, cfg)
    elif a.cmd == "extract":
        cmd_extract(a.folder, a.force, a.read_pdfs)
    else:
        if a.offline and not a.dry_run:
            sys.exit("--offline only works together with --dry-run")
        if a.cmd == "run-csv":
            from download import download_from_csv
            download_from_csv(a.csv, a.folder, a.column, a.cookie or os.environ.get("DOWNLOAD_COOKIE"))
        if a.cmd in ("run", "run-csv"):
            cmd_extract(a.folder, read_pdfs=a.read_pdfs)
        cmd_upload(a.folder, cfg, a.dry_run, a.offline, a.force)


if __name__ == "__main__":
    main()
