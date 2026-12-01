"""OAuth 2.0 authorization-code flow with a local loopback listener, plus token refresh."""
from __future__ import annotations

import json
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .config import AUTHORIZE_URL, SCOPE, TOKEN_URL, Config


class TokenStore:
    """Persists tokens + realmId to a local JSON file readable only by the current user."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict | None:
        if not self.path.is_file():
            return None
        return json.loads(self.path.read_text())

    def save(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, self.path)


def _token_request(cfg: Config, data: dict) -> dict:
    resp = requests.post(
        TOKEN_URL,
        data=data,
        auth=(cfg.client_id, cfg.client_secret),
        headers={"Accept": "application/json"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Token request failed ({resp.status_code}): {resp.text}")
    tok = resp.json()
    now = time.time()
    tok["access_expires_at"] = now + int(tok.get("expires_in", 3600)) - 60
    tok["refresh_expires_at"] = now + int(tok.get("x_refresh_token_expires_in", 8640000))
    return tok


def authorize(cfg: Config) -> dict:
    """Run the interactive consent flow; returns the saved token record (incl. realm_id)."""
    redirect = urlparse(cfg.redirect_uri)
    if redirect.hostname not in ("localhost", "127.0.0.1"):
        raise SystemExit("QBO_REDIRECT_URI must be a localhost URL for the interactive flow.")
    state = secrets.token_urlsafe(24)
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != (redirect.path or "/"):
                self.send_response(404)
                self.end_headers()
                return
            result.update({k: v[0] for k, v in parse_qs(parsed.query).items()})
            ok = result.get("state") == state and "code" in result
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"Connected to QuickBooks. You can close this tab." if ok
                else b"Authorization failed; check the terminal."
            )

        def log_message(self, *args):  # silence default access log
            pass

    url = AUTHORIZE_URL + "?" + urlencode({
        "client_id": cfg.client_id,
        "response_type": "code",
        "scope": SCOPE,
        "redirect_uri": cfg.redirect_uri,
        "state": state,
    })
    server = HTTPServer((redirect.hostname, redirect.port or 80), Handler)
    print("Opening the QuickBooks consent page. If no browser opens, visit:\n  " + url)
    webbrowser.open(url)
    while not result:
        server.handle_request()
    server.server_close()

    if result.get("state") != state:
        raise SystemExit("OAuth state mismatch; aborting.")
    if "error" in result:
        raise SystemExit(f"Authorization denied: {result['error']}")

    tok = _token_request(cfg, {
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": cfg.redirect_uri,
    })
    tok["realm_id"] = result["realmId"]
    tok["environment"] = cfg.environment
    TokenStore(cfg.token_file).save(tok)
    print(f"Authorized company (realmId) {tok['realm_id']} in {cfg.environment}.")
    return tok


class TokenManager:
    """Hands out a valid access token, refreshing (and persisting the rotated refresh token)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.store = TokenStore(cfg.token_file)
        tok = self.store.load()
        if not tok:
            raise SystemExit("No tokens found. Run:  python -m qbmigrate auth")
        if tok.get("environment") != cfg.environment:
            raise SystemExit(
                f"Saved tokens are for {tok.get('environment')}, but QBO_ENV={cfg.environment}. "
                "Re-run `python -m qbmigrate auth`."
            )
        self.tok = tok

    @property
    def realm_id(self) -> str:
        return self.tok["realm_id"]

    def access_token(self) -> str:
        if time.time() >= self.tok["access_expires_at"]:
            self.refresh()
        return self.tok["access_token"]

    def refresh(self) -> None:
        if time.time() >= self.tok.get("refresh_expires_at", 0):
            raise SystemExit("Refresh token expired. Run:  python -m qbmigrate auth")
        new = _token_request(self.cfg, {
            "grant_type": "refresh_token",
            "refresh_token": self.tok["refresh_token"],
        })
        new["realm_id"] = self.tok["realm_id"]
        new["environment"] = self.tok["environment"]
        self.tok = new
        self.store.save(new)
