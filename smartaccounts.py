"""Minimal SmartAccounts (smartaccounts.ee) REST API client.

Signing scheme (as used by the public client libraries for this API):
  query     = "apikey=<key>&timestamp=<ddMMyyyyHHmmss Europe/Tallinn>[&other=params]"
  signature = hex(HMAC-SHA256(secret, query + raw_json_body))
  URL       = <base>/<endpoint>?<query>&signature=<signature>
Requests more than ~15 minutes off server time are rejected.
Limits: about 60 requests/minute and 1000 requests/day per company.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

DEFAULT_BASE_URL = "https://sa.smartaccounts.eu/api"
TALLINN = ZoneInfo("Europe/Tallinn")


class SmartAccountsError(Exception):
    def __init__(self, status: int, body: str, endpoint: str):
        super().__init__(f"SmartAccounts {endpoint} failed: HTTP {status}: {body[:1000]}")
        self.status = status
        self.body = body
        self.endpoint = endpoint


class SmartAccounts:
    def __init__(self, api_key: str, secret: str, base_url: str = DEFAULT_BASE_URL,
                 timeout: int = 60, min_interval: float = 1.05):
        if not api_key or not secret:
            raise ValueError("SmartAccounts API key and secret are required")
        self.api_key = api_key
        self.secret = secret
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval = min_interval  # stay under 60 req/min
        self._last_call = 0.0
        self.session = requests.Session()

    # ---- low level -------------------------------------------------------
    def _signed_url(self, endpoint: str, params: dict | None, body: str) -> str:
        ts = datetime.now(TALLINN).strftime("%d%m%Y%H%M%S")
        query = f"apikey={self.api_key}&timestamp={ts}"
        if params:
            query += "&" + urlencode({k: v for k, v in params.items() if v not in (None, "")})
        sig = hmac.new(self.secret.encode(), (query + body).encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{self.base_url}/{endpoint}?{query}&signature={sig}"

    def request(self, method: str, endpoint: str, params: dict | None = None, payload=None):
        body = "" if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        for attempt in range(4):
            wait = self.min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            url = self._signed_url(endpoint, params, body)  # re-sign each attempt (fresh timestamp)
            self._last_call = time.monotonic()
            resp = self.session.request(
                method, url,
                data=body.encode("utf-8") if payload is not None else None,
                headers={"Content-Type": "application/json; charset=utf-8"} if payload is not None else {},
                timeout=self.timeout,
            )
            # 503/429 = rate limited, unless it is the "billing error" 503 (inactive subscription)
            if resp.status_code in (429, 503) and "billing error" not in resp.text.lower() and attempt < 3:
                time.sleep([5, 15, 30][attempt])
                continue
            break
        if not 200 <= resp.status_code < 300:
            raise SmartAccountsError(resp.status_code, resp.text, endpoint)
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return resp.text

    def get(self, endpoint, params=None):
        return self.request("GET", endpoint, params)

    def post(self, endpoint, payload, params=None):
        return self.request("POST", endpoint, params, payload)

    @staticmethod
    def _extract_list(data) -> list:
        """List responses wrap the array under a service-specific key (e.g. 'vendors')."""
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            arrays = [v for k, v in data.items() if k != "deleted" and isinstance(v, list)]
            if len(arrays) == 1:
                return arrays[0]
        return []

    def get_list(self, endpoint, params=None, paginate=True) -> list:
        params = dict(params or {})
        if not paginate:
            return self._extract_list(self.get(endpoint, params))
        out = []
        for page in range(1, 200):
            params["pageNumber"] = page
            data = self.get(endpoint, params)
            out.extend(self._extract_list(data))
            if not (isinstance(data, dict) and data.get("hasMoreEntries")):
                break
        return out

    # ---- high level ------------------------------------------------------
    def vat_pcs(self) -> list[dict]:
        return self.get_list("settings/vatpcs:get", paginate=False)

    def accounts(self) -> list[dict]:
        return self.get_list("settings/accounts:get", paginate=False)

    def find_vendors(self, name_or_reg_code: str) -> list[dict]:
        return self.get_list("purchasesales/vendors:get", {"nameOrRegCode": name_or_reg_code})

    def add_vendor(self, payload: dict) -> dict:
        return self.post("purchasesales/vendors:add", payload)

    def find_vendor_invoices(self, vendor_id: str, invoice_number: str,
                             date_from: str = "01.01.2000", date_to: str | None = None) -> list[dict]:
        # the API refuses a search without dateFrom (unless paymentStatus or id is given)
        date_to = date_to or datetime.now(TALLINN).replace(year=datetime.now(TALLINN).year + 1).strftime("%d.%m.%Y")
        found = self.get_list("purchasesales/vendorinvoices:get",
                              {"vendorId": vendor_id, "invoiceNumber": invoice_number,
                               "dateFrom": date_from, "dateTo": date_to})
        # don't rely on the server applying every filter
        return [x for x in found if x.get("vendorId") in (None, vendor_id)
                and str(x.get("invoiceNumber", "")).strip() == invoice_number.strip()]

    def add_vendor_invoice(self, payload: dict) -> dict:
        return self.post("purchasesales/vendorinvoices:add", payload)

    def find_article(self, code: str) -> dict | None:
        found = [a for a in self.get_list("purchasesales/articles:get", {"code": code}, paginate=False)
                 if a.get("code") == code]
        return found[0] if found else None

    def add_article(self, payload: dict) -> dict:
        return self.post("purchasesales/articles:add", payload)

    # ---- files (general/files, ~10 MB limit) -----------------------------
    def list_files(self, doc_type: str, doc_id: str) -> list[dict]:
        return self.get_list("general/files:get", {"docType": doc_type, "docId": doc_id}, paginate=False)

    def add_file(self, doc_type: str, doc_id: str, file_name: str, content: bytes,
                 mime_type: str | None = None, description: str | None = None) -> dict:
        import base64
        payload = {"docType": doc_type, "docId": doc_id, "fileName": file_name,
                   "fileContent": base64.b64encode(content).decode()}
        if mime_type:
            payload["mimeType"] = mime_type
        if description:
            payload["description"] = description
        return self.post("general/files:add", payload)
