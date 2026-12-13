from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import secrets
import sqlite3
import time
import uuid
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlencode
from urllib.request import Request as URLRequest, urlopen

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("CARGOSYNC_DATA_DIR", str(ROOT / "data"))).resolve()
UPLOAD_DIR = DATA_DIR / "documents"
DB_PATH = DATA_DIR / "cargosync.sqlite3"
INDEX_PATH = ROOT / "index.html"
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

SESSION_COOKIE = "cargosync_session"
SESSION_DAYS = int(os.getenv("CARGOSYNC_SESSION_DAYS", "7"))
COOKIE_SECURE = os.getenv("CARGOSYNC_SECURE_COOKIES", "0").lower() in {"1", "true", "yes"}
MAX_DOCUMENT_BYTES = 15 * 1024 * 1024
ACCESSORIAL_DOC_TYPES = {"detention", "tonu", "layover", "pallet_exchange", "washout", "lumper", "escort"}
ALLOWED_DOCUMENTS = {
    ".pdf": {"application/pdf"},
    ".png": {"image/png"},
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    ".webp": {"image/webp"},
}
STATE_KEYS = {
    "cargosync_schedule_v2": "team",
    "cargosync_drivers_v1": "team",
    "reefer_dispatch_stage1_loads_v1": "user",
}
ROLES = {"admin", "dispatcher", "viewer"}
password_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)

app = FastAPI(title="CargoSync Dispatch API", version="1.0.0", docs_url=None, redoc_url=None)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat(timespec="seconds")


DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
REQUIRE_POSTGRES = os.getenv("CARGOSYNC_REQUIRE_POSTGRES", "").strip().lower() in {"1", "true", "yes"}
if DATABASE_URL and not DATABASE_URL.startswith(("postgres://", "postgresql://")):
    raise RuntimeError("DATABASE_URL must be a PostgreSQL connection URL")
if REQUIRE_POSTGRES and not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required; refusing to fall back to temporary SQLite storage")
USE_POSTGRES = bool(DATABASE_URL)


class PostgresConnection:
    """Small compatibility wrapper so the tested SQLite SQL can run on PostgreSQL."""
    def __init__(self, conn):
        self.conn = conn

    @staticmethod
    def _sql(query: str) -> str:
        query = query.replace("username TEXT NOT NULL UNIQUE COLLATE NOCASE", "username TEXT NOT NULL UNIQUE")
        query = query.replace("username=? COLLATE NOCASE", "username=?")
        query = query.replace("name COLLATE NOCASE", "LOWER(name)")
        query = query.replace("?", "%s")
        return query

    def execute(self, query, params=()):
        return self.conn.execute(self._sql(query), params)

    def executescript(self, script: str):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        self.conn.close()
        return False


def connect():
    if USE_POSTGRES:
        import psycopg
        from psycopg.rows import dict_row
        return PostgresConnection(psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10))
    c = sqlite3.connect(DB_PATH, timeout=15, isolation_level="DEFERRED")
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("PRAGMA busy_timeout = 15000")
    return c


@contextmanager
def db():
    c = connect()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def init_db() -> None:
    with db() as c:
        if not USE_POSTGRES:
            c.execute("PRAGMA journal_mode=WAL")
        schema = """
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin','dispatcher','viewer')),
            active INTEGER NOT NULL DEFAULT 1,
            must_change_password INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            created_by TEXT,
            password_changed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
        CREATE TABLE IF NOT EXISTS login_attempts (
            ip TEXT NOT NULL,
            username TEXT NOT NULL,
            fail_count INTEGER NOT NULL,
            first_failed_at TEXT NOT NULL,
            locked_until TEXT,
            PRIMARY KEY(ip, username)
        );
        CREATE TABLE IF NOT EXISTS workspace_state (
            state_key TEXT NOT NULL,
            user_id TEXT NOT NULL DEFAULT '',
            value_json TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL,
            updated_by TEXT,
            PRIMARY KEY(state_key, user_id)
        );
        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            load_id TEXT NOT NULL,
            doc_type TEXT NOT NULL CHECK(doc_type IN ('rate','pod')),
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            file_bytes BLOB,
            uploaded_by TEXT NOT NULL,
            uploaded_at TEXT NOT NULL,
            UNIQUE(load_id, doc_type)
        );
        CREATE INDEX IF NOT EXISTS idx_documents_load ON documents(load_id);
        CREATE TABLE IF NOT EXISTS accessorial_documents (
            id TEXT PRIMARY KEY,
            load_id TEXT NOT NULL,
            doc_type TEXT NOT NULL CHECK(doc_type IN ('detention','tonu','layover','pallet_exchange','washout','lumper')),
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            file_bytes BLOB,
            uploaded_by TEXT NOT NULL,
            uploaded_at TEXT NOT NULL,
            UNIQUE(load_id, doc_type)
        );
        CREATE INDEX IF NOT EXISTS idx_accessorial_documents_load ON accessorial_documents(load_id);
        CREATE TABLE IF NOT EXISTS finance_commissions (
            dispatcher_id TEXT PRIMARY KEY,
            commission_percent REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            updated_by TEXT
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            user_id TEXT,
            username TEXT,
            action TEXT NOT NULL,
            target_type TEXT,
            target_id TEXT,
            detail_json TEXT
        );
        """
        if USE_POSTGRES:
            schema = schema.replace("username TEXT NOT NULL UNIQUE COLLATE NOCASE", "username TEXT NOT NULL UNIQUE")
            schema = schema.replace("id INTEGER PRIMARY KEY AUTOINCREMENT", "id BIGSERIAL PRIMARY KEY")
            schema = schema.replace("file_bytes BLOB", "file_bytes BYTEA")
        c.executescript(schema)
        # Extend the accessorial receipt type constraint without losing existing uploads.
        if USE_POSTGRES:
            c.execute("ALTER TABLE accessorial_documents DROP CONSTRAINT IF EXISTS accessorial_documents_doc_type_check")
            c.execute("ALTER TABLE accessorial_documents ADD CONSTRAINT accessorial_documents_doc_type_check CHECK(doc_type IN ('detention','tonu','layover','pallet_exchange','washout','lumper','escort'))")
        else:
            accessorial_schema = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='accessorial_documents'").fetchone()
            if accessorial_schema and "'escort'" not in (accessorial_schema["sql"] or ""):
                c.execute("""CREATE TABLE accessorial_documents_new (
                    id TEXT PRIMARY KEY, load_id TEXT NOT NULL,
                    doc_type TEXT NOT NULL CHECK(doc_type IN ('detention','tonu','layover','pallet_exchange','washout','lumper','escort')),
                    original_name TEXT NOT NULL, stored_name TEXT NOT NULL, content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL, file_bytes BLOB, uploaded_by TEXT NOT NULL,
                    uploaded_at TEXT NOT NULL, UNIQUE(load_id, doc_type)
                )""")
                c.execute("INSERT INTO accessorial_documents_new SELECT * FROM accessorial_documents")
                c.execute("DROP TABLE accessorial_documents")
                c.execute("ALTER TABLE accessorial_documents_new RENAME TO accessorial_documents")
                c.execute("CREATE INDEX IF NOT EXISTS idx_accessorial_documents_load ON accessorial_documents(load_id)")
        # Keep existing databases compatible: Pro Viewer is stored as a viewer
        # plus a capability flag so old SQLite CHECK constraints remain valid.
        if USE_POSTGRES:
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_viewer INTEGER NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT NOT NULL DEFAULT ''")
        else:
            user_columns = {row["name"] for row in c.execute("PRAGMA table_info(users)").fetchall()}
            if "pro_viewer" not in user_columns:
                c.execute("ALTER TABLE users ADD COLUMN pro_viewer INTEGER NOT NULL DEFAULT 0")
            if "phone" not in user_columns:
                c.execute("ALTER TABLE users ADD COLUMN phone TEXT NOT NULL DEFAULT ''")

        # Create the first administrator only on a genuinely empty users table.
        # The temporary password is supplied through Render's secret environment
        # variable and must be changed immediately after the first login.
        bootstrap_password = os.getenv("CARGOSYNC_BOOTSTRAP_ADMIN_PASSWORD", "")
        if bootstrap_password and not c.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            bootstrap_name = os.getenv("CARGOSYNC_BOOTSTRAP_ADMIN_NAME", "Workspace Admin").strip() or "Workspace Admin"
            bootstrap_username = os.getenv("CARGOSYNC_BOOTSTRAP_ADMIN_USERNAME", "admin").strip().lower() or "admin"
            bootstrap_now = iso()
            c.execute(
                "INSERT INTO users(id,name,username,password_hash,role,active,must_change_password,created_at,created_by,pro_viewer) "
                "VALUES(?,?,?,?, 'admin',1,1,?,NULL,0)",
                ("user-" + uuid.uuid4().hex, bootstrap_name, bootstrap_username,
                 password_hasher.hash(bootstrap_password), bootstrap_now),
            )


init_db()

# CargoSync ↔ Samsara truck mapping is kept separately from the dispatch roster.
# This table is additive and does not rewrite existing users, drivers, loads, or documents.
with db() as c:
    c.execute("""
        CREATE TABLE IF NOT EXISTS samsara_vehicle_mappings (
            truck_number TEXT PRIMARY KEY,
            vehicle_id TEXT NOT NULL UNIQUE,
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL
        )
    """)


def log_storage_diagnostics() -> None:
    """Log safe storage identity and row counts for deployment verification."""
    backend = "postgres" if USE_POSTGRES else "sqlite"
    identity = ""
    if USE_POSTGRES:
        parsed = __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(DATABASE_URL)
        identity = f" host={parsed.hostname or 'unknown'} database={parsed.path.lstrip('/') or 'unknown'}"
    else:
        try:
            identity = f" file={DB_PATH} bytes={DB_PATH.stat().st_size if DB_PATH.exists() else 0}"
        except OSError:
            identity = f" file={DB_PATH} bytes=unavailable"
    try:
        with db() as c:
            counts = {}
            for table in ("users", "workspace_state", "documents", "accessorial_documents", "audit_log"):
                counts[table] = int(c.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
        print(f"CargoSync storage backend={backend}{identity} rows={json.dumps(counts, sort_keys=True)}", flush=True)
    except Exception as exc:
        print(f"CargoSync storage diagnostic failed backend={backend}{identity} error={type(exc).__name__}: {exc}", flush=True)


log_storage_diagnostics()


def audit(c: sqlite3.Connection, user: sqlite3.Row | dict | None, action: str,
          target_type: str | None = None, target_id: str | None = None,
          detail: dict | None = None) -> None:
    c.execute(
        "INSERT INTO audit_log(at,user_id,username,action,target_type,target_id,detail_json) VALUES(?,?,?,?,?,?,?)",
        (iso(), (user["id"] if user else None), (user["username"] if user else None), action,
         target_type, target_id, json.dumps(detail or {}, ensure_ascii=False)),
    )


def clear_max_login_recovery_gate_once() -> None:
    """One-time recovery for Max's specific temporary-password reset from 2026-12-12."""
    recovery_password_changed_at = "2026-12-12T13:59:07+00:00"
    with db() as c:
        user = c.execute(
            "SELECT * FROM users WHERE username=? COLLATE NOCASE AND must_change_password=1 AND password_changed_at=?",
            ("max", recovery_password_changed_at),
        ).fetchone()
        if user:
            c.execute("UPDATE users SET must_change_password=0 WHERE id=?", (user["id"],))
            audit(c, user, "password_change_gate_cleared", "user", user["id"],
                  {"reason": "one_time_login_recovery"})


# This is keyed to the exact reset timestamp, so later administrator password resets
# for Max will continue to require a password change as normal.
clear_max_login_recovery_gate_once()


def reset_admin_password_from_env_once() -> None:
    """Apply an explicitly configured, one-time admin password reset."""
    reset_password = os.getenv("CARGOSYNC_ADMIN_RESET_PASSWORD", "")
    reset_id = os.getenv("CARGOSYNC_ADMIN_RESET_ID", "").strip()
    if not reset_password and not reset_id:
        return
    if not reset_password or len(reset_password) < 8 or not reset_id or len(reset_id) > 64:
        raise RuntimeError("Admin password reset requires a password of at least 8 characters and a reset ID")
    detail_json = json.dumps({"reset_id": reset_id}, ensure_ascii=False)
    with db() as c:
        admin = c.execute(
            "SELECT * FROM users WHERE username=? AND role='admin' AND active=1",
            ("admin",),
        ).fetchone()
        if not admin:
            raise RuntimeError("Active admin account was not found; refusing password reset")
        done = c.execute(
            "SELECT 1 FROM audit_log WHERE action=? AND target_id=? AND detail_json=? LIMIT 1",
            ("admin_password_reset_env_once", admin["id"], detail_json),
        ).fetchone()
        if done:
            return
        changed_at = iso()
        c.execute(
            "UPDATE users SET password_hash=?,must_change_password=1,password_changed_at=? WHERE id=?",
            (password_hasher.hash(reset_password), changed_at, admin["id"]),
        )
        c.execute("DELETE FROM sessions WHERE user_id=?", (admin["id"],))
        audit(c, admin, "admin_password_reset_env_once", "user", admin["id"], {"reset_id": reset_id})
    print("CargoSync: one-time admin password reset applied; active sessions revoked.", flush=True)


reset_admin_password_from_env_once()


def public_user(row: sqlite3.Row | dict) -> dict[str, Any]:
    return {
        "id": row["id"], "name": row["name"], "username": row["username"],
        "role": "pro_viewer" if bool(row["pro_viewer"]) else row["role"], "active": bool(row["active"]),
        "mustChangePassword": bool(row["must_change_password"]),
        "createdAt": row["created_at"], "createdBy": row["created_by"] or "", "phone": row["phone"] or "",
    }


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_current_user(request: Request) -> sqlite3.Row:
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        raise HTTPException(status_code=401, detail="Sign in required")
    with db() as c:
        row = c.execute(
            "SELECT u.*,s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
            (token_digest(token),),
        ).fetchone()
        if not row or not row["active"] or row["expires_at"] <= iso():
            c.execute("DELETE FROM sessions WHERE token_hash=?", (token_digest(token),))
            raise HTTPException(status_code=401, detail="Session expired; sign in again")
        if row["must_change_password"] and not (request.url.path == "/api/auth/password" and request.method == "POST"):
            raise HTTPException(status_code=403, detail={"code": "PASSWORD_CHANGE_REQUIRED", "message": "Change your temporary password before using CargoSync."})
        c.execute("UPDATE sessions SET last_seen_at=? WHERE token_hash=?", (iso(), token_digest(token)))
        return row


def effective_role(user: sqlite3.Row | dict) -> str:
    """Return the public role while preserving compatibility with existing DB constraints."""
    return "pro_viewer" if bool(user["pro_viewer"]) else str(user["role"])


def admin_user(user: sqlite3.Row = Depends(get_current_user)) -> sqlite3.Row:
    if effective_role(user) != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user


def can_edit_load(user: sqlite3.Row, load: dict, drivers: list[dict]) -> bool:
    role = effective_role(user)
    if role in {"admin", "pro_viewer"}:
        return True
    if role != "dispatcher":
        return False
    # Never trust the dispatcherId supplied by the browser alone. The driver's
    # current roster assignment is authoritative, including after reassignment.
    name, truck = str(load.get("driver", "")), str(load.get("truck", ""))
    driver = next((d for d in drivers if d.get("name") == name and str(d.get("truck", "")) == truck), None)
    if not driver or driver.get("dispatcherId") != user["id"]:
        return False
    return not load.get("dispatcherId") or load.get("dispatcherId") == user["id"]


def read_state(c: sqlite3.Connection, key: str, user_id: str | None = None) -> tuple[Any, int]:
    scope = STATE_KEYS[key]
    owner = user_id if scope == "user" else ""
    row = c.execute("SELECT value_json,version FROM workspace_state WHERE state_key=? AND user_id=?", (key, owner or "")).fetchone()
    if row:
        try:
            return json.loads(row["value_json"]), int(row["version"])
        except json.JSONDecodeError:
            return [], int(row["version"])
    return [], 0


def safe_bootstrap(c: sqlite3.Connection, user: sqlite3.Row | None) -> dict:
    if not user:
        return {"authenticated": False, "currentUser": None, "users": [], "states": {}, "versions": {}}
    if bool(user["must_change_password"]):
        # Do not place workspace data in the page before a temporary password is replaced.
        return {"authenticated": True, "currentUser": public_user(user), "users": [public_user(user)],
                "states": {key: [] for key in STATE_KEYS}, "versions": {key: 0 for key in STATE_KEYS}}
    users = [public_user(row) for row in c.execute("SELECT * FROM users ORDER BY CASE lower(username) WHEN 'ivan' THEN 0 WHEN 'max' THEN 1 WHEN 'alex' THEN 2 WHEN 'robert' THEN 3 WHEN 'andy' THEN 4 ELSE 99 END, name COLLATE NOCASE").fetchall()]
    states, versions = {}, {}
    for key, scope in STATE_KEYS.items():
        value, version = read_state(c, key, user["id"])
        states[key] = value
        versions[key] = version
    return {"authenticated": True, "currentUser": public_user(user), "users": users, "states": states, "versions": versions}


def encode_bootstrap(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.headers.get("origin"):
        origin = request.headers["origin"]
        host = request.headers.get("host", "")
        # Same-origin API only; deployments behind a reverse proxy should preserve the public Host.
        if origin.split("://", 1)[-1].rstrip("/").lower() != host.lower():
            return JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") or request.url.path == "/" else "no-cache"
    return response


class _SaferHTMLParser(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
    """Extract visible table rows from the public FMCSA SAFER Company Snapshot."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts = []
        self.in_cell = False
        self.cell_parts = []
        self.row_cells = []
        self.rows = []
        self.current_cell = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "title":
            self.in_title = True
        elif tag == "tr":
            self.row_cells = []
        elif tag in ("td", "th"):
            self.in_cell = True
            self.cell_parts = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "title":
            self.in_title = False
        elif tag in ("td", "th") and self.in_cell:
            value = " ".join("".join(self.cell_parts).split())
            self.row_cells.append(value)
            self.in_cell = False
        elif tag == "tr" and self.row_cells:
            cells = [x for x in self.row_cells if x]
            if cells:
                self.rows.append(cells)

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
        if self.in_cell:
            self.cell_parts.append(data)


def _safer_snapshot(mc_number: str) -> dict[str, Any]:
    params = urlencode({
        "query_param": "MC_MX",
        "query_string": mc_number,
        "query_type": "queryCarrierSnapshot",
        "searchtype": "ANY",
    })
    url = "https://safer.fmcsa.dot.gov/CompanySnapshot.aspx?" + params
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "text/html,application/xhtml+xml",
            "User-Agent": "Mozilla/5.0 (compatible; CargoSyncDispatch/1.0; carrier verification)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            page = resp.read(3_000_000).decode("utf-8", errors="replace")
            final_url = resp.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise HTTPException(status_code=502, detail="FMCSA SAFER blocked the automated server request (HTTP 403). This is not a WebKey error. Use the official FMCSA SAFER snapshot link in the checker, or use the QCMobile API with a valid WebKey.")
        raise HTTPException(status_code=502, detail=f"Official FMCSA SAFER site returned HTTP {exc.code}.")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise HTTPException(status_code=502, detail="Could not reach the official FMCSA SAFER site. Try again later.")

    parser = _SaferHTMLParser()
    parser.feed(page)
    title = " ".join("".join(parser.title_parts).split())
    text_content = " ".join(" ".join(cell for row in parser.rows for cell in row).split())
    page_lower = page.lower()
    no_record = (
        "no records matching" in page_lower
        or "no match was found" in page_lower
        or "no carrier" in page_lower and "found" in page_lower
    )
    if no_record:
        raise HTTPException(status_code=404, detail="No matching carrier was found in the official FMCSA SAFER database.")
    if not parser.rows and not text_content:
        raise HTTPException(status_code=502, detail="FMCSA SAFER returned an unreadable page.")

    fields: dict[str, str] = {}
    for cells in parser.rows:
        if len(cells) >= 2:
            key = cells[0].strip().rstrip(":")
            value = " | ".join(c.strip() for c in cells[1:] if c.strip())
            if key and value and len(key) < 140:
                fields[key] = value

    flat = " ".join(f"{k} {v}" for k, v in fields.items())
    def find_field(*needles):
        for key, value in fields.items():
            if any(n.lower() in key.lower() for n in needles):
                return value
        return ""

    dot_match = __import__("re").search(r"(?:USDOT|US DOT|DOT)\s*(?:Number)?\s*[:#]?\s*(\d{3,})", flat, __import__("re").I)
    dot_number = dot_match.group(1) if dot_match else ""
    legal_name = find_field("Legal Name", "Entity Name", "Company Name")
    if not legal_name and title and "safer" not in title.lower():
        legal_name = title
    status = find_field("Operating Status", "Operation Status")
    if not status:
        status = find_field("Out of Service Date")
    return {
        "carrier": {
            "legalName": legal_name,
            "dotNumber": dot_number,
            "docketNumber": mc_number,
            "status": status,
        },
        "records": {
            "saferSnapshot": fields or {"Snapshot": text_content[:12000]},
        },
        "queriedAt": datetime.now(timezone.utc).isoformat(),
        "source": "Official FMCSA SAFER Company Snapshot (public, no WebKey)",
        "sourceUrl": final_url,
        "pageTitle": title,
    }


@app.get("/api/fmcsa/status")
def fmcsa_status(user: sqlite3.Row = Depends(get_current_user)):
    """Check reachability of the public FMCSA SAFER snapshot without API credentials."""
    return {
        "configured": True,
        "provider": "FMCSA SAFER public Company Snapshot",
        "authenticationRequired": False,
        "lookupEndpoint": "/api/fmcsa/mc/{mc_number}",
        "status": "ready",
    }


@app.get("/api/fmcsa/mc/{mc_number}")
def fmcsa_mc_lookup(mc_number: str, user: sqlite3.Row = Depends(get_current_user)):
    """Look up an MC/MX docket number through the public official FMCSA SAFER website."""
    import re
    docket = re.sub(r"[^0-9]", "", mc_number or "")
    if not docket or len(docket) > 10:
        raise HTTPException(status_code=400, detail="Enter a valid numeric MC/MX number.")
    return _safer_snapshot(docket)


# Samsara read-only fleet integration.
_SAMSARA_FLEET_CACHE: dict[str, Any] = {"fetched_at": 0.0, "vehicles": []}


def _samsara_get_json(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    token = os.getenv("SAMSARA_API_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="Samsara API token is not configured on this CargoSync service.")
    url = "https://api.samsara.com" + path
    if params:
        url += "?" + urlencode(params)
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
            "User-Agent": "CargoSync-Dispatch/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(8_000_000)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise HTTPException(status_code=502, detail="Samsara returned an unexpected response.")
        return payload
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(
                status_code=502,
                detail="Samsara rejected the API token. Check that it has Read Vehicles and Read Vehicle Statistics permissions.",
            )
        if exc.code == 429:
            raise HTTPException(status_code=503, detail="Samsara rate limit reached. Retry in a moment.")
        raise HTTPException(status_code=502, detail=f"Samsara API request failed (HTTP {exc.code}).")
    except (urllib.error.URLError, TimeoutError):
        raise HTTPException(status_code=502, detail="CargoSync could not reach the Samsara API. Try again shortly.")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=502, detail="Samsara returned invalid JSON.")


def _samsara_get_all(path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = ""
    for _ in range(20):
        page_params = dict(params or {})
        page_params["limit"] = 512
        if cursor:
            page_params["after"] = cursor
        payload = _samsara_get_json(path, page_params)
        page_rows = payload.get("data", [])
        if not isinstance(page_rows, list):
            raise HTTPException(status_code=502, detail="Samsara returned an unexpected fleet data format.")
        rows.extend(row for row in page_rows if isinstance(row, dict))
        pagination = payload.get("pagination") or {}
        if not pagination.get("hasNextPage"):
            break
        next_cursor = str(pagination.get("endCursor") or "")
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return rows


def _samsara_stat_value(value: Any) -> Any:
    if isinstance(value, list):
        value = value[-1] if value else None
    if isinstance(value, dict):
        return value.get("value")
    return value


def _samsara_fetch_fleet(force_refresh: bool = False) -> list[dict[str, Any]]:
    now = time.monotonic()
    cached = _SAMSARA_FLEET_CACHE.get("vehicles") or []
    if not force_refresh and cached and now - float(_SAMSARA_FLEET_CACHE.get("fetched_at") or 0) < 15:
        return cached

    raw_vehicles = _samsara_get_all("/fleet/vehicles")
    raw_stats = _samsara_get_all(
        "/fleet/vehicles/stats",
        {"types": "gps,fuelPercents,obdOdometerMeters,engineStates"},
    )
    stats_by_id = {
        str(item.get("id")): item
        for item in raw_stats
        if item.get("id") is not None
    }

    vehicles: list[dict[str, Any]] = []
    for item in raw_vehicles:
        vehicle_id = str(item.get("id") or "")
        if not vehicle_id:
            continue
        stat = stats_by_id.get(vehicle_id, {})
        gps = stat.get("gps")
        if isinstance(gps, list):
            gps = gps[-1] if gps else None
        if not isinstance(gps, dict):
            gps = None
        external_ids = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
        odometer_meters = _samsara_stat_value(
            stat.get("obdOdometerMeters") or stat.get("odometerMeters")
        )
        fuel_percent = _samsara_stat_value(stat.get("fuelPercents"))
        engine_state = _samsara_stat_value(stat.get("engineStates"))
        vehicles.append({
            "id": vehicle_id,
            "name": str(item.get("name") or ("Vehicle " + vehicle_id)),
            "vin": str(item.get("vin") or external_ids.get("samsara.vin") or ""),
            "licensePlate": str(item.get("licensePlate") or ""),
            "make": str(item.get("make") or ""),
            "model": str(item.get("model") or ""),
            "year": item.get("year"),
            "gps": gps,
            "fuelPercent": fuel_percent,
            "odometerMiles": round(float(odometer_meters) / 1609.344, 1) if odometer_meters not in (None, "") else None,
            "engineState": str(engine_state or ""),
        })

    _SAMSARA_FLEET_CACHE["vehicles"] = vehicles
    _SAMSARA_FLEET_CACHE["fetched_at"] = now
    return vehicles


@app.get("/api/samsara/fleet")
def samsara_fleet(
    refresh: bool = False,
    user: sqlite3.Row = Depends(get_current_user),
):
    role = effective_role(user)
    if role not in {"admin", "dispatcher"}:
        raise HTTPException(status_code=403, detail="Samsara fleet data is available only to administrators and dispatchers.")

    vehicles = _samsara_fetch_fleet(force_refresh=refresh)
    with db() as c:
        drivers, _ = read_state(c, "cargosync_drivers_v1")
        loads, _ = read_state(c, "cargosync_schedule_v2")
        mapping_rows = c.execute(
            "SELECT truck_number,vehicle_id,updated_at,updated_by FROM samsara_vehicle_mappings ORDER BY truck_number"
        ).fetchall()

    driver_by_truck = {
        str(driver.get("truck") or "").strip(): driver
        for driver in drivers
        if isinstance(driver, dict) and str(driver.get("truck") or "").strip()
    }
    mappings = [
        {
            "truckNumber": str(row["truck_number"]),
            "vehicleId": str(row["vehicle_id"]),
            "updatedAt": str(row["updated_at"]),
            "updatedBy": str(row["updated_by"]),
        }
        for row in mapping_rows
    ]
    trucks = [
        {
            "truckNumber": truck_number,
            "driverName": str(driver.get("name") or ""),
            "driverStatus": str(driver.get("status") or ""),
            "trailerNumber": str(driver.get("trailerNumber") or ""),
            "dispatcherId": driver.get("dispatcherId"),
        }
        for truck_number, driver in driver_by_truck.items()
    ]

    if role == "dispatcher":
        assigned_trucks = {
            truck["truckNumber"] for truck in trucks
            if truck.get("dispatcherId") == user["id"]
        }
        mappings = [mapping for mapping in mappings if mapping["truckNumber"] in assigned_trucks]
        allowed_vehicle_ids = {mapping["vehicleId"] for mapping in mappings}
        vehicles = [vehicle for vehicle in vehicles if vehicle["id"] in allowed_vehicle_ids]
        trucks = [truck for truck in trucks if truck["truckNumber"] in assigned_trucks]
    else:
        assigned_trucks = set(driver_by_truck.keys())

    mapping_by_vehicle = {mapping["vehicleId"]: mapping["truckNumber"] for mapping in mappings}

    active_loads = []
    loads_by_truck: dict[str, list[dict[str, Any]]] = {}
    for load in loads if isinstance(loads, list) else []:
        if not isinstance(load, dict):
            continue
        status = str(load.get("status") or "").strip().lower()
        if status not in {"booked", "transit", "protransport"}:
            continue
        truck_number = str(load.get("truck") or "").strip()
        if not truck_number or (role == "dispatcher" and truck_number not in assigned_trucks):
            continue
        driver = driver_by_truck.get(truck_number, {})
        load_summary = {
            "id": str(load.get("id") or ""),
            "number": str(load.get("number") or load.get("loadNumber") or load.get("id") or "Load"),
            "truckNumber": truck_number,
            "driverName": str(load.get("driver") or driver.get("name") or ""),
            "pickup": str(load.get("pickup") or load.get("pu") or ""),
            "delivery": str(load.get("delivery") or load.get("del") or ""),
            "pickupDate": str(load.get("puDate") or load.get("pickupDate") or load.get("date") or ""),
            "status": status,
            "broker": str(load.get("broker") or ""),
            "rate": load.get("rate"),
        }
        active_loads.append(load_summary)
        loads_by_truck.setdefault(truck_number, []).append(load_summary)

    for vehicle in vehicles:
        truck_number = mapping_by_vehicle.get(vehicle["id"], "")
        driver = driver_by_truck.get(truck_number, {})
        vehicle["truckNumber"] = truck_number
        vehicle["driverName"] = str(driver.get("name") or "")
        vehicle["trailerNumber"] = str(driver.get("trailerNumber") or "")
        vehicle["currentLoad"] = (loads_by_truck.get(truck_number) or [None])[0]

    return {
        "connected": True,
        "totalVehicles": len(vehicles),
        "vehicles": vehicles,
        "trucks": trucks,
        "mappings": mappings,
        "activeLoads": active_loads,
        "fetchedAt": iso(),
        "readOnly": True,
    }


@app.post("/api/samsara/mappings")
def save_samsara_mapping(body: dict[str, Any], user: sqlite3.Row = Depends(admin_user)):
    truck_number = str(body.get("truckNumber") or "").strip()
    vehicle_id = str(body.get("vehicleId") or "").strip()
    if not truck_number or len(truck_number) > 40:
        raise HTTPException(status_code=400, detail="Choose a valid CargoSync truck number.")
    with db() as c:
        drivers, _ = read_state(c, "cargosync_drivers_v1")
        if not any(str(driver.get("truck") or "").strip() == truck_number for driver in drivers if isinstance(driver, dict)):
            raise HTTPException(status_code=404, detail="That truck is not present in the CargoSync driver roster.")

        if not vehicle_id:
            c.execute("DELETE FROM samsara_vehicle_mappings WHERE truck_number=?", (truck_number,))
            audit(c, user, "samsara_vehicle_unmapped", "truck", truck_number)
            return {"ok": True, "truckNumber": truck_number, "vehicleId": ""}

        fleet = _samsara_fetch_fleet()
        if not any(vehicle["id"] == vehicle_id for vehicle in fleet):
            raise HTTPException(status_code=404, detail="The selected Samsara vehicle was not found.")
        already_used = c.execute(
            "SELECT truck_number FROM samsara_vehicle_mappings WHERE vehicle_id=? AND truck_number<>?",
            (vehicle_id, truck_number),
        ).fetchone()
        if already_used:
            raise HTTPException(status_code=409, detail="That Samsara vehicle is already assigned to CargoSync truck " + str(already_used["truck_number"]) + ".")

        existing = c.execute(
            "SELECT truck_number FROM samsara_vehicle_mappings WHERE truck_number=?",
            (truck_number,),
        ).fetchone()
        if existing:
            c.execute(
                "UPDATE samsara_vehicle_mappings SET vehicle_id=?,updated_at=?,updated_by=? WHERE truck_number=?",
                (vehicle_id, iso(), user["username"], truck_number),
            )
        else:
            c.execute(
                "INSERT INTO samsara_vehicle_mappings(truck_number,vehicle_id,updated_at,updated_by) VALUES(?,?,?,?)",
                (truck_number, vehicle_id, iso(), user["username"]),
            )
        audit(c, user, "samsara_vehicle_mapped", "truck", truck_number, {"vehicleId": vehicle_id})
    return {"ok": True, "truckNumber": truck_number, "vehicleId": vehicle_id}


@app.get("/health")
def health():
    # Expose non-secret storage diagnostics so Render health checks also verify
    # the configured database, not merely that the ASGI process is alive.
    backend = "postgres" if USE_POSTGRES else "sqlite"
    try:
        with db() as c:
            c.execute("SELECT 1").fetchone()
    except Exception as exc:
        print(f"CargoSync database health check failed ({backend}): {type(exc).__name__}: {exc}", flush=True)
        raise HTTPException(status_code=503, detail="Database unavailable")
    return {"ok": True, "service": "cargosync", "database": backend, "time": iso()}


@app.get("/", response_class=HTMLResponse)
@app.get("/index.html", response_class=HTMLResponse)
def home(request: Request):
    if not INDEX_PATH.exists():
        raise HTTPException(status_code=500, detail="CargoSync index.html is missing")
    html = INDEX_PATH.read_text(encoding="utf-8")
    token = request.cookies.get(SESSION_COOKIE, "")
    user = None
    if token:
        with db() as c:
            row = c.execute("SELECT u.*,s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?", (token_digest(token),)).fetchone()
            if row and row["active"] and row["expires_at"] > iso():
                user = row
    with db() as c:
        bootstrap = safe_bootstrap(c, user)
    boot_json = encode_bootstrap(bootstrap)
    inject = ("<script id=\"cargoServerBootstrap\">window.__CARGOSYNC_BOOTSTRAP__=" + boot_json + ";"
              + "(function(){var b=window.__CARGOSYNC_BOOTSTRAP__;var ks=['cargosync_schedule_v2','cargosync_drivers_v1','reefer_dispatch_stage1_loads_v1'];"
              + "try{if(b&&b.authenticated){localStorage.setItem('cargosync_local_users_v1',JSON.stringify(b.users||[]));ks.forEach(function(k){localStorage.setItem(k,JSON.stringify((b.states||{})[k]||[]))})}else{localStorage.removeItem('cargosync_local_users_v1');ks.forEach(function(k){localStorage.removeItem(k)})}}catch(e){} })();</script>")
    html = html.replace("<!-- CARGOSYNC_BOOTSTRAP -->", inject)
    login_error = request.query_params.get("login_error", "")
    error_messages = {
        "invalid": "Login or password is incorrect.",
        "locked": "Too many sign-in attempts. Please wait 15 minutes and try again.",
    }
    error_message = error_messages.get(login_error)
    if error_message:
        old_error = '<div class="login-error" id="loginError" role="alert"></div>'
        new_error = '<div class="login-error" id="loginError" role="alert" style="display:block">' + error_message + '</div>'
        html = html.replace(old_error, new_error, 1)
    return HTMLResponse(html)


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=256)


class UserCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=256)
    role: Literal["dispatcher", "viewer", "pro_viewer", "admin"] = "dispatcher"

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
        value = value.strip().lower()
        import re
        if not re.fullmatch(r"[a-z0-9._]{3,32}", value):
            raise ValueError("Login must be 3–32 characters: letters, numbers, dot, underscore")
        return value

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name is required")
        return value


class PasswordBody(BaseModel):
    password: str = Field(min_length=8, max_length=256)


class ChangePasswordBody(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


class DriverBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    truck: str = Field(min_length=1, max_length=50)
    status: str = Field(default="Available", max_length=40)
    dispatcherId: str = Field(min_length=1, max_length=100)
    phone: str = Field(default="", max_length=40)
    trailerNumber: str = Field(default="", max_length=50)
    notes: str = Field(default="", max_length=2000)


class DriverPatch(BaseModel):
    dispatcherId: str | None = None
    status: str | None = Field(default=None, max_length=40)
    truck: str | None = Field(default=None, min_length=1, max_length=50)
    phone: str | None = Field(default=None, max_length=40)
    trailerNumber: str | None = Field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=2000)


class StateBody(BaseModel):
    value: Any
    base_version: int | None = None


class CommissionBody(BaseModel):
    percent: float = Field(ge=0, le=100)


class ImportBody(BaseModel):
    format: str = "CargoSync-local-backup-v1"
    users: list[dict] = Field(default_factory=list)
    drivers: list[dict] = Field(default_factory=list)
    scheduleLoads: list[dict] = Field(default_factory=list)


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request, response: Response):
    username = body.username.strip().lower()
    ip = request.client.host if request.client else "unknown"
    now = utcnow()
    now_iso = iso(now)
    locked = False
    ok = False
    token = ""
    user = None
    with db() as c:
        attempt = c.execute(
            "SELECT fail_count,first_failed_at,locked_until FROM login_attempts WHERE ip=? AND username=?",
            (ip, username),
        ).fetchone()
        if attempt and attempt["locked_until"] and attempt["locked_until"] > now_iso:
            locked = True
        else:
            user = c.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
            if user and user["active"]:
                try:
                    ok = password_hasher.verify(user["password_hash"], body.password)
                except (VerifyMismatchError, VerificationError, ValueError):
                    ok = False
            if not ok:
                # Unknown usernames follow the same password-hash path to reduce timing differences.
                if not user:
                    password_hasher.hash(body.password[:256] or "invalid-placeholder-password")
                in_window = False
                if attempt:
                    try:
                        in_window = datetime.fromisoformat(attempt["first_failed_at"]) > now - timedelta(minutes=15)
                    except ValueError:
                        in_window = False
                fail_count = int(attempt["fail_count"]) + 1 if attempt and in_window else 1
                first_failed_at = attempt["first_failed_at"] if attempt and in_window else now_iso
                locked_until = iso(now + timedelta(minutes=15)) if fail_count >= 6 else None
                c.execute(
                    "INSERT INTO login_attempts(ip,username,fail_count,first_failed_at,locked_until) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(ip,username) DO UPDATE SET fail_count=excluded.fail_count,first_failed_at=excluded.first_failed_at,locked_until=excluded.locked_until",
                    (ip, username, fail_count, first_failed_at, locked_until),
                )
            else:
                c.execute("DELETE FROM login_attempts WHERE ip=? AND username=?", (ip, username))
                token = secrets.token_urlsafe(48)
                expires = now + timedelta(days=SESSION_DAYS)
                c.execute("INSERT INTO sessions(token_hash,user_id,expires_at,created_at,last_seen_at) VALUES(?,?,?,?,?)",
                          (token_digest(token), user["id"], iso(expires), now_iso, now_iso))
                audit(c, user, "login", "user", user["id"], {"ip": ip})
    if locked:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again in 15 minutes.")
    if not ok:
        raise HTTPException(status_code=401, detail="Login or password is incorrect")
    response.set_cookie(SESSION_COOKIE, token, httponly=True, secure=COOKIE_SECURE or request.url.scheme == "https",
                        samesite="lax", max_age=SESSION_DAYS * 86400, path="/")
    return {"ok": True, "user": public_user(user)}


@app.post("/login")
async def login_form(request: Request, response: Response):
    """Fallback HTML form login; works even when the browser's JS handler fails."""
    raw_body = await request.body()
    fields = parse_qs(raw_body.decode("utf-8", errors="replace"), keep_blank_values=True)
    username = (fields.get("username") or [""])[0].strip().lower()
    password = (fields.get("password") or [""])[0]

    if not username or len(username) > 32 or not password or len(password) > 256:
        error_code = "invalid"
    else:
        try:
            login(LoginBody(username=username, password=password), request, response)
            response.status_code = 303
            response.headers["Location"] = "/"
            return response
        except HTTPException as exc:
            error_code = "locked" if exc.status_code == 429 else "invalid"

    response.status_code = 303
    response.headers["Location"] = f"/?login_error={error_code}"
    return response


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE, "")
    with db() as c:
        if token:
            user = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?", (token_digest(token),)).fetchone()
            c.execute("DELETE FROM sessions WHERE token_hash=?", (token_digest(token),))
            if user:
                audit(c, user, "logout", "user", user["id"])
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax")
    return {"ok": True}


@app.get("/api/auth/me")
def whoami(user: sqlite3.Row = Depends(get_current_user)):
    return {"user": public_user(user)}


@app.post("/api/auth/password")
def change_password(body: ChangePasswordBody, request: Request, user: sqlite3.Row = Depends(get_current_user)):
    try:
        if not password_hasher.verify(user["password_hash"], body.current_password):
            raise HTTPException(status_code=400, detail="Current password is incorrect")
    except (VerifyMismatchError, VerificationError, ValueError):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if body.current_password == body.new_password:
        raise HTTPException(status_code=400, detail="Choose a different new password")
    with db() as c:
        c.execute("UPDATE users SET password_hash=?,must_change_password=0,password_changed_at=? WHERE id=?",
                  (password_hasher.hash(body.new_password), iso(), user["id"]))
        token = request.cookies.get(SESSION_COOKIE, "")
        c.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user["id"], token_digest(token)))
        audit(c, user, "password_changed", "user", user["id"])
    return {"ok": True}



@app.get("/api/users")
def list_users(user: sqlite3.Row = Depends(admin_user)):
    with db() as c:
        return {"users": [public_user(row) for row in c.execute("SELECT * FROM users ORDER BY CASE lower(username) WHEN 'ivan' THEN 0 WHEN 'max' THEN 1 WHEN 'alex' THEN 2 WHEN 'robert' THEN 3 WHEN 'andy' THEN 4 ELSE 99 END, name COLLATE NOCASE").fetchall()]}


@app.post("/api/users")
def create_user(body: UserCreate, user: sqlite3.Row = Depends(admin_user)):
    new_id = "user-" + uuid.uuid4().hex
    with db() as c:
        if c.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (body.username,)).fetchone():
            raise HTTPException(status_code=409, detail="That login already exists")
        now = iso()
        stored_role = "viewer" if body.role == "pro_viewer" else body.role
        pro_viewer = 1 if body.role == "pro_viewer" else 0
        c.execute("INSERT INTO users(id,name,username,password_hash,role,active,must_change_password,created_at,created_by,pro_viewer) VALUES(?,?,?,?,?,1,1,?,?,?)",
                  (new_id, body.name, body.username, password_hasher.hash(body.password), stored_role, now, user["username"], pro_viewer))
        audit(c, user, "user_created", "user", new_id, {"username": body.username, "role": body.role})
        row = c.execute("SELECT * FROM users WHERE id=?", (new_id,)).fetchone()
        return {"user": public_user(row)}


@app.post("/api/users/{user_id}/password")
def reset_password(user_id: str, body: PasswordBody, user: sqlite3.Row = Depends(admin_user)):
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="Use the Change password control to change your own password")
    with db() as c:
        target = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        c.execute("UPDATE users SET password_hash=?,must_change_password=1,password_changed_at=? WHERE id=?",
                  (password_hasher.hash(body.password), iso(), user_id))
        c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        audit(c, user, "password_reset", "user", user_id)
    return {"ok": True, "mustChangePassword": True}


@app.delete("/api/users/{user_id}")
def delete_user(user_id: str, user: sqlite3.Row = Depends(admin_user)):
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")
    with db() as c:
        target = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        if target["role"] == "admin" and c.execute("SELECT COUNT(*) n FROM users WHERE role='admin' AND active=1").fetchone()["n"] <= 1:
            raise HTTPException(status_code=400, detail="The workspace must retain at least one active administrator")
        if target["role"] == "dispatcher":
            drivers, version = read_state(c, "cargosync_drivers_v1")
            drivers = [({**d, "dispatcherId": None} if d.get("dispatcherId") == user_id else d) for d in drivers]
            c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES(?,'',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                      ("cargosync_drivers_v1", json.dumps(drivers, ensure_ascii=False), max(version, 0) + 1, iso(), user["username"]))
            loads, lver = read_state(c, "cargosync_schedule_v2")
            for load in loads:
                if load.get("dispatcherId") == user_id:
                    load["dispatcherId"] = None
            c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES(?,'',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                      ("cargosync_schedule_v2", json.dumps(loads, ensure_ascii=False), max(lver, 0) + 1, iso(), user["username"]))
        audit(c, user, "user_deleted", "user", user_id, {"username": target["username"]})
        c.execute("DELETE FROM users WHERE id=?", (user_id,))
    return {"ok": True}



def bootstrap_team_roster_from_env() -> None:
    """One-time, append-only import of dispatcher accounts and assigned drivers."""
    raw = os.getenv("CARGOSYNC_TEAM_ROSTER_IMPORT", "")
    if not raw:
        return
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("CARGOSYNC_TEAM_ROSTER_IMPORT is not valid JSON") from exc
    dispatchers = payload.get("dispatchers", [])
    incoming_drivers = payload.get("drivers", [])
    if len(dispatchers) != 5 or len(incoming_drivers) != 33:
        raise RuntimeError("Team roster import must contain exactly 5 dispatchers and 33 assigned drivers")
    with db() as c:
        if c.execute("SELECT 1 FROM audit_log WHERE action='team_roster_import' LIMIT 1").fetchone():
            return
        dispatcher_ids = {}
        for item in dispatchers:
            username = str(item.get("username", "")).strip().lower()
            name = str(item.get("name", "")).strip()
            phone = str(item.get("phone", "")).strip()
            password = username * 4
            if not username or not name or len(password) < 12:
                raise RuntimeError("Invalid dispatcher details in team roster import")
            existing = c.execute("SELECT * FROM users WHERE lower(username)=lower(?)", (username,)).fetchone()
            if existing:
                if existing["role"] != "dispatcher":
                    raise RuntimeError("Roster username already exists with a non-dispatcher role: " + username)
                dispatcher_id = existing["id"]
                c.execute("UPDATE users SET name=?,phone=? WHERE id=?", (name, phone, dispatcher_id))
            else:
                dispatcher_id = "user-" + uuid.uuid4().hex
                now = iso()
                c.execute(
                    "INSERT INTO users(id,name,username,password_hash,role,active,must_change_password,created_at,created_by,password_changed_at,pro_viewer,phone) VALUES(?,?,?,?, 'dispatcher',1,1,?,'roster_import',?,0,?)",
                    (dispatcher_id, name, username, password_hasher.hash(password), now, now, phone),
                )
            dispatcher_ids[name.lower()] = dispatcher_id
        drivers, version = read_state(c, "cargosync_drivers_v1")
        if not isinstance(drivers, list):
            drivers = []
        for item in incoming_drivers:
            name = str(item.get("name", "")).strip()
            truck = str(item.get("truck", "")).strip()
            trailer = str(item.get("trailerNumber", "")).strip()
            owner_name = str(item.get("dispatcher", "")).strip().lower()
            owner_id = dispatcher_ids.get(owner_name)
            if not name or not truck or not owner_id:
                raise RuntimeError("Invalid driver assignment in team roster import")
            existing_driver = next((d for d in drivers if str(d.get("name", "")).strip().lower() == name.lower() and str(d.get("truck", "")).strip() == truck), None)
            if existing_driver:
                existing_driver.update({"trailerNumber": trailer, "dispatcherId": owner_id})
            else:
                drivers.append({
                    "id": "driver-" + uuid.uuid4().hex,
                    "name": name, "truck": truck, "trailerNumber": trailer,
                    "dispatcherId": owner_id, "status": "Available", "phone": "", "notes": ""
                })
        now = iso()
        c.execute(
            "INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES('cargosync_drivers_v1','',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
            (json.dumps(drivers, ensure_ascii=False), version + 1, now, "roster_import"),
        )
        audit(c, None, "team_roster_import", "workspace", "team", {
            "dispatchers": len(dispatchers), "drivers": len(incoming_drivers),
            "unassignedExcluded": 7, "loadsImported": 0
        })


bootstrap_team_roster_from_env()


def bootstrap_driver_notes_from_env() -> None:
    """One-time import of driver detail notes from the December 2026 roster cell comments."""
    raw = os.getenv("CARGOSYNC_DRIVER_NOTES_IMPORT", "").strip()
    if not raw:
        return
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("CARGOSYNC_DRIVER_NOTES_IMPORT is not valid JSON") from exc
    if not isinstance(items, list) or len(items) != 33:
        raise RuntimeError("Driver notes import must contain exactly 33 driver records")
    keys = set()
    for item in items:
        truck = str(item.get("truck", "")).strip()
        trailer = str(item.get("trailerNumber", "")).strip()
        notes = str(item.get("notes", ""))
        if not truck or not trailer or not notes.strip() or len(notes) > 2000:
            raise RuntimeError("Invalid or oversized driver notes record")
        key = (truck, trailer)
        if key in keys:
            raise RuntimeError("Duplicate truck/trailer in driver notes import: " + "/".join(key))
        keys.add(key)
    with db() as c:
        if c.execute("SELECT 1 FROM audit_log WHERE action='driver_notes_import' LIMIT 1").fetchone():
            return
        drivers, version = read_state(c, "cargosync_drivers_v1")
        if not isinstance(drivers, list):
            raise RuntimeError("Driver roster is missing; refusing to import notes")
        updated = 0
        for item in items:
            truck = str(item["truck"]).strip()
            trailer = str(item["trailerNumber"]).strip()
            matches = [
                d for d in drivers
                if str(d.get("truck", "")).strip() == truck
                and str(d.get("trailerNumber", "")).strip() == trailer
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected exactly one existing driver for truck {truck} / trailer {trailer}; found {len(matches)}"
                )
            target = matches[0]
            target["notes"] = str(item["notes"])
            phone = str(item.get("phone", "")).strip()
            if phone:
                target["phone"] = phone
            updated += 1
        if updated != 33:
            raise RuntimeError(f"Expected to update 33 driver notes, updated {updated}")
        now = iso()
        c.execute(
            "INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) "
            "VALUES('cargosync_drivers_v1','',?,?,?,?) "
            "ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,"
            "version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
            (json.dumps(drivers, ensure_ascii=False), version + 1, now, "driver_notes_import"),
        )
        audit(c, None, "driver_notes_import", "workspace", "team", {
            "driversUpdated": updated,
            "source": "Schedule December 2026 cell notes",
            "phonesUpdated": sum(1 for item in items if str(item.get("phone", "")).strip()),
        })


bootstrap_driver_notes_from_env()


def bootstrap_dec14_schedule_from_env() -> None:
    """One-time import of the December 14 driver schedule as clearly marked drafts."""
    raw = os.getenv("CARGOSYNC_DEC14_SCHEDULE_IMPORT", "").strip()
    if not raw:
        return
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("CARGOSYNC_DEC14_SCHEDULE_IMPORT is not valid JSON") from exc
    if not isinstance(items, list) or len(items) != 21:
        raise RuntimeError("December 14 schedule import must contain exactly 21 rows")
    seen = set()
    for item in items:
        name = str(item.get("driver", "")).strip()
        truck = str(item.get("truck", "")).strip()
        delivery = str(item.get("delivery", "")).strip()
        source_row = int(item.get("sourceRow", 0))
        if not name or not truck or not delivery or not source_row:
            raise RuntimeError("Invalid driver, truck, destination, or source row in December 14 import")
        key = (name.lower(), truck)
        if key in seen:
            raise RuntimeError("Duplicate driver/truck in December 14 import: " + name + "/" + truck)
        seen.add(key)
    with db() as c:
        if c.execute("SELECT 1 FROM audit_log WHERE action='dec14_schedule_import' LIMIT 1").fetchone():
            return
        drivers, _ = read_state(c, "cargosync_drivers_v1")
        if not isinstance(drivers, list) or not drivers:
            raise RuntimeError("CargoSync driver roster is missing; refusing December 14 import")
        loads, version = read_state(c, "cargosync_schedule_v2")
        if loads:
            raise RuntimeError("CargoSync Schedule already contains loads; refusing to overwrite or merge automatically")
        imported = []
        for item in items:
            name = str(item["driver"]).strip()
            truck = str(item["truck"]).strip()
            matches = [
                driver for driver in drivers
                if str(driver.get("name", "")).strip().lower() == name.lower()
                and str(driver.get("truck", "")).strip() == truck
            ]
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected exactly one roster match for {name} / truck {truck}; found {len(matches)}"
                )
            driver = matches[0]
            actual_number = str(item.get("number", "")).strip()
            load_number = actual_number or ("PENDING-" + truck)
            source_note = str(item.get("sourceNote", "")).strip()
            if source_note and actual_number:
                note_lines = source_note.splitlines()
                first = note_lines[0].strip().lstrip("#").strip() if note_lines else ""
                if first == actual_number:
                    source_note = "\n".join(note_lines[1:]).strip()
            notes = [
                "Draft imported from Schedule December 2026, row for 14 Dec.",
                "Pickup location, rate, and broker are not present in the source. The 14 Dec date is the schedule-column marker only; pickup/delivery appointment details are not confirmed.",
            ]
            if not actual_number:
                notes.append("PENDING load number: no ProTransport number was present in the source.")
            if source_note:
                notes.append("Excel note: " + source_note)
            imported.append({
                "id": "excel-dec14-2026-row-" + str(int(item["sourceRow"])),
                "number": load_number,
                "rate": 0,
                "driver": name,
                "truck": truck,
                "dispatcherId": driver.get("dispatcherId"),
                "pu": "",
                "del": str(item["delivery"]).strip(),
                "puDate": "2026-12-14",
                "delDate": "2026-12-14",
                "status": "scheduled",
                "broker": "",
                "notes": "\n".join(notes),
                "createdBy": "excel_dec14_import",
                "updatedBy": "excel_dec14_import",
            })
        now = iso()
        c.execute(
            "INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) "
            "VALUES('cargosync_schedule_v2','',?,?,?,?) "
            "ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,"
            "version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
            (json.dumps(imported, ensure_ascii=False), version + 1, now, "excel_dec14_import"),
        )
        audit(c, None, "dec14_schedule_import", "workspace", "2026-12-14", {
            "loadsImported": len(imported),
            "withSourceLoadNumbers": sum(1 for item in items if str(item.get("number", "")).strip()),
            "pendingNumbers": sum(1 for item in items if not str(item.get("number", "")).strip()),
            "source": "Reliable Freight Transportation LLC 2025.xlsx / Schedule December 2026",
            "drafts": True,
        })
        print(
            f"CargoSync December 14 schedule import: {len(imported)} draft rows, "
            f"{sum(1 for item in items if str(item.get('number', '')).strip())} source load numbers",
            flush=True,
        )


bootstrap_dec14_schedule_from_env()


# Map services are proxied through CargoSync so browser CORS policies and tracking
# protection do not silently break geocoding or driving-route requests.
_MAP_CACHE: dict[str, tuple[float, Any]] = {}
_MAP_CACHE_TTL = 300.0


def _map_fetch_json(url: str, timeout: float = 8.0) -> Any:
    request = URLRequest(url, headers={
        "Accept": "application/json",
        "User-Agent": "CargoSyncDispatch/1.0 (route planner)",
    })
    with urlopen(request, timeout=timeout) as response:
        if response.status < 200 or response.status >= 300:
            raise ValueError(f"Map provider returned HTTP {response.status}")
        return json.loads(response.read().decode("utf-8"))


def _map_cache_get(key: str) -> Any | None:
    entry = _MAP_CACHE.get(key)
    if not entry:
        return None
    expires, value = entry
    if time.monotonic() >= expires:
        _MAP_CACHE.pop(key, None)
        return None
    return value


def _map_cache_set(key: str, value: Any) -> None:
    _MAP_CACHE[key] = (time.monotonic() + _MAP_CACHE_TTL, value)


_MAP_ASSET_URLS = {
    "leaflet.js": "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js",
    "leaflet.css": "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css",
}
_MAP_IMAGE_ASSETS = {"layers.png", "layers-2x.png", "marker-icon.png", "marker-icon-2x.png", "marker-shadow.png"}


def _load_map_asset(name: str) -> bytes:
    key = "map-asset:" + name
    cached = _map_cache_get(key)
    if cached is not None:
        return cached
    if name in _MAP_ASSET_URLS:
        url = _MAP_ASSET_URLS[name]
    elif name.startswith("image:") and name[6:] in _MAP_IMAGE_ASSETS:
        url = "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/images/" + name[6:]
    else:
        raise HTTPException(status_code=404, detail="Map asset not found")
    try:
        request = URLRequest(url, headers={
            "Accept": "text/css, application/javascript, image/png, image/*;q=0.8",
            "User-Agent": "CargoSyncDispatch/1.0 (map assets)",
        })
        with urlopen(request, timeout=12.0) as response:
            if response.status < 200 or response.status >= 300:
                raise ValueError(f"Map asset returned HTTP {response.status}")
            content = response.read(2_000_001)
            if not content or len(content) > 2_000_000:
                raise ValueError("Map asset size is invalid")
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Could not load interactive map assets") from exc
    _map_cache_set(key, content)
    return content


@app.get("/api/maps/leaflet.js")
def map_leaflet_script(user: sqlite3.Row = Depends(get_current_user)):
    return Response(content=_load_map_asset("leaflet.js"), media_type="application/javascript",
                    headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})


@app.get("/api/maps/leaflet.css")
def map_leaflet_styles(user: sqlite3.Row = Depends(get_current_user)):
    return Response(content=_load_map_asset("leaflet.css"), media_type="text/css",
                    headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})


@app.get("/api/maps/images/{asset_name}")
def map_leaflet_image(asset_name: str, user: sqlite3.Row = Depends(get_current_user)):
    media_type = "image/png"
    if asset_name == "marker-shadow.png":
        media_type = "image/png"
    return Response(content=_load_map_asset("image:" + asset_name), media_type=media_type,
                    headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})


def _normal_place(value: Any) -> str:
    return " ".join("".join(c.lower() if c.isalnum() else " " for c in str(value or "")).split())


def _photon_places(query: str, limit: int = 8) -> list[dict[str, Any]]:
    url = "https://photon.komoot.io/api/?q=" + quote(query) + f"&limit={limit}&lang=en"
    data = _map_fetch_json(url)
    features = data.get("features", []) if isinstance(data, dict) else []
    if not isinstance(features, list):
        return []
    us = [item for item in features if str(item.get("properties", {}).get("country", "")).lower() in {"united states", "usa"}]
    candidates = us or features
    result: list[dict[str, Any]] = []
    for feature in candidates:
        properties = feature.get("properties") or {}
        coordinates = (feature.get("geometry") or {}).get("coordinates") or []
        if len(coordinates) < 2:
            continue
        try:
            lon, lat = float(coordinates[0]), float(coordinates[1])
        except (TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        city = properties.get("city") or properties.get("locality") or properties.get("name") or properties.get("county") or ""
        state = properties.get("state") or ""
        postcode = properties.get("postcode") or ""
        label = ", ".join(dict.fromkeys(str(v).strip() for v in (city, state, postcode) if str(v or "").strip()))
        if not label:
            label = str(properties.get("name") or query)
        if result and any(
            _normal_place(previous["label"]) == _normal_place(label)
            or (abs(previous["lat"] - lat) < 0.0001 and abs(previous["lon"] - lon) < 0.0001)
            for previous in result
        ):
            continue
        result.append({"label": label, "lat": lat, "lon": lon, "name": label})
    return result


def _nominatim_places(query: str, limit: int = 8) -> list[dict[str, Any]]:
    url = ("https://nominatim.openstreetmap.org/search?format=jsonv2&addressdetails=1"
           f"&limit={limit}&countrycodes=us&q={quote(query)}")
    data = _map_fetch_json(url)
    if not isinstance(data, list):
        return []
    result: list[dict[str, Any]] = []
    for item in data:
        try:
            lat, lon = float(item["lat"]), float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        address = item.get("address") or {}
        city = (address.get("city") or address.get("town") or address.get("village")
                or address.get("municipality") or address.get("hamlet")
                or address.get("county") or item.get("name") or "")
        state, postcode = address.get("state") or "", address.get("postcode") or ""
        label = ", ".join(dict.fromkeys(str(v).strip() for v in (city, state, postcode) if str(v or "").strip()))
        if not label:
            label = ", ".join(str(item.get("display_name") or query).split(",")[:3]).strip()
        result.append({"label": label, "lat": lat, "lon": lon, "name": item.get("display_name") or label})
    return result


def _resolve_place(query: str) -> dict[str, Any]:
    cache_key = "geo:" + _normal_place(query)
    cached = _map_cache_get(cache_key)
    if cached:
        return cached
    errors: list[str] = []
    for provider in (_photon_places, _nominatim_places):
        try:
            places = provider(query, 5)
            if places:
                nq = _normal_place(query)
                best = next((p for p in places if nq and nq in _normal_place(p["label"])), places[0])
                _map_cache_set(cache_key, best)
                return best
        except Exception as exc:
            errors.append(str(exc))
    raise HTTPException(status_code=502, detail="Could not find that location. Try a US city with state or a ZIP code.")


@app.get("/api/maps/suggest")
def map_suggestions(q: str, user: sqlite3.Row = Depends(get_current_user)):
    query = " ".join(str(q or "").split())[:160]
    if len(query) < 2:
        return {"results": []}
    cache_key = "suggest:" + _normal_place(query)
    cached = _map_cache_get(cache_key)
    if cached is not None:
        return {"results": cached}
    errors: list[str] = []
    results: list[dict[str, Any]] = []
    for provider in (_photon_places, _nominatim_places):
        try:
            results = provider(query, 8)
            if results:
                break
        except Exception as exc:
            errors.append(str(exc))
    if results:
        _map_cache_set(cache_key, results)
    return {"results": results}


@app.get("/api/maps/geocode")
def map_geocode(q: str, user: sqlite3.Row = Depends(get_current_user)):
    query = " ".join(str(q or "").split())[:200]
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="Enter a city, state or ZIP code")
    try:
        place = _resolve_place(query)
        return {"lat": place["lat"], "lon": place["lon"], "name": place.get("name") or place["label"], "label": place["label"]}
    except HTTPException:
        raise


@app.get("/api/maps/route")
def map_route(
    from_lat: float, from_lon: float, to_lat: float, to_lon: float,
    user: sqlite3.Row = Depends(get_current_user),
):
    values = (from_lat, from_lon, to_lat, to_lon)
    if not all(math.isfinite(value) for value in values):
        raise HTTPException(status_code=400, detail="Invalid map coordinates")
    if not (-90 <= from_lat <= 90 and -90 <= to_lat <= 90 and -180 <= from_lon <= 180 and -180 <= to_lon <= 180):
        raise HTTPException(status_code=400, detail="Map coordinates are out of range")
    cache_key = "route:" + ",".join(f"{value:.5f}" for value in values)
    cached = _map_cache_get(cache_key)
    if cached is not None:
        return cached
    coordinates = f"{from_lon},{from_lat};{to_lon},{to_lat}"
    endpoints = (
        "https://router.project-osrm.org/route/v1/driving/" + coordinates + "?overview=full&geometries=geojson&steps=false",
        "https://routing.openstreetmap.de/routed-car/route/v1/driving/" + coordinates + "?overview=full&geometries=geojson&steps=false",
    )
    for endpoint in endpoints:
        try:
            data = _map_fetch_json(endpoint, timeout=12.0)
            routes = data.get("routes") if isinstance(data, dict) else None
            if data.get("code") != "Ok" or not routes:
                continue
            route = routes[0]
            geometry = route.get("geometry") or {}
            if not geometry.get("coordinates"):
                continue
            distance, duration = float(route["distance"]), float(route["duration"])
            result = {"miles": distance / 1609.344, "minutes": duration / 60.0, "geometry": geometry}
            _map_cache_set(cache_key, result)
            return result
        except Exception:
            continue
    raise HTTPException(status_code=502, detail="Both driving-route services are unavailable. The map pins can still be shown; retry route calculation shortly.")


@app.get("/api/workspace/state")
def get_workspace_state(user: sqlite3.Row = Depends(get_current_user)):
    with db() as c:
        return safe_bootstrap(c, user)


@app.put("/api/workspace/state/{key}")
def put_workspace_state(key: str, body: StateBody, user: sqlite3.Row = Depends(get_current_user)):
    if key not in STATE_KEYS:
        raise HTTPException(status_code=400, detail="Unknown workspace key")
    if key == "cargosync_local_users_v1":
        raise HTTPException(status_code=403, detail="Accounts must be managed through the Admin Panel API")
    if not isinstance(body.value, list):
        raise HTTPException(status_code=400, detail="Workspace state must be a JSON array")
    if len(body.value) > 50000:
        raise HTTPException(status_code=413, detail="Too many records")
    if key == "cargosync_drivers_v1" and user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only administrators can manage the driver roster")
    if key == "cargosync_schedule_v2" and effective_role(user) == "viewer":
        raise HTTPException(status_code=403, detail="Viewer accounts cannot edit Schedule")
    if key == "reefer_dispatch_stage1_loads_v1" and effective_role(user) == "viewer":
        raise HTTPException(status_code=403, detail="Viewer accounts cannot save Route Planner loads")

    with db() as c:
        scope = STATE_KEYS[key]
        owner = user["id"] if scope == "user" else ""
        current, version = read_state(c, key, user["id"])
        expected = body.base_version
        if expected is not None and expected != version:
            raise HTTPException(status_code=409, detail={"message": "Workspace state changed on another device", "current_version": version})
        if key == "cargosync_drivers_v1":
            seen_ids, seen_trucks, seen_names = set(), set(), set()
            users = c.execute("SELECT id,role FROM users").fetchall()
            dispatcher_ids = {u["id"] for u in users if u["role"] == "dispatcher"}
            for d in body.value:
                if not isinstance(d, dict) or not str(d.get("name", "")).strip() or not str(d.get("truck", "")).strip():
                    raise HTTPException(status_code=400, detail="Every driver needs a name and truck number")
                did = str(d.get("id") or uuid.uuid4().hex)
                d["id"] = did
                truck = str(d.get("truck", "")).strip().lower()
                name = str(d.get("name", "")).strip().lower()
                owner_id = d.get("dispatcherId")
                if owner_id and owner_id not in dispatcher_ids:
                    raise HTTPException(status_code=400, detail="Driver is assigned to an invalid dispatcher")
                if did in seen_ids or truck in seen_trucks or name in seen_names:
                    raise HTTPException(status_code=409, detail="Duplicate driver ID, truck number, or driver name")
                seen_ids.add(did); seen_trucks.add(truck); seen_names.add(name)
        if key == "cargosync_schedule_v2":
            drivers, _ = read_state(c, "cargosync_drivers_v1")
            old_by_id = {str(l.get("id")): l for l in current if isinstance(l, dict)}
            new_by_id = {str(l.get("id")): l for l in body.value if isinstance(l, dict)}
            if len(new_by_id) != len(body.value) or any(not l.get("id") for l in body.value if isinstance(l, dict)):
                raise HTTPException(status_code=400, detail="Each load must have a unique ID")
            if effective_role(user) == "pro_viewer" and set(old_by_id) - set(new_by_id):
                raise HTTPException(status_code=403, detail="Pro Viewer accounts can add and edit loads but cannot delete them")
            if user["role"] != "admin":
                # Dispatcher changes are limited to loads assigned to their own drivers; other loads must be preserved unchanged.
                for old_id, old in old_by_id.items():
                    if can_edit_load(user, old, drivers):
                        continue
                    if old_id not in new_by_id or new_by_id[old_id] != old:
                        raise HTTPException(status_code=403, detail="You cannot modify or delete a load assigned to another dispatcher")
                for new_id, new in new_by_id.items():
                    old = old_by_id.get(new_id)
                    if old is None or new != old:
                        if not can_edit_load(user, new, drivers):
                            raise HTTPException(status_code=403, detail="You can only create or edit loads for your assigned drivers")
            for l in body.value:
                if not isinstance(l, dict):
                    raise HTTPException(status_code=400, detail="Invalid load record")
                if len(str(l.get("number", ""))) > 80 or len(str(l.get("pu", ""))) > 300 or len(str(l.get("del", ""))) > 300:
                    raise HTTPException(status_code=400, detail="A load field is too long")
                if l.get("puDate") and l.get("delDate") and str(l["delDate"]) < str(l["puDate"]):
                    raise HTTPException(status_code=400, detail="Delivery cannot be before pickup")
                amounts = l.get("accessorialAmounts", {})
                if amounts is not None and not isinstance(amounts, dict):
                    raise HTTPException(status_code=400, detail="Accessorial amounts must be an object")
                for charge in ("tonu", "detention", "layover", "lumper", "escort"):
                    raw_amount = (amounts or {}).get(charge, 0)
                    try:
                        amount = float(raw_amount or 0)
                    except (TypeError, ValueError):
                        raise HTTPException(status_code=400, detail=f"Invalid {charge.upper()} amount")
                    if not math.isfinite(amount) or amount < 0 or amount > 1_000_000:
                        raise HTTPException(status_code=400, detail=f"{charge.upper()} amount must be between $0 and $1,000,000")
                if l.get("loadedMiles") is not None:
                    try:
                        saved_miles = float(l.get("loadedMiles") or 0)
                    except (TypeError, ValueError):
                        raise HTTPException(status_code=400, detail="Invalid loaded mileage")
                    if not math.isfinite(saved_miles) or saved_miles < 0 or saved_miles > 20_000:
                        raise HTTPException(status_code=400, detail="Loaded mileage must be between 0 and 20,000")
        next_version = version + 1
        now = iso()
        serialized = json.dumps(body.value, ensure_ascii=False, separators=(",", ":"))
        c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES(?,?,?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=excluded.version,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                  (key, owner or "", serialized, next_version, now, user["username"]))
        audit(c, user, "workspace_state_updated", "state", key, {"version": next_version, "items": len(body.value)})
        # Remove documents for loads deliberately removed by an authorized editor.
        if key == "cargosync_schedule_v2":
            for removed_id in set(old_by_id) - set(new_by_id):
                if user["role"] == "admin" or can_edit_load(user, old_by_id[removed_id], drivers):
                    # Remove every document category linked to the deleted load.
                    # This keeps accessorial receipts from becoming orphaned rows.
                    c.execute("DELETE FROM documents WHERE load_id=?", (removed_id,))
                    c.execute("DELETE FROM accessorial_documents WHERE load_id=?", (removed_id,))
        return {"ok": True, "key": key, "version": next_version, "updatedAt": now}


@app.get("/api/finance/summary")
def finance_summary(user: sqlite3.Row = Depends(get_current_user)):
    role = effective_role(user)
    if role not in {"admin", "dispatcher"}:
        raise HTTPException(status_code=403, detail="Finance data is available only to administrators and dispatchers")

    def money_num(value: Any) -> float:
        try:
            number = float(value or 0)
            return number if math.isfinite(number) and number >= 0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    def owner_for(load: dict, assignments: dict) -> Any:
        key = (str(load.get("driver", "")), str(load.get("truck", "")))
        # A current driver-roster assignment wins even when explicitly unassigned.
        return assignments[key] if key in assignments else load.get("dispatcherId")

    mileage_budget = [20]
    mileage_memo: dict[str, float] = {}

    def resolve_loaded_miles(load: dict) -> float:
        direct = money_num(load.get("loadedMiles") or load.get("routeMiles") or load.get("miles"))
        if direct > 0:
            return direct
        pu, delivery = str(load.get("pu") or "").strip(), str(load.get("del") or "").strip()
        if not pu or not delivery:
            return 0.0
        cache_key = _normal_place(pu) + "|" + _normal_place(delivery)
        if cache_key in mileage_memo:
            return mileage_memo[cache_key]
        stored = _map_cache_get("finance-mileage:" + cache_key)
        if stored is not None:
            value = money_num(stored)
            mileage_memo[cache_key] = value
            load["loadedMiles"] = value
            return value
        if mileage_budget[0] <= 0:
            return 0.0
        mileage_budget[0] -= 1
        try:
            origin, destination = _resolve_place(pu), _resolve_place(delivery)
            route = map_route(origin["lat"], origin["lon"], destination["lat"], destination["lon"], user)
            value = money_num(route.get("miles"))
            if value > 0:
                value = round(value, 1)
                _map_cache_set("finance-mileage:" + cache_key, value)
                load["loadedMiles"] = value
                load["loadedMilesPu"] = _normal_place(pu)
                load["loadedMilesDel"] = _normal_place(delivery)
            mileage_memo[cache_key] = value
            return value
        except Exception:
            mileage_memo[cache_key] = 0.0
            return 0.0

    def summarize(load_list: list[dict], percent: float = 0.0) -> dict[str, Any]:
        total_rate = tonu_total = detention_total = layover_total = lumper_total = escort_total = 0.0
        rpm_rate = rpm_miles = 0.0
        missing_miles = load_count = 0
        for load in load_list:
            if not isinstance(load, dict):
                continue
            load_count += 1
            rate = money_num(load.get("rate"))
            total_rate += rate
            amounts = load.get("accessorialAmounts") if isinstance(load.get("accessorialAmounts"), dict) else {}
            tonu = money_num(amounts.get("tonu", load.get("tonuAmount", 0)))
            detention = money_num(amounts.get("detention", load.get("detentionAmount", 0)))
            layover = money_num(amounts.get("layover", load.get("layoverAmount", 0)))
            lumper = money_num(amounts.get("lumper", load.get("lumperAmount", 0)))
            escort = money_num(amounts.get("escort", load.get("escortAmount", 0)))
            tonu_total += tonu
            detention_total += detention
            layover_total += layover
            lumper_total += lumper
            escort_total += escort

            accessorials = {str(value).strip().lower() for value in (load.get("accessorials") or [])}
            is_tonu = "tonu" in accessorials or bool(load.get("tonu"))
            if not is_tonu:
                miles = resolve_loaded_miles(load) if rate > 0 else 0.0
                if miles > 0:
                    rpm_rate += rate
                    rpm_miles += miles
                elif rate > 0:
                    missing_miles += 1

        accessorial_total = tonu_total + detention_total + layover_total + lumper_total + escort_total
        gross = total_rate + accessorial_total
        commission = min(100.0, max(0.0, float(percent or 0)))
        return {
            "loadCount": load_count,
            "freightRevenue": round(total_rate, 2),
            "tonuRevenue": round(tonu_total, 2),
            "detentionRevenue": round(detention_total, 2),
            "layoverRevenue": round(layover_total, 2),
            "lumperRevenue": round(lumper_total, 2),
            "escortRevenue": round(escort_total, 2),
            "accessorialRevenue": round(accessorial_total, 2),
            "totalRevenue": round(gross, 2),
            "commissionPercent": commission,
            "earnings": round(gross * commission / 100.0, 2),
            "rpmRevenue": round(rpm_rate, 2),
            "rpmMiles": round(rpm_miles, 1),
            "rpm": round(rpm_rate / rpm_miles, 2) if rpm_miles > 0 else None,
            "loadsWithoutMiles": missing_miles,
        }

    with db() as c:
        loads, _ = read_state(c, "cargosync_schedule_v2")
        drivers, _ = read_state(c, "cargosync_drivers_v1")
        commissions = {
            row["dispatcher_id"]: float(row["commission_percent"] or 0)
            for row in c.execute("SELECT dispatcher_id, commission_percent FROM finance_commissions").fetchall()
        }
        if role == "dispatcher":
            assignments = {
                (str(driver.get("name", "")), str(driver.get("truck", ""))): driver.get("dispatcherId")
                for driver in drivers if isinstance(driver, dict)
            }
            own_loads = []
            for load in loads:
                if not isinstance(load, dict):
                    continue
                owner_id = owner_for(load, assignments)
                if owner_id == user["id"]:
                    own_loads.append(load)
            own_commission = commissions.get(user["id"], 0.0)
            return {
                "scope": "dispatcher",
                "dispatcher": {
                    "id": user["id"],
                    "name": user["name"],
                    **summarize(own_loads, own_commission),
                },
            }

        users = c.execute(
            "SELECT id, name, username FROM users WHERE role='dispatcher' AND active=1 ORDER BY CASE lower(username) WHEN 'ivan' THEN 0 WHEN 'max' THEN 1 WHEN 'alex' THEN 2 WHEN 'robert' THEN 3 WHEN 'andy' THEN 4 ELSE 99 END, name COLLATE NOCASE"
        ).fetchall()
        assignment_map = {
            (str(driver.get("name", "")), str(driver.get("truck", ""))): driver.get("dispatcherId")
            for driver in drivers if isinstance(driver, dict)
        }
        by_dispatcher = {row["id"]: [] for row in users}
        for load in loads:
            if not isinstance(load, dict):
                continue
            dispatcher_id = owner_for(load, assignment_map)
            if dispatcher_id in by_dispatcher:
                by_dispatcher[dispatcher_id].append(load)
        dispatchers = []
        for row in users:
            percent = commissions.get(row["id"], 0.0)
            dispatchers.append({
                "id": row["id"],
                "name": row["name"],
                "username": row["username"],
                **summarize(by_dispatcher[row["id"]], percent),
            })
        company = summarize([load for load in loads if isinstance(load, dict)], 0.0)
        company["commissionPayouts"] = round(sum(item["earnings"] for item in dispatchers), 2)
        company["unassignedLoads"] = sum(
            1 for load in loads if isinstance(load, dict)
            and owner_for(load, assignment_map) not in by_dispatcher
        )
        return {"scope": "company", "company": company, "dispatchers": dispatchers}


@app.get("/api/finance/commissions")
def list_finance_commissions(user: sqlite3.Row = Depends(admin_user)):
    with db() as c:
        dispatchers = c.execute(
            "SELECT id, name, username FROM users WHERE role='dispatcher' AND active=1 ORDER BY CASE lower(username) WHEN 'ivan' THEN 0 WHEN 'max' THEN 1 WHEN 'alex' THEN 2 WHEN 'robert' THEN 3 WHEN 'andy' THEN 4 ELSE 99 END, name COLLATE NOCASE"
        ).fetchall()
        values = {
            row["dispatcher_id"]: float(row["commission_percent"] or 0)
            for row in c.execute("SELECT dispatcher_id, commission_percent FROM finance_commissions").fetchall()
        }
    return {
        "dispatchers": [
            {"id": row["id"], "name": row["name"], "username": row["username"],
             "commissionPercent": values.get(row["id"], 0.0)}
            for row in dispatchers
        ]
    }


@app.put("/api/finance/commissions/{dispatcher_id}")
def update_dispatcher_commission(dispatcher_id: str, body: CommissionBody, user: sqlite3.Row = Depends(admin_user)):
    with db() as c:
        target = c.execute(
            "SELECT id FROM users WHERE id=? AND role='dispatcher' AND active=1", (dispatcher_id,)
        ).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Active dispatcher account not found")
        now = iso()
        c.execute(
            "INSERT INTO finance_commissions(dispatcher_id,commission_percent,updated_at,updated_by) VALUES(?,?,?,?) "
            "ON CONFLICT(dispatcher_id) DO UPDATE SET commission_percent=excluded.commission_percent,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
            (dispatcher_id, float(body.percent), now, user["username"]),
        )
        audit(c, user, "finance_commission_updated", "dispatcher", dispatcher_id, {"percent": float(body.percent)})
    return {"ok": True, "dispatcherId": dispatcher_id, "percent": float(body.percent), "updatedAt": now}


@app.get("/api/drivers")
def api_drivers(user: sqlite3.Row = Depends(get_current_user)):
    with db() as c:
        drivers, _ = read_state(c, "cargosync_drivers_v1")
        return {"drivers": drivers}


@app.post("/api/drivers")
def create_driver(body: DriverBody, user: sqlite3.Row = Depends(admin_user)):
    with db() as c:
        drivers, ver = read_state(c, "cargosync_drivers_v1")
        users = c.execute("SELECT id,role FROM users").fetchall()
        if not any(u["id"] == body.dispatcherId and u["role"] == "dispatcher" for u in users):
            raise HTTPException(status_code=400, detail="Choose a valid dispatcher account")
        if any(str(d.get("truck", "")).lower() == body.truck.strip().lower() for d in drivers):
            raise HTTPException(status_code=409, detail="That truck number already exists")
        if any(str(d.get("name", "")).lower() == body.name.strip().lower() for d in drivers):
            raise HTTPException(status_code=409, detail="A driver with that name already exists")
        driver = {"id": "driver-" + uuid.uuid4().hex, "name": body.name.strip(), "truck": body.truck.strip(), "status": body.status.strip() or "Available", "dispatcherId": body.dispatcherId, "phone": body.phone.strip(), "trailerNumber": body.trailerNumber.strip(), "notes": body.notes.strip(), "createdAt": iso()}
        drivers.append(driver)
        now = iso()
        c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES('cargosync_drivers_v1','',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                  (json.dumps(drivers, ensure_ascii=False), ver + 1, now, user["username"]))
        audit(c, user, "driver_created", "driver", driver["id"], {"truck": driver["truck"], "dispatcherId": driver["dispatcherId"]})
        return {"driver": driver, "version": ver + 1}


@app.patch("/api/drivers/{driver_id}")
def patch_driver(driver_id: str, body: DriverPatch, user: sqlite3.Row = Depends(admin_user)):
    with db() as c:
        drivers, ver = read_state(c, "cargosync_drivers_v1")
        target = next((d for d in drivers if d.get("id") == driver_id), None)
        if not target:
            raise HTTPException(status_code=404, detail="Driver not found")
        old_name = str(target.get("name", ""))
        old_truck = str(target.get("truck", ""))
        assigned_changed = "dispatcherId" in body.model_fields_set
        truck_changed = body.truck is not None and body.truck.strip() != old_truck
        if assigned_changed:
            if body.dispatcherId and not c.execute("SELECT 1 FROM users WHERE id=? AND role='dispatcher' AND active=1", (body.dispatcherId,)).fetchone():
                raise HTTPException(status_code=400, detail="Choose a valid active dispatcher account")
            target["dispatcherId"] = body.dispatcherId or None
        if body.truck is not None:
            new_truck = body.truck.strip()
            if not new_truck:
                raise HTTPException(status_code=400, detail="Truck number cannot be empty")
            if any(d.get("id") != driver_id and str(d.get("truck", "")).strip().lower() == new_truck.lower() for d in drivers):
                raise HTTPException(status_code=409, detail="That truck number already exists")
            target["truck"] = new_truck
        if body.phone is not None:
            target["phone"] = body.phone.strip()
        if body.trailerNumber is not None:
            target["trailerNumber"] = body.trailerNumber.strip()
        if body.notes is not None:
            target["notes"] = body.notes.strip()
        if body.status is not None:
            target["status"] = body.status.strip() or "Available"
        now = iso()
        c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES('cargosync_drivers_v1','',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                  (json.dumps(drivers, ensure_ascii=False), ver + 1, now, user["username"]))
        if assigned_changed or truck_changed:
            loads, lver = read_state(c, "cargosync_schedule_v2")
            changed_loads = False
            for load in loads:
                if str(load.get("driver", "")) == old_name and str(load.get("truck", "")) == old_truck:
                    if truck_changed and load.get("truck") != target.get("truck"):
                        load["truck"] = target.get("truck")
                        changed_loads = True
                    if assigned_changed and load.get("dispatcherId") != target.get("dispatcherId"):
                        load["dispatcherId"] = target.get("dispatcherId")
                        changed_loads = True
                    if changed_loads:
                        load["updatedBy"] = user["username"]
                        load["updatedAt"] = now
            if changed_loads:
                c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES('cargosync_schedule_v2','',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                          (json.dumps(loads, ensure_ascii=False), lver + 1, now, user["username"]))
        audit(c, user, "driver_updated", "driver", driver_id, {"dispatcherId": target.get("dispatcherId"), "assignmentChanged": assigned_changed, "truckChanged": truck_changed, "phoneUpdated": body.phone is not None, "trailerNumberUpdated": body.trailerNumber is not None, "notesUpdated": body.notes is not None})
        return {"driver": target, "version": ver + 1}


@app.delete("/api/drivers/{driver_id}")
def delete_driver(driver_id: str, user: sqlite3.Row = Depends(admin_user)):
    with db() as c:
        drivers, ver = read_state(c, "cargosync_drivers_v1")
        target = next((d for d in drivers if d.get("id") == driver_id), None)
        if not target:
            raise HTTPException(status_code=404, detail="Driver not found")
        loads, _ = read_state(c, "cargosync_schedule_v2")
        if any(l.get("driver") == target.get("name") and str(l.get("truck", "")) == str(target.get("truck", "")) for l in loads):
            raise HTTPException(status_code=409, detail="This driver has scheduled loads. Reassign or remove those loads first.")
        drivers = [d for d in drivers if d.get("id") != driver_id]
        c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES('cargosync_drivers_v1','',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                  (json.dumps(drivers, ensure_ascii=False), ver + 1, iso(), user["username"]))
        audit(c, user, "driver_deleted", "driver", driver_id)
    return {"ok": True}


def find_load_and_authorize(c: sqlite3.Connection, user: sqlite3.Row, load_id: str, require_edit: bool = False) -> dict:
    loads, _ = read_state(c, "cargosync_schedule_v2")
    load = next((l for l in loads if str(l.get("id")) == load_id), None)
    if not load:
        raise HTTPException(status_code=404, detail="Load not found")
    drivers, _ = read_state(c, "cargosync_drivers_v1")
    if require_edit and not can_edit_load(user, load, drivers):
        raise HTTPException(status_code=403, detail="You do not have permission to edit this load")
    return load


def detect_document(ext: str, content: bytes, declared_type: str) -> str:
    if ext not in ALLOWED_DOCUMENTS:
        raise HTTPException(status_code=415, detail="Only PDF, PNG, JPG and WEBP documents are allowed")
    detected = None
    if content.startswith(b"%PDF-"):
        detected = "application/pdf"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = "image/png"
    elif content.startswith(b"\xff\xd8\xff"):
        detected = "image/jpeg"
    elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        detected = "image/webp"
    if not detected or detected not in ALLOWED_DOCUMENTS[ext]:
        raise HTTPException(status_code=415, detail="File type does not match its extension or is not a valid PDF/image")
    return detected


@app.put("/api/loads/{load_id}/documents/{doc_type}")
async def upload_document(load_id: str, doc_type: Literal["rate", "pod", "detention", "tonu", "layover", "pallet_exchange", "washout", "lumper", "escort"], request: Request,
                          file: UploadFile = File(...), user: sqlite3.Row = Depends(get_current_user)):
    # Rate confirmation and POD remain in the original table for compatibility.
    # Accessorial receipts use their own table so existing database constraints stay untouched.
    table = "accessorial_documents" if doc_type in ACCESSORIAL_DOC_TYPES else "documents"
    with db() as c:
        find_load_and_authorize(c, user, load_id, require_edit=True)
        ext = Path(file.filename or "document").suffix.lower()
        content = await file.read(MAX_DOCUMENT_BYTES + 1)
        if not content:
            raise HTTPException(status_code=400, detail="Empty file")
        if len(content) > MAX_DOCUMENT_BYTES:
            raise HTTPException(status_code=413, detail="File exceeds 15 MB limit")
        content_type = detect_document(ext, content, file.content_type or "")
        stored = uuid.uuid4().hex + ext
        c.execute(f"INSERT INTO {table}(id,load_id,doc_type,original_name,stored_name,content_type,size_bytes,file_bytes,uploaded_by,uploaded_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(load_id,doc_type) DO UPDATE SET id=excluded.id,original_name=excluded.original_name,stored_name=excluded.stored_name,content_type=excluded.content_type,size_bytes=excluded.size_bytes,file_bytes=excluded.file_bytes,uploaded_by=excluded.uploaded_by,uploaded_at=excluded.uploaded_at",
                  (uuid.uuid4().hex, load_id, doc_type, Path(file.filename or f"{doc_type}{ext}").name[:255], stored, content_type, len(content), content, user["username"], iso()))
        audit(c, user, "document_uploaded", "load", load_id, {"type": doc_type, "size": len(content)})
    return {"ok": True, "type": doc_type, "name": Path(file.filename or "document").name, "size": len(content)}


@app.get("/api/loads/{load_id}/documents/{doc_type}")
def download_document(load_id: str, doc_type: Literal["rate", "pod", "detention", "tonu", "layover", "pallet_exchange", "washout", "lumper", "escort"], user: sqlite3.Row = Depends(get_current_user)):
    table = "accessorial_documents" if doc_type in ACCESSORIAL_DOC_TYPES else "documents"
    with db() as c:
        # Dispatchers may only retrieve documents for loads assigned to them.
        # Admins and Pro Viewers retain workspace-wide read access.
        find_load_and_authorize(c, user, load_id, require_edit=True)
        row = c.execute(f"SELECT * FROM {table} WHERE load_id=? AND doc_type=?", (load_id, doc_type)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Document not found")
        filename = row["original_name"]
        content = row["file_bytes"] if "file_bytes" in row.keys() else None
        # Compatibility with pre-DB document records from an older local deployment.
        if content is None:
            path = UPLOAD_DIR / row["stored_name"]
            if not path.exists():
                raise HTTPException(status_code=404, detail="Document file is missing")
            content = path.read_bytes()
        disposition = "inline; filename*=UTF-8''" + quote(filename)
        return Response(content=content, media_type=row["content_type"], headers={"Cache-Control": "private, no-store", "Content-Disposition": disposition, "X-File-Name": quote(filename)})


@app.delete("/api/loads/{load_id}/documents/{doc_type}")
def delete_document(load_id: str, doc_type: Literal["rate", "pod", "detention", "tonu", "layover", "pallet_exchange", "washout", "lumper", "escort"], user: sqlite3.Row = Depends(get_current_user)):
    table = "accessorial_documents" if doc_type in ACCESSORIAL_DOC_TYPES else "documents"
    with db() as c:
        find_load_and_authorize(c, user, load_id, require_edit=True)
        row = c.execute(f"SELECT * FROM {table} WHERE load_id=? AND doc_type=?", (load_id, doc_type)).fetchone()
        if row:
            try: (UPLOAD_DIR / row["stored_name"]).unlink(missing_ok=True)
            except OSError: pass
            c.execute(f"DELETE FROM {table} WHERE load_id=? AND doc_type=?", (load_id, doc_type))
            audit(c, user, "document_deleted", "load", load_id, {"type": doc_type})
    return {"ok": True}


@app.post("/api/admin/import")
def import_legacy(body: ImportBody, user: sqlite3.Row = Depends(admin_user)):
    if body.format != "CargoSync-local-backup-v1":
        raise HTTPException(status_code=400, detail="Unsupported backup format")
    if len(body.drivers) > 5000 or len(body.scheduleLoads) > 50000:
        raise HTTPException(status_code=413, detail="Backup is too large")
    with db() as c:
        existing_users = [dict(r) for r in c.execute("SELECT id,name,username,role FROM users").fetchall()]
        by_username = {u["username"].lower(): u for u in existing_users}
        old_user_to_new = {}
        for old in body.users:
            if old.get("username") and old["username"].lower() in by_username:
                old_user_to_new[str(old.get("id"))] = by_username[old["username"].lower()]["id"]
        drivers = []
        trucks, names = set(), set()
        for d in body.drivers:
            truck, name = str(d.get("truck", "")).strip(), str(d.get("name", "")).strip()
            if not name or not truck: continue
            owner = old_user_to_new.get(str(d.get("dispatcherId") or ""))
            if owner and not any(u["id"] == owner and u["role"] == "dispatcher" for u in existing_users): owner = None
            if truck.lower() in trucks or name.lower() in names: continue
            trucks.add(truck.lower()); names.add(name.lower())
            drivers.append({**d, "id": "driver-" + uuid.uuid4().hex, "name": name, "truck": truck, "dispatcherId": owner})
        name_to_driver = {(d["name"], str(d["truck"])): d for d in drivers}
        loads = []
        for l in body.scheduleLoads:
            if not isinstance(l, dict) or not l.get("id"): continue
            new = dict(l)
            match = name_to_driver.get((str(l.get("driver", "")), str(l.get("truck", ""))))
            new["dispatcherId"] = match["dispatcherId"] if match else None
            new["createdBy"] = new.get("createdBy") or user["username"]
            new["updatedBy"] = user["username"]
            loads.append(new)
        now = iso()
        for key, value in (("cargosync_drivers_v1", drivers), ("cargosync_schedule_v2", loads)):
            _, oldver = read_state(c, key)
            c.execute("INSERT INTO workspace_state(state_key,user_id,value_json,version,updated_at,updated_by) VALUES(?,'',?,?,?,?) ON CONFLICT(state_key,user_id) DO UPDATE SET value_json=excluded.value_json,version=workspace_state.version+1,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                      (key, json.dumps(value, ensure_ascii=False), oldver + 1, now, user["username"]))
        audit(c, user, "legacy_import", "workspace", "team", {"drivers": len(drivers), "loads": len(loads)})
    return {"ok": True, "driversImported": len(drivers), "loadsImported": len(loads)}


@app.get("/api/admin/audit")
def get_audit(limit: int = 100, user: sqlite3.Row = Depends(admin_user)):
    limit = max(1, min(limit, 500))
    with db() as c:
        rows = c.execute("SELECT at,username,action,target_type,target_id,detail_json FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return {"events": [{**dict(r), "detail": json.loads(r["detail_json"] or "{}")} for r in rows]}


def create_admin_user(name: str, username: str, password: str) -> str:
    username = username.strip().lower()
    if len(password) < 8:
        raise ValueError("Admin password must be at least 8 characters")
    import re
    if not re.fullmatch(r"[a-z0-9._]{3,32}", username):
        raise ValueError("Username must be 3–32 letters, numbers, dots or underscores")
    with db() as c:
        if c.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone():
            raise ValueError("That username already exists")
        user_id = "user-" + uuid.uuid4().hex
        c.execute("INSERT INTO users(id,name,username,password_hash,role,active,must_change_password,created_at,created_by,password_changed_at) VALUES(?,?,?,?, 'admin',1,0,?,'setup',?)",
                  (user_id, name.strip() or "Workspace Admin", username, password_hasher.hash(password), iso(), iso()))
        return user_id


def bootstrap_admin_from_env() -> None:
    """Create the first admin from secret environment variables, once only."""
    name = os.getenv("CARGOSYNC_BOOTSTRAP_ADMIN_NAME", "Workspace Admin").strip() or "Workspace Admin"
    username = os.getenv("CARGOSYNC_BOOTSTRAP_ADMIN_USERNAME", "").strip().lower()
    password = os.getenv("CARGOSYNC_BOOTSTRAP_ADMIN_PASSWORD", "")
    if not username or not password:
        return
    if len(password) < 16:
        raise RuntimeError("CARGOSYNC_BOOTSTRAP_ADMIN_PASSWORD must be at least 16 characters")
    import re
    if not re.fullmatch(r"[a-z0-9._]{3,32}", username):
        raise RuntimeError("CARGOSYNC_BOOTSTRAP_ADMIN_USERNAME must be 3–32 letters, numbers, dots or underscores")
    with db() as c:
        if c.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone():
            return
        user_id = "user-" + uuid.uuid4().hex
        now = iso()
        c.execute("INSERT INTO users(id,name,username,password_hash,role,active,must_change_password,created_at,created_by,password_changed_at) VALUES(?,?,?,?, 'admin',1,1,?,'bootstrap',?)",
                  (user_id, name, username, password_hasher.hash(password), now, now))
        audit(c, None, "bootstrap_admin_created", "user", user_id, {"username": username})


bootstrap_admin_from_env()


def bootstrap_additional_admin_from_env() -> None:
    """Create one explicitly configured additional admin account, once only."""
    name = os.getenv("CARGOSYNC_BOOTSTRAP_EXTRA_ADMIN_NAME", "Stas").strip() or "Stas"
    username = os.getenv("CARGOSYNC_BOOTSTRAP_EXTRA_ADMIN_USERNAME", "").strip().lower()
    password = os.getenv("CARGOSYNC_BOOTSTRAP_EXTRA_ADMIN_PASSWORD", "")
    if not username:
        return
    import re
    if not re.fullmatch(r"[a-z0-9._]{3,32}", username):
        raise RuntimeError("CARGOSYNC_BOOTSTRAP_EXTRA_ADMIN_USERNAME must be 3–32 letters, numbers, dots or underscores")
    with db() as c:
        if c.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone():
            return
        if not password:
            return
        if len(password) < 12:
            raise RuntimeError("CARGOSYNC_BOOTSTRAP_EXTRA_ADMIN_PASSWORD must be at least 12 characters")
        user_id = "user-" + uuid.uuid4().hex
        now = iso()
        c.execute("INSERT INTO users(id,name,username,password_hash,role,active,must_change_password,created_at,created_by,password_changed_at) VALUES(?,?,?,?, 'admin',1,1,?,'bootstrap',?)",
                  (user_id, name, username, password_hasher.hash(password), now, now))
        audit(c, None, "bootstrap_admin_created", "user", user_id, {"username": username})


bootstrap_additional_admin_from_env()
log_storage_diagnostics()  # final counts, after roster and admin bootstraps


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)