#!/usr/bin/env python3
"""
Card Notes & Pay server.

Serves the app shell (only — see is_public_static) and a logged-in JSON API:
  accounts   /api/me, /api/setup, /api/login, /api/logout, /api/password
  household  /api/members, /api/invites, /api/invite/info, /api/invite/accept, /api/members/update
  data       /api/state, /api/annotations          (shared household data)
  Gmail      /api/gmail/status|connect|callback|disconnect|dob, /api/sync

Roles: owner (everything), member (edit data, own Gmail + sync), viewer (read-only).
Data lives in SQLite under CARDPAY_DATA_DIR (the /data volume in the container).

Run locally:   python3 sync_server.py      then open http://localhost:8787
"""
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import gmail_web
from store import Store, WRITE_ROLES, now_ms as store_now_ms

try:
    import certifi as _certifi
    _SSL_CTX = ssl.create_default_context(cafile=_certifi.where())
except ImportError:
    _SSL_CTX = ssl.create_default_context()

HERE = Path(__file__).resolve().parent
_cfg_path = HERE / "config.json"
CFG = json.loads(_cfg_path.read_text()) if _cfg_path.exists() else {}
APP_DIR = CFG.get("app_dir") or str(HERE.parent)  # default: the app folder one level up
PORT = int(os.environ.get("CARDPAY_PORT") or CFG.get("port", 8787))
SINCE = os.environ.get("CARDPAY_SINCE") or CFG.get("since", "2026/01/01")
DATA_DIR = Path(os.environ.get("CARDPAY_DATA_DIR") or HERE / "data")
PUBLIC_URL = os.environ.get("CARDPAY_PUBLIC_URL", "").strip().rstrip("/")
# Temporary escape hatch while HTTPS isn't set up yet. Passwords and session cookies
# then cross the internet unencrypted — leave unset once the site has HTTPS.
ALLOW_INSECURE = os.environ.get("CARDPAY_ALLOW_INSECURE_LOGIN") == "1"
MAX_BODY = 25 * 1024 * 1024
SESSION_COOKIE = "cp_session"

STORE = Store(DATA_DIR)

# First-run owner setup needs this code (printed to the server log), so a stranger who
# finds the URL before you do can't claim the owner account.
SETUP_CODE = os.environ.get("CARDPAY_SETUP_CODE", "").strip() or os.urandom(5).hex()


def user_dir(uid) -> Path:
    d = DATA_DIR / "users" / str(int(uid))
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- legacy migration
def migrate_legacy_files():
    """One-time import of the pre-login single-user files on the data volume into SQLite.
    The originals are renamed *.pre-sqlite rather than deleted."""
    for name, key in (("state.json", "state"), ("annotations.json", "annotations")):
        f = DATA_DIR / name
        if f.is_file() and STORE.get_json(key) is None:
            try:
                STORE.set_json(key, json.loads(f.read_text()))
                f.rename(f.with_name(name + ".pre-sqlite"))
                print(f"[migrate] imported {name} into the database")
            except Exception as e:
                print(f"[migrate] could not import {name}: {e}")


def adopt_legacy_gmail(uid):
    """When the owner account is created, carry over the old single-user setup: the
    statements already downloaded (no re-download), the birthdate, and the Gmail token —
    encrypted into the database, after which the plaintext token file is deleted."""
    legacy_dir = DATA_DIR / "statements"
    dest = user_dir(uid) / "statements"
    if legacy_dir.is_dir() and not legacy_dir.is_symlink() and not dest.exists():
        shutil.move(str(legacy_dir), str(dest))
        print("[migrate] moved existing statements to the owner's folder")
    dob = os.environ.get("CARDPAY_DOB", "").strip() or CFG.get("dob", "")
    if dob:
        STORE.set_dob(uid, dob)
    tok_file = DATA_DIR / "token.json"
    token = os.environ.get("GOOGLE_TOKEN_JSON", "").strip()
    if not token and tok_file.is_file():
        token = tok_file.read_text().strip()
    if token:
        try:
            json.loads(token)
            STORE.set_gmail_token(uid, None, token)
            print("[migrate] carried the existing Gmail token over to the owner (encrypted)")
        except ValueError:
            pass
    if tok_file.is_file():
        tok_file.unlink()


# ---------------------------------------------------------------- annotations
def _tx_sig(card_name, month, date, desc, amount):
    return f"{card_name or ''}|{month or ''}|{date or ''}|{desc or ''}|{round((amount or 0) * 100)}"


def load_annotations():
    return STORE.get_json("annotations") or {"voided": [], "reimbursed": []}


def apply_annotations(payload):
    """Drop voided transactions (and their amount) and re-apply reimbursed marks, so every
    device sees the same marks. Devices persist marks via POST /api/annotations."""
    ann = load_annotations()
    voided_sigs = {v["sig"] for v in ann.get("voided", [])}
    reimbursed_sigs = {r["sig"] for r in ann.get("reimbursed", [])}
    if not voided_sigs and not reimbursed_sigs:
        return payload
    cards_by_id = {c["id"]: c["name"] for c in payload.get("cards", [])}
    voided_by_card_month = {}
    kept = []
    for x in payload.get("transactions", []):
        name = cards_by_id.get(x["cardId"])
        sig = _tx_sig(name, x["month"], x.get("date"), x.get("desc"), x["amount"])
        if sig in voided_sigs:
            key = (x["cardId"], x["month"])
            voided_by_card_month[key] = voided_by_card_month.get(key, 0) + (x["amount"] or 0)
            continue
        if sig in reimbursed_sigs:
            x = dict(x, reimbursed=True)
        kept.append(x)
    payload["transactions"] = kept
    for s in payload.get("spending", []):
        key = (s["cardId"], s["month"])
        if key in voided_by_card_month:
            s["amount"] = round(max(0, s["amount"] - voided_by_card_month[key]), 2)
    return payload


# ---------------------------------------------------------------- household merge
def household_payload():
    """Combine every member's latest parsed statements into one import payload. Card ids
    are renumbered so two mailboxes can't collide, and each card records whose it is."""
    users = {u["id"]: u for u in STORE.list_users()}
    out = dict(_app="CardNotesPay", _version=1, _exportedAt=datetime.utcnow().isoformat() + "Z",
               cards=[], spending=[], transactions=[], income=[], installments=[], meta=[])
    meta_keys = set()
    for key in STORE.keys_with_prefix("parsed:"):
        uid = int(key.split(":", 1)[1])
        p = STORE.get_json(key) or {}
        owner = users.get(uid)
        if not owner or owner["disabled"]:
            continue
        idmap = {}
        for c in p.get("cards", []):
            nid = len(out["cards"]) + 1
            idmap[c["id"]] = nid
            out["cards"].append(dict(c, id=nid, ownerId=uid, ownerName=owner["displayName"]))
        for s in p.get("spending", []):
            out["spending"].append(dict(s, id=len(out["spending"]) + 1, cardId=idmap.get(s["cardId"], s["cardId"])))
        for x in p.get("transactions", []):
            out["transactions"].append(dict(x, id=len(out["transactions"]) + 1, cardId=idmap.get(x["cardId"], x["cardId"])))
        for it in p.get("installments", []):
            out["installments"].append(dict(it, id=len(out["installments"]) + 1, ownerId=uid))
        for m in p.get("meta", []):
            if m.get("key") not in meta_keys:
                meta_keys.add(m.get("key"))
                out["meta"].append(m)
    return apply_annotations(out)


# ---------------------------------------------------------------- sync (per member)
_user_locks = {}
_user_locks_guard = threading.Lock()


def _lock_for(uid):
    with _user_locks_guard:
        return _user_locks.setdefault(uid, threading.Lock())


def sync_user(uid):
    """Fetch + parse one member's Gmail statements. Returns None on success, else an
    error message (also stored so the Members page can show it)."""
    acct = STORE.gmail(uid, with_secrets=True)
    if not acct.get("token"):
        return "Gmail is not connected. Connect it in Settings."
    if not acct.get("dob"):
        return "Set your birthdate (statement PDF password) in Settings first."
    sdir = user_dir(uid) / "statements"
    sdir.mkdir(parents=True, exist_ok=True)
    out = user_dir(uid) / "parsed.json"
    env = {k: v for k, v in os.environ.items()
           if k not in ("CARDPAY_SECRET_KEY", "GOOGLE_TOKEN_JSON", "GOOGLE_CREDENTIALS_JSON", "CARDPAY_SETUP_CODE")}
    env.update(CARDPAY_DOB=acct["dob"], CARDPAY_NO_BROWSER="1", CARDPAY_STATEMENTS=str(sdir),
               CARDPAY_TOKEN_JSON=acct["token"], CARDPAY_OUT=str(out))
    first = not (sdir / "_emails.json").exists()
    since = SINCE if first else datetime.now().strftime("%Y/%m/01")
    print(f"[sync] user {uid}: mode={'FULL (first run)' if first else 'current month'} since={since}")
    err = None
    try:
        try:
            f = subprocess.run([sys.executable, str(HERE / "fetch_statements.py"), "--since", since],
                               cwd=HERE, env=env, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            err = "Timed out fetching from Gmail (more than 5 minutes)."
        else:
            if f.returncode != 0:
                tail = (f.stdout + f.stderr)
                err = ("Gmail access expired or was revoked. Reconnect Gmail in Settings."
                       if "GMAIL_REAUTH" in tail or "invalid_grant" in tail else tail[-500:])
        if not err:
            try:
                p = subprocess.run([sys.executable, str(HERE / "parse_statements.py")],
                                   cwd=HERE, env=env, capture_output=True, text=True, timeout=300)
            except subprocess.TimeoutExpired:
                err = "Timed out reading statement PDFs (more than 5 minutes)."
            else:
                if p.returncode != 0:
                    err = (p.stdout + p.stderr)[-500:]
                else:
                    STORE.set_json(f"parsed:{uid}", json.loads(out.read_text()), uid)
                    out.unlink(missing_ok=True)
    except Exception as e:
        err = str(e)
    STORE.set_sync_result(uid, err)
    print(f"[sync] user {uid}: {'failed — ' + err[:200] if err else 'done'}")
    return err


def sync_users(uids):
    """Sync each member in turn (one sync per member at a time). Returns {uid: error|None}."""
    results = {}
    for uid in uids:
        lock = _lock_for(uid)
        if not lock.acquire(blocking=False):
            results[uid] = "A sync for this account is already running."
            continue
        try:
            results[uid] = sync_user(uid)
        finally:
            lock.release()
    return results


def _gist_request(method, url, token, body=None):
    headers = {"Authorization": f"token {token}", "Content-Type": "application/json",
               "Accept": "application/vnd.github.v3+json", "User-Agent": "cardpay-sync/1.0"}
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, context=_SSL_CTX) as resp:
        return json.loads(resp.read())


def push_to_github(raw_json: bytes):
    """Optional legacy mirror to a private GitHub Gist (off unless configured)."""
    gh = CFG.get("github_push", {})
    if not gh.get("enabled") or not gh.get("token") or not gh.get("gist_id"):
        return
    try:
        _gist_request("PATCH", f"https://api.github.com/gists/{gh['gist_id']}", gh["token"],
                      {"files": {"cardpay-mydata.json": {"content": raw_json.decode()}}})
        print(f"[gist] updated gist {gh['gist_id'][:8]}…")
    except Exception as e:
        print(f"[gist] push failed: {e}")


def _startup_sync():
    uids = STORE.connected_gmail_users()
    if uids:
        print(f"[sync] startup sync for {len(uids)} connected account(s)")
        sync_users(uids)


# ---------------------------------------------------------------- static files
# APP_DIR also contains sync-tool/ (credentials, data, config), so serving the whole
# folder would publish secrets — only the app shell is served.
_APP_ROOT = Path(APP_DIR).resolve()
_STATIC_FILES = {_APP_ROOT / n for n in ("index.html", "manifest.webmanifest", "sw.js",
                                                  "privacy.html", "terms.html", "delete-account.html")}
_STATIC_DIRS = tuple(_APP_ROOT / d for d in ("js", "css", "icons"))


def is_public_static(fs_path: str) -> bool:
    """True only for the app shell. Resolves symlinks and '..' first, so neither a
    traversal nor a symlink can escape."""
    try:
        p = Path(fs_path).resolve()
    except (OSError, RuntimeError):
        return False
    if p == _APP_ROOT:  # "/" -> index.html
        return True
    if p in _STATIC_FILES:
        return p.is_file()
    return p.is_file() and any(p.is_relative_to(d) for d in _STATIC_DIRS)


# ---------------------------------------------------------------- rate limiting
class RateLimiter:
    """Counts failures per key in a sliding window (in memory; resets on restart)."""

    def __init__(self, limit, window):
        self.limit, self.window, self.hits, self.lock = limit, window, {}, threading.Lock()

    def blocked(self, key):
        with self.lock:
            t = time.time()
            self.hits[key] = [x for x in self.hits.get(key, []) if t - x < self.window]
            return len(self.hits[key]) >= self.limit

    def fail(self, key):
        with self.lock:
            self.hits.setdefault(key, []).append(time.time())

    def reset(self, key):
        with self.lock:
            self.hits.pop(key, None)


LOGIN_IP = RateLimiter(20, 15 * 60)
LOGIN_USER = RateLimiter(8, 15 * 60)

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
DOB_RE = re.compile(r"^(0[1-9]|[12]\d|3[01])/(0[1-9]|1[0-2])/(19|20)\d{2}$")


def _validate_new_account(username, display, password):
    if not USERNAME_RE.match(username or ""):
        return "Username: 3–32 letters, numbers, dot, dash or underscore."
    if not (display or "").strip() or len(display) > 40:
        return "Enter a display name (up to 40 characters)."
    if len(password or "") < 8:
        return "Password must be at least 8 characters."
    return None


# ---------------------------------------------------------------- HTTP
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=APP_DIR, **k)

    # -- static
    def send_head(self):
        if not is_public_static(self.translate_path(self.path)):
            self.send_error(404)
            return None
        return super().send_head()

    def list_directory(self, path):
        self.send_error(404)
        return None

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    # -- request context
    def _forwarded(self, name):
        v = self.headers.get(name, "")
        return v.split(",")[-1].strip() if v else ""  # proxy appends, so trust the last hop

    def client_ip(self):
        return self._forwarded("X-Forwarded-For") or self.client_address[0]

    def is_https(self):
        return self._forwarded("X-Forwarded-Proto").lower() == "https"

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1") and not self.headers.get("X-Forwarded-For")

    def secure_ok(self):
        return self.is_https() or self.is_local() or ALLOW_INSECURE

    def base_url(self):
        if PUBLIC_URL:
            return PUBLIC_URL
        proto = "https" if self.is_https() else "http"
        return f"{proto}://{self.headers.get('Host', f'localhost:{PORT}')}"

    def session_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == SESSION_COOKIE:
                return v
        return None

    def current_user(self):
        if not hasattr(self, "_user"):
            self._user = STORE.session_user(self.session_token())
        return self._user

    def _cookie(self, token, max_age):
        c = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"
        return c + ("; Secure" if self.is_https() else "")

    # -- responses
    def _json(self, code, obj, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, status, msg, **extra):
        return self._json(status, dict(ok=False, error=msg, **extra))

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    def require(self, roles=None):
        """Returns the user, or sends 401/403 and returns None."""
        u = self.current_user()
        if not u:
            self._err(401, "login required", setupNeeded=STORE.user_count() == 0)
            return None
        if roles and u["role"] not in roles:
            self._err(403, "Your role can't do this.")
            return None
        return u

    def me_payload(self, u):
        return {"ok": True, "user": {k: u[k] for k in ("id", "username", "displayName", "role")},
                "gmail": STORE.gmail(u["id"]), "gmailWebReady": bool(self.web_client()),
                "household": len(STORE.list_users())}

    def web_client(self):
        return gmail_web.load_web_client(HERE / "credentials.json")

    # -- routing
    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        p = self.path.split("?")[0].rstrip("/")
        if not p.startswith("/api/"):
            return super().do_GET()
        routes = {
            "/api/ping": lambda: self._json(200, {"ok": True, "service": "cardpay-sync", "auth": True}),
            "/api/me": self.handle_me,
            "/api/state": self.handle_get_state,
            "/api/annotations": self.handle_get_annotations,
            "/api/members": self.handle_members,
            "/api/gmail/status": self.handle_gmail_status,
            "/api/gmail/callback": self.handle_gmail_callback,
            "/api/household": self.handle_household,
            "/api/categories": self.handle_categories,
            "/api/ledger/changes": self.handle_ledger_changes,
        }
        fn = routes.get(p)
        return fn() if fn else self._err(404, "not found")

    def do_POST(self):
        p = self.path.split("?")[0].rstrip("/")
        # CSRF: every state-changing API call must carry this header. Browsers won't let
        # another site add it without a CORS preflight, which this server never approves.
        if self.headers.get("X-CardPay") != "1":
            return self._err(403, "missing X-CardPay header")
        routes = {
            "/api/setup": self.handle_setup,
            "/api/login": self.handle_login,
            "/api/logout": self.handle_logout,
            "/api/password": self.handle_password,
            "/api/state": self.handle_save_state,
            "/api/annotations": self.handle_save_annotations,
            "/api/sync": self.handle_sync,
            "/api/invites": self.handle_create_invite,
            "/api/invite/info": self.handle_invite_info,
            "/api/invite/accept": self.handle_accept_invite,
            "/api/members/update": self.handle_update_member,
            "/api/gmail/connect": self.handle_gmail_connect,
            "/api/gmail/disconnect": self.handle_gmail_disconnect,
            "/api/gmail/dob": self.handle_gmail_dob,
            "/api/categories": self.handle_save_category,
            "/api/ledger/upsert": self.handle_ledger_upsert,
            "/api/ledger/delete": self.handle_ledger_delete,
        }
        fn = routes.get(p)
        if not fn:
            return self._err(404, "not found")
        try:
            self._req = self._body()
            if not isinstance(self._req, (dict, list)):
                raise ValueError("expected JSON")
        except Exception as e:
            return self._err(400, f"bad request: {e}")
        return fn()

    # -- accounts
    def handle_me(self):
        u = self.current_user()
        if not u:
            return self._err(401, "login required", setupNeeded=STORE.user_count() == 0,
                             secure=self.secure_ok())
        return self._json(200, self.me_payload(u))

    def _start_session(self, u):
        token = STORE.create_session(u["id"])
        self._json(200, self.me_payload(u), cookie=self._cookie(token, 30 * 24 * 3600))

    def _guard_secure_and_rate(self, user_key=None):
        if not self.secure_ok():
            self._err(400, "Login needs HTTPS. Open the https:// address of this site.", code="https_required")
            return False
        ip_key = "ip:" + self.client_ip()
        if LOGIN_IP.blocked(ip_key) or (user_key and LOGIN_USER.blocked(user_key)):
            self._err(429, "Too many attempts. Wait 15 minutes and try again.")
            return False
        return True

    def handle_setup(self):
        r = self._req
        if not self._guard_secure_and_rate():
            return
        if STORE.user_count() > 0:
            return self._err(409, "Setup is already done. Log in instead.")
        if (r.get("code") or "").strip() != SETUP_CODE:
            LOGIN_IP.fail("ip:" + self.client_ip())
            return self._err(403, "Wrong setup code. It's printed in the server log (Coolify → Logs).")
        bad = _validate_new_account(r.get("username"), r.get("displayName"), r.get("password"))
        if bad:
            return self._err(400, bad)
        uid = STORE.create_user(r["username"], r["displayName"].strip(), "owner", r["password"])
        adopt_legacy_gmail(uid)
        print(f"[auth] owner account created: {r['username']}")
        self._start_session(STORE.get_user(uid))

    def handle_login(self):
        r = self._req
        username = (r.get("username") or "").strip()
        ukey = "user:" + username.lower()
        if not self._guard_secure_and_rate(ukey):
            return
        u = STORE.check_login(username, r.get("password") or "")
        if not u:
            LOGIN_IP.fail("ip:" + self.client_ip())
            LOGIN_USER.fail(ukey)
            return self._err(401, "Wrong username or password.")
        LOGIN_USER.reset(ukey)
        self._start_session(u)

    def handle_logout(self):
        STORE.delete_session(self.session_token())
        self._json(200, {"ok": True}, cookie=self._cookie("", 0))

    def handle_password(self):
        u = self.require()
        if not u:
            return
        r = self._req
        ukey = "user:" + u["username"].lower()
        if not self._guard_secure_and_rate(ukey):
            return
        if not STORE.check_login(u["username"], r.get("current") or ""):
            LOGIN_USER.fail(ukey)
            return self._err(403, "Current password is wrong.")
        if len(r.get("new") or "") < 8:
            return self._err(400, "Password must be at least 8 characters.")
        STORE.set_password(u["id"], r["new"])
        STORE.delete_other_sessions(u["id"], self.session_token())  # sign out other devices
        self._json(200, {"ok": True})

    # -- household
    def handle_members(self):
        if self.require(("owner",)):
            self._json(200, {"ok": True, "members": STORE.list_users()})

    def handle_create_invite(self):
        u = self.require(("owner",))
        if not u:
            return
        role = self._req.get("role", "member")
        if role not in ("member", "viewer", "owner"):
            return self._err(400, "bad role")
        token = STORE.create_invite(role, u["id"])
        self._json(200, {"ok": True, "url": f"{self.base_url()}/#invite={token}", "role": role, "expiresInHours": 72})

    def handle_invite_info(self):
        info = STORE.invite_info(self._req.get("token"))
        if not info:
            return self._err(404, "This invite link is invalid, used or expired. Ask for a new one.")
        self._json(200, {"ok": True, **info})

    def handle_accept_invite(self):
        r = self._req
        if not self._guard_secure_and_rate():
            return
        bad = _validate_new_account(r.get("username"), r.get("displayName"), r.get("password"))
        if bad:
            return self._err(400, bad)
        u, err = STORE.accept_invite(r.get("token"), r["username"], r["displayName"].strip(), r["password"])
        if err:
            LOGIN_IP.fail("ip:" + self.client_ip())
            return self._err(400, err)
        print(f"[auth] {u['username']} joined as {u['role']}")
        self._start_session(u)

    def handle_update_member(self):
        if not self.require(("owner",)):
            return
        r = self._req
        err = STORE.update_user(int(r.get("id") or 0), role=r.get("role"),
                                disabled=r.get("disabled"), display_name=r.get("displayName"))
        if err:
            return self._err(400, err)
        self._json(200, {"ok": True, "members": STORE.list_users()})

    # -- shared data
    def handle_get_state(self):
        if not self.require():
            return
        state = STORE.get_json("state")
        if state is None:
            return self._err(404, "no shared state saved yet")
        self._json(200, state)

    def handle_save_state(self):
        u = self.require(WRITE_ROLES)
        if u:
            STORE.set_json("state", self._req, u["id"])
            self._json(200, {"ok": True})

    def handle_get_annotations(self):
        if self.require():
            self._json(200, load_annotations())

    def handle_save_annotations(self):
        u = self.require(WRITE_ROLES)
        if u:
            r = self._req
            STORE.set_json("annotations", {"voided": r.get("voided", []), "reimbursed": r.get("reimbursed", [])}, u["id"])
            self._json(200, {"ok": True})

    def handle_sync(self):
        """Members sync their own Gmail; the owner syncs every connected account. Always
        answers with the whole household's statements so no one's cards are dropped."""
        u = self.require(WRITE_ROLES)
        if not u:
            return
        if u["role"] == "owner":
            uids = STORE.connected_gmail_users() or [u["id"]]
        else:
            uids = [u["id"]]
        results = sync_users(uids)
        errors = {uid: e for uid, e in results.items() if e}
        payload = household_payload()
        if not payload["cards"] and errors:
            return self._err(500, "; ".join(errors.values()))
        if CFG.get("github_push", {}).get("enabled"):
            raw = json.dumps(payload, ensure_ascii=False).encode()
            threading.Thread(target=push_to_github, args=(raw,), daemon=True).start()
        names = {m["id"]: m["displayName"] for m in STORE.list_users()}
        payload["_syncErrors"] = [f"{names.get(uid, uid)}: {e}" for uid, e in errors.items()]
        self._json(200, payload)

    # -- Daily ledger
    def handle_household(self):
        if self.require():
            self._json(200, {"ok": True, "members": STORE.household_members()})

    def handle_categories(self):
        if self.require():
            self._json(200, {"ok": True, "categories": STORE.categories()})

    def handle_save_category(self):
        if not self.require(("owner",)):
            return
        err = STORE.save_category(self._req)
        if err:
            return self._err(400, err)
        self._json(200, {"ok": True, "categories": STORE.categories()})

    def handle_ledger_changes(self):
        if not self.require():
            return
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        try:
            since = int((q.get("since") or ["0"])[0])
        except ValueError:
            since = 0
        now = store_now_ms()  # taken before reading, so nothing written meanwhile is missed
        self._json(200, {"ok": True, "now": now, "entries": STORE.ledger_changes(since)})

    def handle_ledger_upsert(self):
        u = self.require(WRITE_ROLES)
        if not u:
            return
        entries = self._req.get("entries") if isinstance(self._req, dict) else None
        if not isinstance(entries, list):
            return self._err(400, "expected {entries: [...]}")
        saved, errors = STORE.ledger_upsert(entries, u)
        self._json(200, {"ok": True, "saved": saved, "errors": errors})

    def handle_ledger_delete(self):
        u = self.require(WRITE_ROLES)
        if not u:
            return
        ids = self._req.get("ids") if isinstance(self._req, dict) else None
        if not isinstance(ids, list):
            return self._err(400, "expected {ids: [...]}")
        done, errors = STORE.ledger_delete(ids, u)
        self._json(200, {"ok": True, "deleted": done, "errors": errors})

    # -- Gmail connect
    def handle_gmail_status(self):
        u = self.require()
        if u:
            self._json(200, {"ok": True, "gmail": STORE.gmail(u["id"]), "gmailWebReady": bool(self.web_client())})

    def handle_gmail_connect(self):
        u = self.require(WRITE_ROLES)
        if not u:
            return
        client = self.web_client()
        if not client:
            return self._err(400, "The server has no Google *Web application* OAuth client yet "
                                  "(GOOGLE_CREDENTIALS_JSON). See sync-tool/SETUP.md.")
        if not (self.is_https() or self.is_local()):
            return self._err(400, "Connecting Gmail needs the site on HTTPS (Google requires it).")
        redirect_uri = self.base_url() + gmail_web.CALLBACK_PATH
        verifier, challenge = gmail_web.new_pkce()
        state = STORE.create_oauth_state(u["id"], verifier, redirect_uri)
        self._json(200, {"ok": True, "url": gmail_web.auth_url(client, redirect_uri, state, challenge)})

    def handle_gmail_callback(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        state = STORE.pop_oauth_state((q.get("state") or [""])[0])
        u = self.current_user()
        if not state or not u or state["user_id"] != u["id"]:
            return self._redirect("/#gmail=error&reason=session")
        if q.get("error"):
            return self._redirect("/#gmail=error&reason=denied")
        client = self.web_client()
        try:
            tok = gmail_web.exchange_code(client, (q.get("code") or [""])[0], state["redirect_uri"], state["verifier"])
            if not tok.get("refresh_token"):
                raise RuntimeError("Google did not return a refresh token")
            email = gmail_web.profile_email(tok["access_token"])
        except Exception as e:
            print(f"[gmail] connect failed for user {u['id']}: {e}")
            return self._redirect("/#gmail=error&reason=google")
        # Don't revoke the previous token here: Google treats every OAuth client in one Cloud
        # project as one app, so revoking the old token also kills the grant just issued.
        # Re-consenting already replaces the grant; Disconnect is the place to revoke.
        STORE.set_gmail_token(u["id"], email, gmail_web.authorized_user_json(client, tok))
        print(f"[gmail] user {u['id']} connected a mailbox")
        self._redirect("/#gmail=connected")

    def handle_gmail_disconnect(self):
        u = self.require()
        if not u:
            return
        tok = STORE.gmail(u["id"], with_secrets=True).get("token")
        revoked = gmail_web.revoke(tok) if tok else False
        STORE.clear_gmail_token(u["id"])
        STORE.set_json(f"parsed:{u['id']}", {}, u["id"])  # their cards leave the household view
        self._json(200, {"ok": True, "revoked": revoked})

    def handle_gmail_dob(self):
        u = self.require(WRITE_ROLES)
        if not u:
            return
        dob = (self._req.get("dob") or "").strip()
        if not DOB_RE.match(dob):
            return self._err(400, "Use the format DD/MM/YYYY (Christian-era year).")
        STORE.set_dob(u["id"], dob)
        self._json(200, {"ok": True, "gmail": STORE.gmail(u["id"])})

    def log_message(self, *a):
        pass  # quiet


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class QuietHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], ConnectionResetError):
            return  # phones drop connections during reachability probes
        super().handle_error(request, client_address)


def main():
    migrate_legacy_files()
    srv = QuietHTTPServer(("0.0.0.0", PORT), Handler)
    print("\n  Card Notes & Pay server")
    print(f"  ▶ http://localhost:{PORT}   (LAN: http://{lan_ip()}:{PORT})")
    print(f"  data folder: {DATA_DIR}")
    if STORE.user_count() == 0:
        print(f"\n  ★ First run: open the app and create the owner account with setup code:  {SETUP_CODE}\n")
    if ALLOW_INSECURE:
        print("  ⚠ CARDPAY_ALLOW_INSECURE_LOGIN=1 — logins over plain http are allowed. Remove once HTTPS works.")
    if not gmail_web.load_web_client(HERE / "credentials.json"):
        print("  ⓘ No Google Web-application OAuth client configured — 'Connect Gmail' is unavailable.")
    threading.Thread(target=_startup_sync, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
