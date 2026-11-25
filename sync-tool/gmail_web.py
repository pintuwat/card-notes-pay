"""
Google OAuth 2.0 "web server" flow for the in-app Connect Gmail button.

Uses a Google Cloud OAuth client of type *Web application* whose JSON (the file Google
lets you download, with a top-level "web" key) is given to the server as
GOOGLE_CREDENTIALS_JSON (or sync-tool/credentials.json). Its Authorized redirect URI
must be exactly  <public https URL>/api/gmail/callback.

Scope is read-only Gmail. PKCE (S256) and a server-stored `state` bound to the logged-in
user protect the round trip. Only stdlib urllib is used here.
"""
import base64
import hashlib
import json
import os
import secrets
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import certifi
    _SSL = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL = ssl.create_default_context()

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CALLBACK_PATH = "/api/gmail/callback"


def load_web_client(creds_file: Path):
    """Returns {"client_id", "client_secret"} for a Web-application client, else None
    (missing, unreadable, or a Desktop-app client that can't use a web redirect)."""
    raw = os.environ.get("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw and creds_file.exists():
        raw = creds_file.read_text()
    try:
        web = json.loads(raw).get("web") if raw else None
    except (ValueError, AttributeError):
        return None
    if not web or not web.get("client_id") or not web.get("client_secret"):
        return None
    return {"client_id": web["client_id"], "client_secret": web["client_secret"]}


def new_pkce():
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(client, redirect_uri, state, challenge):
    q = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",   # we need a refresh token for background syncs
        "prompt": "consent",        # ...and Google only re-issues one when consent is shown
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def _post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, context=_SSL, timeout=20) as r:
        return json.loads(r.read() or b"{}")


def exchange_code(client, code, redirect_uri, verifier):
    """Returns Google's token response (access_token, refresh_token, expires_in, ...).
    Raises RuntimeError with Google's error text on failure."""
    try:
        return _post_form(TOKEN_URL, {
            "code": code, "client_id": client["client_id"], "client_secret": client["client_secret"],
            "redirect_uri": redirect_uri, "grant_type": "authorization_code", "code_verifier": verifier,
        })
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("error_description") or e.reason
        except Exception:
            detail = e.reason
        raise RuntimeError(f"Google rejected the sign-in: {detail}") from None


def profile_email(access_token):
    req = urllib.request.Request(PROFILE_URL, headers={"Authorization": f"Bearer {access_token}"})
    with urllib.request.urlopen(req, context=_SSL, timeout=20) as r:
        return json.loads(r.read()).get("emailAddress")


def authorized_user_json(client, tok):
    """The format google.oauth2.credentials.Credentials.from_authorized_user_info()
    reads — what fetch_statements.py receives (via env, never a file)."""
    return json.dumps({
        "refresh_token": tok["refresh_token"],
        "token": tok.get("access_token"),
        "token_uri": TOKEN_URL,
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "scopes": [SCOPE],
    })


def revoke(token_json):
    """Best effort: tells Google to drop the grant so it also disappears from the
    user's Google Account > Third-party access page."""
    try:
        t = json.loads(token_json or "{}")
        tok = t.get("refresh_token") or t.get("token")
        if tok:
            _post_form(REVOKE_URL, {"token": tok})
            return True
    except Exception:
        pass
    return False
