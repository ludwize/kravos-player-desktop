"""Google OAuth for a "Desktop app" client: loopback redirect + PKCE, refresh token kept in the keyring.

The client ID/secret come from the user (client_secret.json from Google Cloud Console), never from the repo.
For installed apps Google does not treat the client secret as confidential; the refresh token is what
matters, so it goes to the Secret Service (GNOME Keyring / KWallet) and only falls back to a 0600 file.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from typing import Callable, Optional

import requests

from .config import CONFIG_DIR, Settings

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"


class NotAuthorized(Exception):
    """Drive is not connected, or Google wants the user to sign in again."""


# ---------------------------------------------------------------------- token storage

class TokenStore:
    _FILE = CONFIG_DIR / "refresh_token"

    def __init__(self):
        self._secret = None
        self._schema = None
        try:
            import gi
            gi.require_version("Secret", "1")
            from gi.repository import Secret
            self._secret = Secret
            self._schema = Secret.Schema.new(
                "net.kravos.Dzuboks.Token", Secret.SchemaFlags.NONE, {"kind": Secret.SchemaAttributeType.STRING})
        except Exception as e:  # no libsecret / no keyring daemon
            log.info("Secret Service unavailable, using file: %s", e)

    def load(self) -> Optional[str]:
        if self._secret:
            try:
                v = self._secret.password_lookup_sync(self._schema, {"kind": "google-refresh"}, None)
                if v:
                    return v
            except Exception as e:
                log.warning("keyring lookup failed: %s", e)
        try:
            return self._FILE.read_text().strip() or None
        except OSError:
            return None

    def save(self, token: str):
        if self._secret:
            try:
                ok = self._secret.password_store_sync(
                    self._schema, {"kind": "google-refresh"}, self._secret.COLLECTION_DEFAULT,
                    "Džuboks – Google Drive", token, None)
                if ok:
                    self._FILE.unlink(missing_ok=True)
                    return
            except Exception as e:
                log.warning("keyring store failed, using file: %s", e)
        fd = os.open(self._FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token)

    def clear(self):
        if self._secret:
            try:
                self._secret.password_clear_sync(self._schema, {"kind": "google-refresh"}, None)
            except Exception:
                pass
        self._FILE.unlink(missing_ok=True)


# ---------------------------------------------------------------------- client config

def parse_client_json(text: str) -> tuple[str, str]:
    """Reads a client_secret_*.json downloaded from Google Cloud Console."""
    data = json.loads(text)
    block = data.get("installed") or data.get("web") or data
    cid, sec = block.get("client_id", ""), block.get("client_secret", "")
    if not cid.endswith(".apps.googleusercontent.com"):
        raise ValueError("This is not a Google OAuth client file")
    if "installed" not in data:
        raise ValueError("Use an OAuth client of type “Desktop app”")
    return cid, sec


# ---------------------------------------------------------------------- auth

class GoogleAuth:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = TokenStore()
        self._lock = threading.Lock()
        self._access: Optional[str] = None
        self._expires = 0.0
        self._refresh = self.store.load()
        self.needs_reauth = False
        self.listeners: list[Callable[[], None]] = []

    # state ---------------------------------------------------------------

    @property
    def has_client(self) -> bool:
        return bool(self.settings["client_id"])

    @property
    def connected(self) -> bool:
        return bool(self._refresh)

    def set_client(self, client_id: str, client_secret: str):
        self.settings.update(client_id=client_id.strip(), client_secret=client_secret.strip())

    def _notify(self):
        for cb in list(self.listeners):
            try:
                cb()
            except Exception:
                log.exception("auth listener")

    # sign-in -------------------------------------------------------------

    def sign_in(self, open_url: Callable[[str], None], timeout: float = 300) -> None:
        """Blocking: runs the loopback flow. Call from a worker thread."""
        if not self.has_client:
            raise NotAuthorized("No OAuth client configured")
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        result: dict = {}
        done = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if q.get("state", [""])[0] != state:
                    self.send_response(400)
                    self.end_headers()
                    return
                result.update({k: v[0] for k, v in q.items()})
                ok = "code" in result
                body = ("<h2>Džuboks je povezan sa Google Drive-om.</h2><p>Možeš da zatvoriš ovaj tab.</p>" if ok
                        else "<h2>Prijava nije uspela.</h2><p>Vrati se u aplikaciju.</p>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                done.set()

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        redirect = f"http://127.0.0.1:{server.server_port}"
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            url = AUTH_URL + "?" + urllib.parse.urlencode({
                "client_id": self.settings["client_id"],
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": SCOPE,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "access_type": "offline",
                "prompt": "consent",
            })
            open_url(url)
            if not done.wait(timeout):
                raise NotAuthorized("Sign-in timed out")
        finally:
            server.shutdown()
            server.server_close()
        if "code" not in result:
            raise NotAuthorized(result.get("error", "Sign-in was cancelled"))
        r = requests.post(TOKEN_URL, data={
            "client_id": self.settings["client_id"],
            "client_secret": self.settings["client_secret"],
            "code": result["code"],
            "code_verifier": verifier,
            "redirect_uri": redirect,
            "grant_type": "authorization_code",
        }, timeout=30)
        if r.status_code != 200:
            raise NotAuthorized(f"Token exchange failed: {r.text[:300]}")
        tok = r.json()
        if not tok.get("refresh_token"):
            raise NotAuthorized("Google did not return a refresh token")
        with self._lock:
            self._refresh = tok["refresh_token"]
            self._access = tok["access_token"]
            self._expires = time.time() + int(tok.get("expires_in", 3600)) - 120
        self.store.save(self._refresh)
        self.needs_reauth = False
        self._notify()

    # tokens --------------------------------------------------------------

    def token(self) -> str:
        """A valid access token (refreshing if needed). Raises NotAuthorized. Never call on the UI thread."""
        with self._lock:
            if self._access and time.time() < self._expires:
                return self._access
            if not self._refresh:
                raise NotAuthorized("Google Drive is not connected")
            r = None
            for attempt in range(3):
                try:
                    r = requests.post(TOKEN_URL, data={
                        "client_id": self.settings["client_id"],
                        "client_secret": self.settings["client_secret"],
                        "refresh_token": self._refresh,
                        "grant_type": "refresh_token",
                    }, timeout=20)
                    break
                except requests.RequestException:
                    if attempt == 2:
                        raise
                    time.sleep(1 + attempt)
            if r.status_code in (400, 401):
                err = ""
                try:
                    err = r.json().get("error", "")
                except ValueError:
                    pass
                if err in ("invalid_grant", "unauthorized_client", "invalid_client"):
                    self._access = None
                    self.needs_reauth = True
                    threading.Thread(target=self._notify, daemon=True).start()
                    raise NotAuthorized("Google needs you to sign in again")
            r.raise_for_status()
            tok = r.json()
            self._access = tok["access_token"]
            self._expires = time.time() + int(tok.get("expires_in", 3600)) - 120
            return self._access

    def invalidate(self, bad: str):
        with self._lock:
            if self._access == bad:
                self._access = None
                self._expires = 0

    def sign_out(self):
        tok = self._refresh
        if tok:
            try:
                requests.post(REVOKE_URL, data={"token": tok}, timeout=10)
            except requests.RequestException:
                pass
        with self._lock:
            self._refresh = None
            self._access = None
            self._expires = 0
        self.store.clear()
        self.settings.set("account", None)
        self._notify()
