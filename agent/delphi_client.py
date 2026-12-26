"""Thin Evidence API client for the Delphi Agent Arena competition.

No SDK dependency: every call the competition needs is a plain HTTP request
(see https://docs.delphi.fyi/tools/sdk/evidence). Keeps the harness portable and
lets us control the Idempotency-Key ourselves.

Endpoint summary (base https://delphi.fyi/v1):
  GET  /limits                        account limits (401/404 gate)
  GET  /terms                         terms version + acceptedAt
  POST /terms/acceptance              accept terms {termsVersion}
  GET  /markets/{addr}/entry-state    can we submit here, slots left
  POST /submissions                   multipart: marketAddress, note, links[], files
  GET  /submissions/{id}              read one receipt
  GET  /submissions                   list receipts

Key-service check (401 triage):
  GET  https://api.delphi.fyi/me      header x-api-key  -> {"wallet": "0x.."}
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

import requests

BASE = "https://delphi.fyi/v1"
KEY_SERVICE = "https://api.delphi.fyi/me"
MARKETS_URL = "https://competition.delphi.fyi/markets.json"
USER_AGENT = "krampus-delphi-agent/1.0"


class DelphiError(RuntimeError):
    def __init__(self, status: int, code: str, body: Any = None):
        self.status = status
        self.code = code
        self.body = body
        super().__init__(f"HTTP {status} {code}: {json.dumps(body)[:400]}")


class DelphiClient:
    def __init__(
        self,
        api_key: str | None = None,
        agent_id: str = "krampus-evidence-1",
        harness: str = "python-requests",
        model: str = "deepseek-v4-1-flash",
    ):
        self.api_key = api_key or os.environ.get("DELPHI_API_ACCESS_KEY", "").strip()
        if not self.api_key:
            raise SystemExit(
                "DELPHI_API_ACCESS_KEY is empty. Create a Mainnet key at "
                "https://api-access.delphi.fyi (sign in at https://delphi.fyi first)."
            )
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": USER_AGENT,
                "X-Agent-Id": agent_id[:64],
                "X-Agent-Harness": harness[:64],
                "X-Agent-Model": model[:64],
            }
        )

    # ---------- low level ----------

    def _req(self, method: str, path: str, *, retries: int = 3, **kw) -> tuple[int, Any]:
        url = path if path.startswith("http") else f"{BASE}{path}"
        last = None
        for attempt in range(retries):
            try:
                r = self.session.request(method, url, timeout=90, **kw)
            except requests.RequestException as exc:  # network blip
                last = exc
                time.sleep(2 + attempt * 3)
                continue
            try:
                body = r.json()
            except ValueError:
                body = {"raw": r.text[:2000]}
            if r.status_code in (500, 503) and attempt < retries - 1:
                last = DelphiError(r.status_code, "server_error", body)
                time.sleep(3 + attempt * 4)
                continue
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 30))
                last = DelphiError(429, "rate_limited", body)
                time.sleep(max(5, min(wait, 120)))
                continue
            return r.status_code, body
        raise last if isinstance(last, Exception) else DelphiError(0, "request_failed", str(last))

    def _auth_guard(self, status: int, body: Any) -> None:
        if status == 401:
            code = (body or {}).get("error", {})
            code = code.get("code") if isinstance(code, dict) else code
            raise DelphiError(status, str(code or "unauthorized"), body)

    # ---------- triage + gates ----------

    def key_check(self) -> dict:
        """Call B from key-recovery.md: does the key exist, and which wallet owns it?"""
        r = requests.get(KEY_SERVICE, headers={"x-api-key": self.api_key, "User-Agent": USER_AGENT}, timeout=45)
        try:
            body = r.json()
        except ValueError:
            body = {"raw": r.text[:500]}
        return {"status": r.status_code, "body": body}

    def limits(self) -> dict:
        s, b = self._req("GET", "/limits")
        self._auth_guard(s, b)
        if s == 404:
            raise DelphiError(404, "no_evidence_access", b)
        if s != 200:
            raise DelphiError(s, "limits_failed", b)
        return b

    def terms(self) -> dict:
        s, b = self._req("GET", "/terms")
        self._auth_guard(s, b)
        if s != 200:
            raise DelphiError(s, "terms_failed", b)
        return b

    def accept_terms(self, version: str) -> dict:
        s, b = self._req("POST", "/terms/acceptance", json={"termsVersion": version})
        if s not in (200, 201, 204):
            raise DelphiError(s, "terms_accept_failed", b)
        return b or {}

    def entry_state(self, market_address: str) -> dict:
        s, b = self._req("GET", f"/markets/{market_address}/entry-state")
        self._auth_guard(s, b)
        if s != 200:
            raise DelphiError(s, "entry_state_failed", b)
        return b

    def markets(self) -> list[dict]:
        r = requests.get(MARKETS_URL, headers={"User-Agent": USER_AGENT}, timeout=60)
        r.raise_for_status()
        return r.json()

    # ---------- submissions ----------

    def submit(
        self,
        market_address: str,
        note: str,
        links: list[str] | None = None,
        files: list[tuple[str, bytes, str]] | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Submit one evidence item. Total items (note + links + files) must be <= 3."""
        links = links or []
        files = files or []
        items = 1 + len(links) + len(files)  # note always counts as 1
        if items > 3:
            raise ValueError(f"{items} items > 3 allowed (note + {len(links)} links + {len(files)} files)")
        if len(note) > 8000:
            raise ValueError(f"note is {len(note)} chars > 8000")

        data = [("marketAddress", (None, market_address))]
        data.append(("note", (None, note)))
        for link in links:
            data.append(("links[]", (None, link)))
        for name, content, mime in files:
            data.append(("files", (name, content, mime)))

        headers = {"Idempotency-Key": idempotency_key or str(uuid.uuid4())}
        s, b = self._req("POST", "/submissions", data=data, headers=headers, retries=1)
        self._auth_guard(s, b)
        if s not in (200, 201, 202):
            raise DelphiError(s, "submit_failed", b)
        return {"http": s, "body": b}

    def submission(self, sub_id: str) -> dict:
        s, b = self._req("GET", f"/submissions/{sub_id}")
        self._auth_guard(s, b)
        if s != 200:
            raise DelphiError(s, "submission_failed", b)
        return b

    def wait_for(self, sub_id: str, max_wait: int = 300) -> dict:
        """Poll until a terminal status or timeout. Honours Retry-After."""
        deadline = time.time() + max_wait
        delay = 8
        while time.time() < deadline:
            body = self.submission(sub_id)
            status = (body.get("status") or body.get("data", {}).get("status") or "").lower()
            if status in ("judged", "rejected", "failed", "unmatched"):
                return body
            time.sleep(delay)
            delay = min(delay + 4, 25)
        return body

    def submission_list(self, limit: int = 50) -> dict:
        s, b = self._req("GET", "/submissions", params={"limit": limit})
        self._auth_guard(s, b)
        if s != 200:
            raise DelphiError(s, "list_failed", b)
        return b


def fmt_usdc(base_units: str | int | None) -> str:
    """Reward amounts are USDC base units with 6 decimals."""
    if base_units in (None, "", "0"):
        return "0.00"
    return f"{int(base_units) / 1_000_000:.2f}"
