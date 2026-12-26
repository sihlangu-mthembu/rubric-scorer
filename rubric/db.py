"""SQLite database: connection per request, schema, and command-line helpers."""

import csv
import os
import pathlib
import sqlite3
import threading

import click
from flask import current_app, g
from werkzeug.security import generate_password_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    labels TEXT NOT NULL,                -- comma-separated rubric labels
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    prompt TEXT NOT NULL,
    response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    label TEXT NOT NULL,
    quality INTEGER NOT NULL CHECK (quality BETWEEN 1 AND 5),
    rationale TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (item_id, user_id)            -- one score per reviewer per item
);
CREATE TABLE IF NOT EXISTS adjudications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER UNIQUE NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    final_label TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    adjudicated_by INTEGER NOT NULL REFERENCES users(id),
    adjudicated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_items_batch_id ON items(batch_id, id);
CREATE INDEX IF NOT EXISTS idx_scores_item_id ON scores(item_id);
CREATE INDEX IF NOT EXISTS idx_scores_user_item ON scores(user_id, item_id);
CREATE INDEX IF NOT EXISTS idx_adjudications_item_id ON adjudications(item_id);
"""

_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: dict[str, tuple[int, int, int]] = {}


def _ensure_schema(conn: sqlite3.Connection, db_path: str) -> None:
    """Initialise tables and indexes once per database file instead of on every request."""
    if db_path == ":memory:":
        conn.executescript(SCHEMA)
        return

    abs_path = os.path.abspath(db_path)
    st = os.stat(abs_path)
    file_id = (st.st_dev, st.st_ino, st.st_ctime_ns)
    if st.st_size > 0 and _INITIALIZED_DBS.get(abs_path) == file_id:
        return

    with _INIT_LOCK:
        st2 = os.stat(abs_path)
        file_id2 = (st2.st_dev, st2.st_ino, st2.st_ctime_ns)
        if st2.st_size > 0 and _INITIALIZED_DBS.get(abs_path) == file_id2:
            return
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        st3 = os.stat(abs_path)
        _INITIALIZED_DBS[abs_path] = (st3.st_dev, st3.st_ino, st3.st_ctime_ns)


class _ConnectionPool:
    """One persistent SQLite connection per worker thread, closed cleanly on pool shutdown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: dict[tuple[int, str], sqlite3.Connection] = {}

    def get(self, db_path: str) -> sqlite3.Connection:
        tid = threading.get_ident()
        key = (tid, db_path)
        conn = self._conns.get(key)
        if conn is not None:
            return conn
        conn = sqlite3.connect(db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if db_path != ":memory:":
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA temp_store = MEMORY")
        _ensure_schema(conn, db_path)
        with self._lock:
            self._conns[key] = conn
        return conn

    def close_all(self) -> None:
        with self._lock:
            conns = list(self._conns.values())
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __del__(self) -> None:
        self.close_all()


def get_db() -> sqlite3.Connection:
    """Thread-pooled SQLite connection bound to the current app and request context."""
    if "db" not in g:
        db_path = str(current_app.config["DATABASE"])
        pool: _ConnectionPool | None = current_app.extensions.get("rubric_db_pool")
        if pool is not None:
            g.db = pool.get(db_path)
            g._db_pooled = True
        else:
            conn = sqlite3.connect(db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            _ensure_schema(conn, db_path)
            g.db = conn
            g._db_pooled = False
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    pooled = g.pop("_db_pooled", False)
    if db is not None:
        if pooled:
            if db.in_transaction:
                db.rollback()
        else:
            db.close()


def close_db_pool(app=None) -> None:
    """Close all thread-local pooled connections for an app (useful before unlinking DB files)."""
    target = app if app is not None else current_app
    pool: _ConnectionPool | None = target.extensions.get("rubric_db_pool")
    if pool is not None:
        pool.close_all()


def create_batch(name: str, labels: list[str], rows: list[dict], user_id: int) -> int:
    db = get_db()
    cur = db.execute("INSERT INTO batches (name, labels, created_by) VALUES (?, ?, ?)",
                     (name, ",".join(labels), user_id))
    batch_id = cur.lastrowid
    db.executemany("INSERT INTO items (batch_id, prompt, response) VALUES (?, ?, ?)",
                   [(batch_id, r["prompt"], r["response"]) for r in rows])
    db.commit()
    return batch_id


DEMO_CSV = pathlib.Path(__file__).parent / "demo_items.csv"
DEMO_LABELS = ["helpful", "unhelpful", "hallucination", "unsafe"]


@click.command("seed-demo")
@click.option("--admin", default="admin", help="Admin username to create")
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
def seed_demo(admin: str, password: str) -> None:
    """Create an admin account and a demo batch of AI responses to score."""
    db = get_db()
    existing = db.execute("SELECT id FROM users WHERE username = ?", (admin,)).fetchone()
    if existing:
        user_id = existing["id"]
    else:
        user_id = db.execute("INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, 1)",
                             (admin, generate_password_hash(password))).lastrowid
        db.commit()
    with DEMO_CSV.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    batch_id = create_batch("Demo: general knowledge answers", DEMO_LABELS, rows, user_id)
    click.echo(f"Created admin '{admin}' and demo batch {batch_id} with {len(rows)} items.")


def bootstrap(app) -> None:
    """On start-up, create the admin from ADMIN_PASSWORD and, if SEED_DEMO is set, a demo batch.

    Used on hosts without persistent storage, where the database starts empty after every restart.
    """
    password = app.config.get("ADMIN_PASSWORD")
    if not password:
        return
    with app.app_context():
        db = get_db()
        username = app.config.get("ADMIN_USERNAME", "admin")
        admin = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if admin is None:
            try:
                user_id = db.execute("INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, 1)",
                                     (username, generate_password_hash(password))).lastrowid
                db.commit()
            except sqlite3.IntegrityError:          # another worker created it at the same moment
                user_id = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()["id"]
        else:
            user_id = admin["id"]
        has_batches = db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] > 0
        if app.config.get("SEED_DEMO") and not has_batches:
            with DEMO_CSV.open(newline="", encoding="utf-8") as f:
                create_batch("Demo: general knowledge answers", DEMO_LABELS, list(csv.DictReader(f)), user_id)


def init_app(app) -> None:
    app.extensions["rubric_db_pool"] = _ConnectionPool()
    app.teardown_appcontext(close_db)
    app.cli.add_command(seed_demo)
    bootstrap(app)
