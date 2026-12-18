# PDF invoices → SmartAccounts purchase invoices

Reads a folder of invoice PDFs with Claude, then creates the vendors and purchase invoices
(ostuarved) in SmartAccounts over its API.

## Setup
```
pip install -r requirements.txt
cp .env.example .env               # fill in SA_API_KEY, SA_API_SECRET, ANTHROPIC_API_KEY
cp config.example.json config.json # set your expense account(s)
python sa_import.py vat-codes      # check your VAT codes; the tool maps 24/22/13/9/0 % to them automatically
python sa_import.py accounts       # pick the ledger account(s) for config.json
```

## Use
```
python sa_import.py extract ~/arved            # PDFs -> ~/arved/_extracted/*.json
#   review/fix the JSON files if needed
python sa_import.py upload  ~/arved --dry-run  # show what would be created
python sa_import.py upload  ~/arved            # create it
```
or `python sa_import.py run ~/arved` to do both in one go.

What it does for each PDF:
1. Claude extracts the vendor (name, registry code, VAT number), invoice number, dates, line items and VAT rates.
2. The totals are checked: the lines plus VAT must equal the invoice total. If they don't, the invoice is
   flagged **NEEDS REVIEW** and is not uploaded. Fix the JSON, or pass `--force`.
3. It finds the vendor in SmartAccounts by registry code or name, and creates the vendor if missing.
4. It skips invoices that already exist (same vendor + invoice number) and creates the purchase invoice.
5. Uploaded files are recorded in `_uploaded.json` by file hash, so re-running is safe.

Credit notes and other documents are flagged and skipped. Non-EUR invoices are flagged for review.

## Invoices linked from a CSV (Bolt and similar)
```
python sa_import.py download rides.csv ~/bolt             # download every linked invoice into ~/bolt
python sa_import.py extract  ~/bolt
python sa_import.py upload   ~/bolt --dry-run
python sa_import.py upload   ~/bolt
```
or `python sa_import.py run-csv rides.csv ~/bolt` to do all of it in one go (add `--dry-run` the first time).

- The link column is found automatically; pass `--column "Invoice link"` if it picks the wrong one.
  The file names come from an ID column (ride ID / invoice no.) when there is one.
- Links can point to PDFs or to HTML receipt pages; both work.
- Each CSV row is given to Claude as a cross-check, so a mismatch between the CSV price and the invoice is noted.
- If the links need you to be logged in, you will see "link leads to a login page". Copy the `Cookie`
  header from your browser (F12 → Network → click the link → Request Headers) and pass it with
  `--cookie "..."` or `DOWNLOAD_COOKIE` in `.env`. Treat it like a password.
- Re-running is safe: already-downloaded links, already-extracted files and already-uploaded invoices are skipped.
- Taxi rides are often invoiced by the individual driver. To avoid one SmartAccounts vendor per driver,
  set `"vendor_override": {"name": "Bolt"}` in config.json and every invoice goes under that one vendor.
  The driver's name is still in the extracted JSON.

### Bolt Business invoicing report
The monthly report (`user_invoicing_report_YYYYMM.csv`) is recognised automatically. Its rows already
contain the date, price, VAT and the driver's company, so the invoices are built from the CSV.
Claude isn't needed and no Claude API key is required. Each PDF is still downloaded and kept as the original document.
- Vendor = `invoice_from_name` if set, otherwise `driver_official_name`; VAT number from the matching column.
- Invoice number = Bolt's invoice id from the link (e.g. `89176698-EE1126-3065`).
- Amount = `total_price`; VAT = the `vat` column (empty = no VAT, so set `no_vat_code`).
- Use `--read-pdfs` to have Claude read the PDFs instead (e.g. to get the printed invoice number).

## E-invoice XML for import in the web UI
```
python sa_import.py xml ~/arved            # -> ~/arved/e-arved.xml
```
Writes the extracted invoices as one Estonian e-invoice file (standard 1.2, `E_Invoice`), for
SmartAccounts "Arvete import" → "Laadi üles uus XML fail" or any other software that imports e-invoices.
It needs no API keys and sends nothing anywhere.

- Invoices already uploaded over the API (`_uploaded.json`) are left out, so the same invoice isn't booked
  twice. `--all` includes them.
- `--split` writes one file per invoice into `_einvoice/`; `--out` sets the file (or folder) name.
- The original PDF is embedded in each invoice (`AttachmentFile`); `--no-pdf` leaves it out.
- Each row carries the ledger account from your config (`Accounting/JournalEntry/GeneralLedger`) and the
  vendor's fixed article code (`SellerProductId`).
- The standard only has VAT rates, not SmartAccounts VAT codes: reverse-charge rows are written as 0 % and
  rows from non-VAT-registered sellers have no VAT. Set codes like `24REV` in SmartAccounts after the import.
- Sellers must have a registry code in the standard; for a foreign company its VAT number is used.
- Set `"buyer"` in config.json so your own company is filled in.

## Config (`config.json`)
| key | meaning |
|---|---|
| `default_account` | expense account code for invoice rows |
| `vendor_accounts` | per-vendor account, keyed by registry code or exact name |
| `row_account_field` | JSON field for the account on a row (default `accountPurchase`) |
| `vendor_articles` | per-vendor article code, keyed by registry code, VAT number or exact name |
| `auto_articles` | `true` (default): for a vendor not in `vendor_articles`, create an article per invoice row,
  coded `<VENDOR>-<invoice no>[-<row>]`, as PRODUCT or SERVICE with the row's account |
| `article_code` | fallback article code when `auto_articles` is off (SmartAccounts requires one per row) |
| `buyer` | your company for the XML export: `{"name": "...", "reg_code": "...", "vat_number": "..."}` |
| `bolt_report` | account and article for rides built from a Bolt Business CSV, e.g. `{"account": "40679", "article": "Sõidutasu"}` |
| `vendor_vat` | per-vendor VAT code for every row, e.g. `24REV` for reverse charge |
| `vat_map` | manual `{"24": "<vatPc>"}` mapping; empty = auto from your SmartAccounts VAT codes |
| `vendor_override` | e.g. `{"name": "Bolt"}`: book every invoice under this vendor |
| `no_vat_code` | VAT code for rows without VAT (e.g. drivers who aren't VAT-registered); see `vat-codes` |
| `default_due_days` | due date if the PDF has none |

## Notes
- API rate limits: 60 requests/min and 1000/day. The tool throttles itself to stay under the per-minute
  limit. Each invoice uses about 3–5 requests.
- Claude cost: roughly one request per PDF.
- The original PDF/HTML is attached to the purchase invoice (SmartAccounts `general/files`, ~10 MB limit).
  For invoices uploaded before this existed, run `python sa_import.py attach <folder>`.
