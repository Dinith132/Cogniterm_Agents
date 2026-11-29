#!/usr/bin/env python3
"""
SQLite database layer for Cogniterm.

Design decisions:
- Pure sqlite3, no ORM.
- DB file lives at <repo_root>/data/cogniterm.db — created automatically.
- Every public function opens (and closes) its own connection so the module
  is safe to call from any thread (asyncio.to_thread workers included).
- row_factory = sqlite3.Row gives dict-like access to rows.

Security note (TODO before public hosting):
- API keys are stored in plaintext here.  Before any network exposure,
  encrypt them at rest using `cryptography.fernet` with a key stored in
  the OS keychain (e.g. via `keyring`).  Never log full key values.
"""

import sqlite3
import pathlib
import logging

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

_DB_DIR = pathlib.Path(__file__).parent.parent / "data"
_DB_PATH = _DB_DIR / "cogniterm.db"


def _db_path() -> pathlib.Path:
    """Return the resolved DB path, creating the data/ directory if needed."""
    _DB_DIR.mkdir(parents=True, exist_ok=True)
    return _DB_PATH


# ---------------------------------------------------------------------------
# Connection factory
# ---------------------------------------------------------------------------

def get_connection() -> sqlite3.Connection:
    """
    Open and return a new SQLite connection.

    Callers are responsible for closing it.  Using it as a context manager
    (``with conn:``) auto-commits on success and rolls back on exception but
    does NOT close the connection — call conn.close() when done.

    Use one connection per operation / thread; do not share across threads.
    """
    conn = sqlite3.connect(str(_db_path()), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # Enable WAL mode for better concurrent read performance.
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


# ---------------------------------------------------------------------------
# Schema creation & seeding
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider    TEXT    NOT NULL,   -- 'gemini'|'openai'|'anthropic'|'grok'|'openrouter'|'llamacpp'
    label       TEXT    NOT NULL,
    api_key     TEXT    NOT NULL,   -- stored plaintext; NEVER returned unmasked over the API
    model       TEXT    NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 10,  -- lower number = tried first
    enabled     INTEGER NOT NULL DEFAULT 1,   -- 1=enabled, 0=disabled
    fail_count  INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_SEED_SETTINGS = [
    ("auto_approve", "true"),
]


def init_db() -> None:
    """
    Create tables if they do not exist and seed default settings.
    Safe to call multiple times (idempotent).
    Called once at FastAPI startup via lifespan.
    """
    conn = get_connection()
    try:
        with conn:
            conn.executescript(_SCHEMA)
            for key, value in _SEED_SETTINGS:
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
        logger.info("DB initialised at %s", _db_path())
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str | None = None) -> str | None:
    """Return a single setting value, or *default* if not found."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default
    finally:
        conn.close()


def set_setting(key: str, value: str) -> None:
    """Upsert a setting value."""
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                "  ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
    finally:
        conn.close()


def get_all_settings() -> dict[str, str]:
    """Return all settings as a plain dict."""
    conn = get_connection()
    try:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# API-key helpers
# ---------------------------------------------------------------------------

def get_all_keys() -> list[sqlite3.Row]:
    """Return all api_keys rows ordered by priority ASC."""
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT * FROM api_keys ORDER BY priority ASC, id ASC"
        ).fetchall()
    finally:
        conn.close()


def get_enabled_keys() -> list[sqlite3.Row]:
    """Return enabled api_keys rows ordered by priority ASC, id ASC."""
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT * FROM api_keys WHERE enabled = 1 ORDER BY priority ASC, id ASC"
        ).fetchall()
    finally:
        conn.close()


def get_key_by_id(key_id: int) -> sqlite3.Row | None:
    """Return a single api_key row or None."""
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT * FROM api_keys WHERE id = ?", (key_id,)
        ).fetchone()
    finally:
        conn.close()


def insert_key(
    provider: str,
    label: str,
    api_key: str,
    model: str,
    priority: int = 10,
) -> int:
    """Insert a new api_key row and return its new id."""
    conn = get_connection()
    try:
        with conn:
            cur = conn.execute(
                """INSERT INTO api_keys (provider, label, api_key, model, priority)
                   VALUES (?, ?, ?, ?, ?)""",
                (provider, label, api_key, model, priority),
            )
            return cur.lastrowid  # type: ignore[return-value]
    finally:
        conn.close()


def update_key(key_id: int, fields: dict) -> bool:
    """
    Update arbitrary fields on an api_key row.
    *fields* is a dict of column → value.  Returns True if a row was updated.
    Allowed columns: enabled, priority, label, model, api_key, fail_count, last_error.
    """
    allowed = {"enabled", "priority", "label", "model", "api_key", "fail_count", "last_error"}
    safe = {k: v for k, v in fields.items() if k in allowed}
    if not safe:
        return False
    set_clause = ", ".join(f"{k} = ?" for k in safe)
    values = list(safe.values()) + [key_id]
    conn = get_connection()
    try:
        with conn:
            cur = conn.execute(
                f"UPDATE api_keys SET {set_clause} WHERE id = ?", values
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def reorder_keys(ids: list[int]) -> None:
    """Set priority to list position, starting at 1. ids must be every saved key, once."""
    conn = get_connection()
    try:
        with conn:
            existing = {row["id"] for row in conn.execute("SELECT id FROM api_keys")}
            if set(ids) != existing or len(ids) != len(existing):
                raise ValueError("Order must include each saved key once")
            for index, key_id in enumerate(ids, start=1):
                conn.execute(
                    "UPDATE api_keys SET priority = ? WHERE id = ?",
                    (index, key_id),
                )
    finally:
        conn.close()


def delete_key(key_id: int) -> bool:
    """Delete an api_key row.  Returns True if a row was deleted."""
    conn = get_connection()
    try:
        with conn:
            cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
            return cur.rowcount > 0
    finally:
        conn.close()


def record_key_failure(key_id: int, error: str) -> None:
    """Increment fail_count and store the last error message."""
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                """UPDATE api_keys
                   SET fail_count = fail_count + 1,
                       last_error  = ?
                   WHERE id = ?""",
                (error[:500], key_id),  # cap error length
            )
    finally:
        conn.close()


def reset_key_failures(key_id: int) -> None:
    """Clear fail_count and last_error on success or successful test."""
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                "UPDATE api_keys SET fail_count = 0, last_error = NULL WHERE id = ?",
                (key_id,),
            )
    finally:
        conn.close()
