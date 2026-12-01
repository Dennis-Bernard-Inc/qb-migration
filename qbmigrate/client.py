"""Thin QuickBooks Online Accounting API client with retries and throttling."""
from __future__ import annotations

import time

import requests

from .auth import TokenManager
from .config import MINOR_VERSION, Config


class QBOError(Exception):
    def __init__(self, status: int, body: dict | str):
        self.status = status
        self.body = body
        self.errors = []
        if isinstance(body, dict):
            fault = body.get("Fault") or body.get("fault") or {}
            self.errors = fault.get("Error") or fault.get("error") or []
        super().__init__(self.summary())

    @property
    def codes(self) -> set[str]:
        return {str(e.get("code")) for e in self.errors}

    def summary(self) -> str:
        if self.errors:
            return "; ".join(
                f"[{e.get('code')}] {e.get('Message') or e.get('message')}: "
                f"{e.get('Detail') or e.get('detail') or ''}".strip()
                for e in self.errors
            )
        return f"HTTP {self.status}: {self.body}"


def q(value: str) -> str:
    """Quote a string literal for the QBO query language."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class QBOClient:
    # QBO allows 500 requests/minute per company; stay comfortably under it.
    MIN_INTERVAL = 0.15

    def __init__(self, cfg: Config, tokens: TokenManager):
        self.cfg = cfg
        self.tokens = tokens
        self.session = requests.Session()
        self._last = 0.0

    @property
    def base(self) -> str:
        return f"{self.cfg.api_base}/v3/company/{self.tokens.realm_id}"

    def _request(self, method: str, path: str, **kw) -> dict:
        params = {"minorversion": MINOR_VERSION, **kw.pop("params", {})}
        refreshed = False
        for attempt in range(6):
            wait = self.MIN_INTERVAL - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            headers = {
                "Authorization": f"Bearer {self.tokens.access_token()}",
                "Accept": "application/json",
            }
            if "json" in kw:
                headers["Content-Type"] = "application/json"
            try:
                resp = self.session.request(method, self.base + path, params=params,
                                            headers=headers, timeout=60, **kw)
            except requests.RequestException:
                if attempt == 5:
                    raise
                time.sleep(2 ** attempt)
                continue
            if resp.status_code == 401 and not refreshed:
                self.tokens.refresh()
                refreshed = True
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(int(resp.headers.get("Retry-After", 0)) or 2 ** (attempt + 1))
                continue
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
            if resp.status_code >= 400 or (isinstance(body, dict) and "Fault" in body):
                raise QBOError(resp.status_code, body)
            return body
        raise RuntimeError("unreachable")

    # --- API helpers -------------------------------------------------------
    def query(self, sql: str) -> list[dict]:
        """Run a query and page through all results."""
        out: list[dict] = []
        start, page = 1, 1000
        while True:
            body = self._request("GET", "/query",
                                 params={"query": f"{sql} STARTPOSITION {start} MAXRESULTS {page}"})
            qr = body.get("QueryResponse", {})
            rows = next((v for k, v in qr.items() if isinstance(v, list)), [])
            out.extend(rows)
            if len(rows) < page:
                return out
            start += page

    def create(self, entity: str, payload: dict) -> dict:
        body = self._request("POST", f"/{entity.lower()}", json=payload)
        return body[entity]

    def read(self, entity: str, qbo_id: str) -> dict:
        return self._request("GET", f"/{entity.lower()}/{qbo_id}")[entity]

    def sparse_update(self, entity: str, payload: dict) -> dict:
        body = self._request("POST", f"/{entity.lower()}", json={**payload, "sparse": True})
        return body[entity]

    def preferences(self) -> dict:
        return self._request("GET", "/preferences")["Preferences"]

    def company_info(self) -> dict:
        return self._request("GET", f"/companyinfo/{self.tokens.realm_id}")["CompanyInfo"]
