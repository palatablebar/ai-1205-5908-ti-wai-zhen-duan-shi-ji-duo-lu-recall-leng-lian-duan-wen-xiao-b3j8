"""SQLite WAL persistence engine with BEGIN IMMEDIATE optimistic locking and atomic JSON export."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class RevisionConflictError(RuntimeError):
    """Raised when an optimistic-lock mutation observes a stale revision."""

    def __init__(self, expected_revision: int, actual_revision: int, message: str = "") -> None:
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        detail = (
            message
            or f"Optimistic lock conflict: expected revision {expected_revision}, actual {actual_revision}"
        )
        super().__init__(detail)


def load_json_config(path: str | Path) -> dict[str, Any]:
    """Load and parse a UTF-8 JSON configuration file."""
    target = Path(path)
    with target.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in config file: {target}")
    return data


def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Atomically write JSON payload via tempfile in target directory and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}_",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(serialized)
            tmp_file.write("\n")
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


class IvdSqliteWalStore:
    """Thread-safe SQLite WAL store managing ban revisions, banned lots, and dispatch traces."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Acquire a serialized BEGIN IMMEDIATE transaction for optimistic-lock writes."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Open a read connection configured with WAL mode."""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self.immediate_transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ivd_policy_state (
                    state_id INTEGER PRIMARY KEY CHECK (state_id = 1),
                    revision INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    circuit_open INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ivd_banned_lots (
                    lot_id TEXT PRIMARY KEY,
                    reason_code TEXT NOT NULL,
                    excursion_temp_c REAL,
                    operator TEXT NOT NULL,
                    revision_added INTEGER NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ivd_ban_audit_log (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    revision INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    lot_id TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ivd_dispatch_ledger (
                    trace_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    assay_query TEXT NOT NULL,
                    status TEXT NOT NULL,
                    policy_revision INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    eligible_count INTEGER NOT NULL,
                    quarantine_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            row = conn.execute(
                "SELECT revision FROM ivd_policy_state WHERE state_id = 1;"
            ).fetchone()
            if row is None:
                now = time.time()
                conn.execute(
                    """
                    INSERT INTO ivd_policy_state (state_id, revision, config_hash, circuit_open, updated_at)
                    VALUES (1, 1, ?, 0, ?);
                    """,
                    ("0" * 64, now),
                )

    def get_wal_mode(self) -> str:
        """Return active SQLite journal_mode for health and diagnostics checks."""
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else "unknown"
