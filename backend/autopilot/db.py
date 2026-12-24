"""SQLite persistence. One connection per thread; writes use BEGIN IMMEDIATE so
state changes and the jobs they enqueue commit atomically (no lost-job window)."""
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = Path(__file__).parent / "migrations"


class Database:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA secure_delete=ON")
            self._local.conn = c
        return c

    @contextmanager
    def tx(self):
        c = self.conn
        if c.in_transaction:          # nested use joins the outer transaction
            yield c
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def one(self, sql, *args):
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    def scalar(self, sql, *args):
        row = self.one(sql, *args)
        return row[0] if row else None

    def migrate(self) -> list[str]:
        c = self.conn
        c.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, at REAL NOT NULL)")
        applied = []
        for f in sorted(MIGRATIONS.glob("*.sql")):
            with self.tx():
                if c.execute("SELECT 1 FROM schema_migrations WHERE name=?", (f.name,)).fetchone():
                    continue
                statement = ""
                for line in f.read_text().splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        c.execute(statement)
                        statement = ""
                c.execute("INSERT INTO schema_migrations VALUES (?,?)", (f.name, time.time()))
                applied.append(f.name)
        return applied


def new_id() -> str:
    return uuid.uuid4().hex


def audit(conn, tenant_id, action, *, campaign_id=None, lead_id=None, actor="system", detail=None, at=None):
    """Append-only activity/audit record. Never pass message bodies or secrets as detail."""
    conn.execute(
        "INSERT INTO activities(tenant_id,campaign_id,lead_id,actor,action,detail,at) VALUES (?,?,?,?,?,?,?)",
        (tenant_id, campaign_id, lead_id, actor, action, detail, at or time.time()))
