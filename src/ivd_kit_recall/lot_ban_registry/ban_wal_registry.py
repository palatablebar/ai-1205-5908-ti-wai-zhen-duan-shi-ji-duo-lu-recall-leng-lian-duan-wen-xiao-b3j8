"""SQLite WAL BEGIN IMMEDIATE optimistic-lock registry for banned IVD lots."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time

from ivd_kit_recall.core.ivd_sqlite_wal import (
    IvdSqliteWalStore,
    RevisionConflictError,
)
from ivd_kit_recall.lot_ban_registry.contracts import (
    BanAuditEntry,
    BanMutationRequest,
    BanPolicySnapshot,
    BannedLotEntry,
)


def compute_policy_config_hash(
    revision: int,
    banned_lots: dict[str, str],
    circuit_open: bool,
) -> str:
    """Compute deterministic SHA-256 config_hash over revision, active bans, and circuit flag."""
    canonical = json.dumps(
        {
            "revision": revision,
            "circuit_open": bool(circuit_open),
            "banned_lots": sorted(banned_lots.items()),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class BanWalRegistry:
    """Transactional SQLite WAL registry enforcing BEGIN IMMEDIATE optimistic locking."""

    def __init__(self, store: IvdSqliteWalStore) -> None:
        self.store = store
        self._ensure_initial_hash()

    def _ensure_initial_hash(self) -> None:
        """Ensure initial state row carries an accurate SHA-256 config_hash."""
        with self.store.immediate_transaction() as conn:
            state = conn.execute(
                "SELECT revision, config_hash, circuit_open FROM ivd_policy_state WHERE state_id = 1;"
            ).fetchone()
            if state is None:
                return
            banned = self._read_active_bans(conn)
            expected_hash = compute_policy_config_hash(
                int(state["revision"]),
                banned,
                bool(state["circuit_open"]),
            )
            if state["config_hash"] != expected_hash:
                conn.execute(
                    "UPDATE ivd_policy_state SET config_hash = ?, updated_at = ? WHERE state_id = 1;",
                    (expected_hash, time.time()),
                )

    @staticmethod
    def _read_active_bans(conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute(
            "SELECT lot_id, reason_code FROM ivd_banned_lots WHERE active = 1 ORDER BY lot_id ASC;"
        ).fetchall()
        return {str(row["lot_id"]): str(row["reason_code"]) for row in rows}

    def get_snapshot(self) -> BanPolicySnapshot:
        """Read current committed policy revision, active banned lots, and config_hash."""
        with self.store.read_connection() as conn:
            state = conn.execute(
                "SELECT revision, config_hash, circuit_open, updated_at FROM ivd_policy_state WHERE state_id = 1;"
            ).fetchone()
            banned = self._read_active_bans(conn)
            return BanPolicySnapshot(
                revision=int(state["revision"]),
                config_hash=str(state["config_hash"]),
                banned_lots=banned,
                circuit_open=bool(state["circuit_open"]),
                updated_at=float(state["updated_at"]),
            )

    def _assert_revision(self, conn: sqlite3.Connection, expected_revision: int) -> tuple[int, bool]:
        """Verify expected_revision inside BEGIN IMMEDIATE transaction."""
        row = conn.execute(
            "SELECT revision, circuit_open FROM ivd_policy_state WHERE state_id = 1;"
        ).fetchone()
        actual_revision = int(row["revision"])
        if actual_revision != expected_revision:
            raise RevisionConflictError(expected_revision, actual_revision)
        return actual_revision, bool(row["circuit_open"])

    def ban_lot(self, req: BanMutationRequest) -> BanPolicySnapshot:
        """ & Register a cold-chain/recalled lot ban with optimistic lock."""
        now = time.time()
        with self.store.immediate_transaction() as conn:
            current_rev, circuit_open = self._assert_revision(conn, req.expected_revision)
            new_rev = current_rev + 1
            conn.execute(
                """
                INSERT INTO ivd_banned_lots (
                    lot_id, reason_code, excursion_temp_c, operator,
                    revision_added, active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(lot_id) DO UPDATE SET
                    reason_code = excluded.reason_code,
                    excursion_temp_c = excluded.excursion_temp_c,
                    operator = excluded.operator,
                    revision_added = excluded.revision_added,
                    active = 1,
                    updated_at = excluded.updated_at;
                """,
                (
                    req.lot_id,
                    req.reason_code,
                    req.excursion_temp_c,
                    req.operator,
                    new_rev,
                    now,
                    now,
                ),
            )
            banned = self._read_active_bans(conn)
            new_hash = compute_policy_config_hash(new_rev, banned, circuit_open)
            conn.execute(
                """
                UPDATE ivd_policy_state
                SET revision = ?, config_hash = ?, updated_at = ?
                WHERE state_id = 1;
                """,
                (new_rev, new_hash, now),
            )
            conn.execute(
                """
                INSERT INTO ivd_ban_audit_log (
                    revision, action, lot_id, reason_code, config_hash, operator, created_at
                )
                VALUES (?, 'BAN_LOT', ?, ?, ?, ?, ?);
                """,
                (new_rev, req.lot_id, req.reason_code, new_hash, req.operator, now),
            )
            return BanPolicySnapshot(
                revision=new_rev,
                config_hash=new_hash,
                banned_lots=banned,
                circuit_open=circuit_open,
                updated_at=now,
            )

    def restore_lot(
        self,
        lot_id: str,
        expected_revision: int,
        operator: str = "qc-supervisor",
        reason_code: str = "QA_CLEARED",
    ) -> BanPolicySnapshot:
        """Restore a previously quarantined lot under optimistic revision control."""
        now = time.time()
        with self.store.immediate_transaction() as conn:
            current_rev, circuit_open = self._assert_revision(conn, expected_revision)
            new_rev = current_rev + 1
            conn.execute(
                """
                UPDATE ivd_banned_lots
                SET active = 0, operator = ?, updated_at = ?
                WHERE lot_id = ?;
                """,
                (operator, now, lot_id),
            )
            banned = self._read_active_bans(conn)
            new_hash = compute_policy_config_hash(new_rev, banned, circuit_open)
            conn.execute(
                """
                UPDATE ivd_policy_state
                SET revision = ?, config_hash = ?, updated_at = ?
                WHERE state_id = 1;
                """,
                (new_rev, new_hash, now),
            )
            conn.execute(
                """
                INSERT INTO ivd_ban_audit_log (
                    revision, action, lot_id, reason_code, config_hash, operator, created_at
                )
                VALUES (?, 'RESTORE_LOT', ?, ?, ?, ?, ?);
                """,
                (new_rev, lot_id, reason_code, new_hash, operator, now),
            )
            return BanPolicySnapshot(
                revision=new_rev,
                config_hash=new_hash,
                banned_lots=banned,
                circuit_open=circuit_open,
                updated_at=now,
            )

    def set_circuit_breaker(
        self,
        circuit_open: bool,
        expected_revision: int,
        operator: str = "coldchain-sentinel",
        reason_code: str = "CIRCUIT_STATE_CHANGE",
    ) -> BanPolicySnapshot:
        """Toggle cold-chain circuit-breaker mode atomically under optimistic locking."""
        now = time.time()
        with self.store.immediate_transaction() as conn:
            current_rev, _ = self._assert_revision(conn, expected_revision)
            new_rev = current_rev + 1
            banned = self._read_active_bans(conn)
            new_hash = compute_policy_config_hash(new_rev, banned, circuit_open)
            conn.execute(
                """
                UPDATE ivd_policy_state
                SET revision = ?, config_hash = ?, circuit_open = ?, updated_at = ?
                WHERE state_id = 1;
                """,
                (new_rev, new_hash, 1 if circuit_open else 0, now),
            )
            conn.execute(
                """
                INSERT INTO ivd_ban_audit_log (
                    revision, action, lot_id, reason_code, config_hash, operator, created_at
                )
                VALUES (?, 'CIRCUIT_BREAKER', '*', ?, ?, ?, ?);
                """,
                (new_rev, reason_code, new_hash, operator, now),
            )
            return BanPolicySnapshot(
                revision=new_rev,
                config_hash=new_hash,
                banned_lots=banned,
                circuit_open=circuit_open,
                updated_at=now,
            )

    def list_banned_entries(self, include_inactive: bool = False) -> list[BannedLotEntry]:
        """List active or all historical banned lot entries."""
        sql = "SELECT * FROM ivd_banned_lots"
        if not include_inactive:
            sql += " WHERE active = 1"
        sql += " ORDER BY updated_at DESC, lot_id ASC;"
        with self.store.read_connection() as conn:
            rows = conn.execute(sql).fetchall()
            return [
                BannedLotEntry(
                    lot_id=str(row["lot_id"]),
                    reason_code=str(row["reason_code"]),
                    excursion_temp_c=row["excursion_temp_c"],
                    operator=str(row["operator"]),
                    revision_added=int(row["revision_added"]),
                    active=bool(row["active"]),
                    updated_at=float(row["updated_at"]),
                )
                for row in rows
            ]

    def list_audit_log(self, limit: int = 50) -> list[BanAuditEntry]:
        """Fetch recent ban/restore/circuit audit entries."""
        with self.store.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT audit_id, revision, action, lot_id, reason_code, config_hash, operator, created_at
                FROM ivd_ban_audit_log
                ORDER BY audit_id DESC
                LIMIT ?;
                """,
                (max(1, limit),),
            ).fetchall()
            return [
                BanAuditEntry(
                    audit_id=int(row["audit_id"]),
                    revision=int(row["revision"]),
                    action=str(row["action"]),
                    lot_id=str(row["lot_id"]),
                    reason_code=str(row["reason_code"]),
                    config_hash=str(row["config_hash"]),
                    operator=str(row["operator"]),
                    created_at=float(row["created_at"]),
                )
                for row in rows
            ]
