#!/usr/bin/env python3
"""Turn a folder of invoice PDFs into purchase invoices (ostuarved) in SmartAccounts.

  python sa_import.py extract  ./pdfs            # PDF -> ./pdfs/_extracted/<name>.json (review/edit these)
  python sa_import.py upload   ./pdfs --dry-run  # show what would be sent
  python sa_import.py upload   ./pdfs            # create vendors + purchase invoices
  python sa_import.py run      ./pdfs            # extract + upload in one go
  python sa_import.py download bolt.csv ./bolt   # download every invoice linked in a CSV into ./bolt
  python sa_import.py run-csv  bolt.csv ./bolt   # download + extract + upload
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
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from smartaccounts import DEFAULT_BASE_URL, SmartAccounts, SmartAccountsError

HERE = Path(__file__).resolve().parent
EXTRACT_DIR = "_extracted"
STATE_FILE = "_uploaded.json"

DEFAULT_CONFIG = {
    "default_account": None,           # ledger account code for expense rows, e.g. "4000"
    "vendor_accounts": {},             # per-vendor override: {"<regCode or name>": "<account>"}
    "row_account_field": "accountPurchase",
    "article_code": None,              # optional SmartAccounts article code to put on every row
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

    def account_for(self, v: dict) -> str | None:
        if self.cfg.get("vendor_override"):
            v = {"name": None, "reg_code": None, **self.cfg["vendor_override"]}
        va = self.cfg["vendor_accounts"]
        return va.get(v.get("reg_code") or "") or va.get(v["name"]) or self.cfg["default_account"]

    def build_invoice(self, inv: dict, vendor_id: str) -> dict:
        account = self.account_for(inv["vendor"])
        rows = []
        for line in inv["lines"]:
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
            vat = self.vat_code(line.get("vat_rate"))
            if vat:
                row["vatPc"] = vat
            if account:
                row[self.cfg["row_account_field"]] = account
            if self.cfg["article_code"]:
                row["code"] = self.cfg["article_code"]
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
            state[digest] = {"file": name, "invoiceId": inv_id, "at": datetime.now().isoformat(timespec="seconds")}
            state_path.write_text(json.dumps(state, indent=2))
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
