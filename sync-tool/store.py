"""
SQLite storage, accounts, sessions and at-rest encryption for the Card Notes & Pay server.

Everything lives in <data dir>/app.db (the persistent /data volume in the container).
- users / sessions / invites: password login with roles (owner, member, viewer)
- kv: the shared household app state, void/reimburse annotations, and each user's
  latest parsed statements ("parsed:<user id>")
- gmail_accounts: per-user Gmail refresh token and statement-password birthdate,
  both encrypted with a key that is NOT stored in the database (CARDPAY_SECRET_KEY)

Only the Python standard library plus `cryptography` (Fernet: AES-128-CBC + HMAC).
"""
import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

ROLES = ("owner", "member", "viewer")
WRITE_ROLES = ("owner", "member")
SESSION_SECONDS = 30 * 24 * 3600
INVITE_SECONDS = 72 * 3600
OAUTH_STATE_SECONDS = 15 * 60

MIGRATIONS = [
    # 1 — accounts, sessions, invites, shared key/value state, per-user Gmail
    """
    CREATE TABLE users(
      id INTEGER PRIMARY KEY,
      username TEXT NOT NULL UNIQUE COLLATE NOCASE,
      display_name TEXT NOT NULL,
      role TEXT NOT NULL CHECK (role IN ('owner','member','viewer')),
      pw_hash TEXT NOT NULL,
      disabled INTEGER NOT NULL DEFAULT 0,
      created_at INTEGER NOT NULL
    );
    CREATE TABLE sessions(
      token_hash TEXT PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      created_at INTEGER NOT NULL,
      expires_at INTEGER NOT NULL
    );
    CREATE INDEX sessions_user ON sessions(user_id);
    CREATE TABLE invites(
      token_hash TEXT PRIMARY KEY,
      role TEXT NOT NULL CHECK (role IN ('member','viewer','owner')),
      created_by INTEGER NOT NULL REFERENCES users(id),
      created_at INTEGER NOT NULL,
      expires_at INTEGER NOT NULL,
      used_by INTEGER REFERENCES users(id),
      used_at INTEGER
    );
    CREATE TABLE kv(
      key TEXT PRIMARY KEY,
      value TEXT NOT NULL,
      updated_at INTEGER NOT NULL,
      updated_by INTEGER
    );
    CREATE TABLE gmail_accounts(
      user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      email TEXT,
      token_enc TEXT,
      dob_enc TEXT,
      connected_at INTEGER,
      last_sync_at INTEGER,
      last_error TEXT
    );
    CREATE TABLE oauth_states(
      state TEXT PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      verifier TEXT NOT NULL,
      redirect_uri TEXT NOT NULL,
      expires_at INTEGER NOT NULL
    );
    """,
]


def now() -> int:
    return int(time.time())


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ---------------------------------------------------------------- passwords
_SCRYPT = dict(n=2 ** 14, r=8, p=1)


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    if hasattr(hashlib, "scrypt"):
        dk = hashlib.scrypt(pw.encode(), salt=salt, dklen=32, **_SCRYPT)
        return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${dk.hex()}"
    iters = 600_000
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters)
    return f"pbkdf2${iters}${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if parts[0] == "scrypt":
            n, r, p, salt, dk = int(parts[1]), int(parts[2]), int(parts[3]), bytes.fromhex(parts[4]), bytes.fromhex(parts[5])
            calc = hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, dklen=len(dk))
        elif parts[0] == "pbkdf2":
            iters, salt, dk = int(parts[1]), bytes.fromhex(parts[2]), bytes.fromhex(parts[3])
            calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters)
        else:
            return False
        return hmac.compare_digest(calc, dk)
    except Exception:
        return False


# Verified against when the username doesn't exist, so a wrong username takes as long
# as a wrong password and response timing doesn't reveal which accounts exist.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


# ---------------------------------------------------------------- encryption
def _load_fernet(data_dir: Path) -> Fernet:
    """Key from CARDPAY_SECRET_KEY (any string; hashed to a Fernet key). Without it, a
    random key is generated once into <data dir>/.secret_key — that keeps things working
    but stores the key beside the data, so set the env var in production."""
    raw = os.environ.get("CARDPAY_SECRET_KEY", "").strip()
    if not raw:
        kf = data_dir / ".secret_key"
        if not kf.exists():
            kf.write_text(secrets.token_urlsafe(48))
            os.chmod(kf, 0o600)
            print("[store] WARNING: CARDPAY_SECRET_KEY not set — generated a key in the data folder. "
                  "Set CARDPAY_SECRET_KEY in Coolify so secrets aren't encrypted with a key stored next to them.")
        raw = kf.read_text().strip()
    key = base64.urlsafe_b64encode(hashlib.sha256(("cardpay-v1:" + raw).encode()).digest())
    return Fernet(key)


class Store:
    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "app.db"
        self._fernet = _load_fernet(self.dir)
        self._migrate_lock = threading.Lock()
        self._migrate()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # -- plumbing
    @contextlib.contextmanager
    def tx(self):
        """One connection per operation (the HTTP server is multi-threaded). Commits on
        success, rolls back on error."""
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=15000")
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def _migrate(self):
        with self._migrate_lock:
            c = sqlite3.connect(self.path, timeout=15)
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("CREATE TABLE IF NOT EXISTS schema_version(version INTEGER NOT NULL)")
                row = c.execute("SELECT version FROM schema_version").fetchone()
                ver = row[0] if row else 0
                if not row:
                    c.execute("INSERT INTO schema_version(version) VALUES (0)")
                    c.commit()
                for i, sql in enumerate(MIGRATIONS[ver:], start=ver + 1):
                    c.executescript("BEGIN;" + sql + f";UPDATE schema_version SET version={i};COMMIT;")
                    print(f"[store] schema migrated to v{i}")
            finally:
                c.close()

    def encrypt(self, s: str) -> str:
        return self._fernet.encrypt(s.encode()).decode()

    def decrypt(self, s):
        if not s:
            return None
        try:
            return self._fernet.decrypt(s.encode()).decode()
        except InvalidToken:
            return None  # key changed — treated as "not set", user reconnects

    # -- users
    @staticmethod
    def _user(row):
        if not row:
            return None
        return {"id": row["id"], "username": row["username"], "displayName": row["display_name"],
                "role": row["role"], "disabled": bool(row["disabled"]), "createdAt": row["created_at"]}

    def user_count(self) -> int:
        with self.tx() as c:
            return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def create_user(self, username, display_name, role, password, c=None):
        if role not in ROLES:
            raise ValueError("bad role")
        sql = "INSERT INTO users(username, display_name, role, pw_hash, created_at) VALUES (?,?,?,?,?)"
        args = (username, display_name, role, hash_password(password), now())
        if c is not None:
            return c.execute(sql, args).lastrowid
        with self.tx() as c2:
            return c2.execute(sql, args).lastrowid

    def get_user(self, uid):
        with self.tx() as c:
            return self._user(c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())

    def username_taken(self, username) -> bool:
        with self.tx() as c:
            return c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone() is not None

    def check_login(self, username, password):
        """Returns the user dict on success, else None. Disabled users can't log in."""
        with self.tx() as c:
            row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not row:
            verify_password(password, _DUMMY_HASH)
            return None
        if not verify_password(password, row["pw_hash"]) or row["disabled"]:
            return None
        return self._user(row)

    def set_password(self, uid, password):
        with self.tx() as c:
            c.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_password(password), uid))

    def list_users(self):
        with self.tx() as c:
            rows = c.execute("""SELECT u.*, g.email AS g_email, g.token_enc IS NOT NULL AS g_conn,
                                       g.last_sync_at AS g_sync, g.last_error AS g_err
                                FROM users u LEFT JOIN gmail_accounts g ON g.user_id=u.id
                                ORDER BY u.id""").fetchall()
        out = []
        for r in rows:
            u = self._user(r)
            u["gmail"] = {"connected": bool(r["g_conn"]), "email": r["g_email"],
                          "lastSyncAt": r["g_sync"], "lastError": r["g_err"]}
            out.append(u)
        return out

    def update_user(self, uid, role=None, disabled=None, display_name=None):
        """Owner-only edits. Refuses to leave the household without an active owner."""
        with self.tx() as c:
            row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not row:
                return "no such user"
            new_role = role if role is not None else row["role"]
            new_dis = int(bool(disabled)) if disabled is not None else row["disabled"]
            if new_role not in ROLES:
                return "bad role"
            if row["role"] == "owner" and (new_role != "owner" or new_dis):
                n = c.execute("SELECT COUNT(*) FROM users WHERE role='owner' AND disabled=0 AND id<>?",
                              (uid,)).fetchone()[0]
                if n == 0:
                    return "the household needs at least one active owner"
            c.execute("UPDATE users SET role=?, disabled=?, display_name=? WHERE id=?",
                      (new_role, new_dis, display_name if display_name else row["display_name"], uid))
            if new_dis or new_role != row["role"]:
                c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))  # force re-login
        return None

    # -- sessions
    def create_session(self, uid) -> str:
        token = secrets.token_urlsafe(32)
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE expires_at<?", (now(),))
            c.execute("INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                      (_sha256(token), uid, now(), now() + SESSION_SECONDS))
        return token

    def session_user(self, token):
        if not token:
            return None
        with self.tx() as c:
            row = c.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
                               WHERE s.token_hash=? AND s.expires_at>? AND u.disabled=0""",
                            (_sha256(token), now())).fetchone()
        return self._user(row)

    def delete_session(self, token):
        if token:
            with self.tx() as c:
                c.execute("DELETE FROM sessions WHERE token_hash=?", (_sha256(token),))

    def delete_other_sessions(self, uid, keep_token):
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (uid, _sha256(keep_token or "")))

    # -- invites
    def create_invite(self, role, created_by) -> str:
        token = secrets.token_urlsafe(24)
        with self.tx() as c:
            c.execute("DELETE FROM invites WHERE used_at IS NULL AND expires_at<?", (now(),))
            c.execute("INSERT INTO invites(token_hash, role, created_by, created_at, expires_at) VALUES (?,?,?,?,?)",
                      (_sha256(token), role, created_by, now(), now() + INVITE_SECONDS))
        return token

    def invite_info(self, token):
        with self.tx() as c:
            row = c.execute("SELECT role FROM invites WHERE token_hash=? AND used_at IS NULL AND expires_at>?",
                            (_sha256(token or ""), now())).fetchone()
        return {"role": row["role"]} if row else None

    def accept_invite(self, token, username, display_name, password):
        """Atomically consumes a valid, unused, unexpired invite and creates the user.
        Returns (user, None) or (None, error)."""
        with self.tx() as c:
            row = c.execute("SELECT * FROM invites WHERE token_hash=? AND used_at IS NULL AND expires_at>?",
                            (_sha256(token or ""), now())).fetchone()
            if not row:
                return None, "This invite link is invalid, used or expired. Ask for a new one."
            if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                return None, "That username is taken."
            uid = self.create_user(username, display_name, row["role"], password, c=c)
            c.execute("UPDATE invites SET used_by=?, used_at=? WHERE token_hash=?", (uid, now(), row["token_hash"]))
        return self.get_user(uid), None

    # -- key/value (shared state)
    def get_json(self, key):
        with self.tx() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_json(self, key, obj, uid=None):
        with self.tx() as c:
            c.execute("""INSERT INTO kv(key, value, updated_at, updated_by) VALUES (?,?,?,?)
                         ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                           updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
                      (key, json.dumps(obj, ensure_ascii=False), now(), uid))

    def keys_with_prefix(self, prefix):
        with self.tx() as c:
            return [r["key"] for r in c.execute("SELECT key FROM kv WHERE key LIKE ? ORDER BY key",
                                                (prefix.replace("%", "") + "%",))]

    # -- per-user Gmail
    def _ensure_gmail_row(self, c, uid):
        c.execute("INSERT OR IGNORE INTO gmail_accounts(user_id) VALUES (?)", (uid,))

    def gmail(self, uid, with_secrets=False):
        with self.tx() as c:
            row = c.execute("SELECT * FROM gmail_accounts WHERE user_id=?", (uid,)).fetchone()
        info = {"connected": False, "email": None, "hasDob": False, "lastSyncAt": None, "lastError": None}
        if row:
            info.update(connected=row["token_enc"] is not None, email=row["email"],
                        hasDob=row["dob_enc"] is not None, lastSyncAt=row["last_sync_at"],
                        lastError=row["last_error"])
            if with_secrets:
                info["token"] = self.decrypt(row["token_enc"])
                info["dob"] = self.decrypt(row["dob_enc"])
        return info

    def set_gmail_token(self, uid, email, token_json):
        with self.tx() as c:
            self._ensure_gmail_row(c, uid)
            c.execute("UPDATE gmail_accounts SET email=?, token_enc=?, connected_at=?, last_error=NULL WHERE user_id=?",
                      (email, self.encrypt(token_json), now(), uid))

    def clear_gmail_token(self, uid):
        with self.tx() as c:
            c.execute("UPDATE gmail_accounts SET token_enc=NULL, email=NULL, last_error=NULL WHERE user_id=?", (uid,))

    def set_dob(self, uid, dob):
        with self.tx() as c:
            self._ensure_gmail_row(c, uid)
            c.execute("UPDATE gmail_accounts SET dob_enc=? WHERE user_id=?", (self.encrypt(dob), uid))

    def set_sync_result(self, uid, error=None):
        with self.tx() as c:
            self._ensure_gmail_row(c, uid)
            if error:
                c.execute("UPDATE gmail_accounts SET last_error=? WHERE user_id=?", (error[:500], uid))
            else:
                c.execute("UPDATE gmail_accounts SET last_sync_at=?, last_error=NULL WHERE user_id=?", (now(), uid))

    def connected_gmail_users(self):
        with self.tx() as c:
            return [r["user_id"] for r in c.execute(
                """SELECT g.user_id FROM gmail_accounts g JOIN users u ON u.id=g.user_id
                   WHERE g.token_enc IS NOT NULL AND u.disabled=0 ORDER BY g.user_id""")]

    # -- OAuth state (CSRF protection for the Gmail connect flow)
    def create_oauth_state(self, uid, verifier, redirect_uri) -> str:
        state = secrets.token_urlsafe(24)
        with self.tx() as c:
            c.execute("DELETE FROM oauth_states WHERE expires_at<?", (now(),))
            c.execute("INSERT INTO oauth_states(state, user_id, verifier, redirect_uri, expires_at) VALUES (?,?,?,?,?)",
                      (state, uid, verifier, redirect_uri, now() + OAUTH_STATE_SECONDS))
        return state

    def pop_oauth_state(self, state):
        with self.tx() as c:
            row = c.execute("SELECT * FROM oauth_states WHERE state=? AND expires_at>?", (state or "", now())).fetchone()
            c.execute("DELETE FROM oauth_states WHERE state=?", (state or "",))
        return dict(row) if row else None
