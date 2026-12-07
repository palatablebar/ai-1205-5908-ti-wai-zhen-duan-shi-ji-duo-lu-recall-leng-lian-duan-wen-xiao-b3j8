"""Unit tests for lot_ban_registry including  (WAL BEGIN IMMEDIATE) and ."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from ivd_kit_recall.core.ivd_sqlite_wal import (
    IvdSqliteWalStore,
    RevisionConflictError,
)
from ivd_kit_recall.lot_ban_registry import (
    BanPolicySnapshot,
    LotBanRegistryService,
)


class _DummySubscriber:
    """Test subscriber capturing broadcast BanPolicySnapshot updates."""

    def __init__(self) -> None:
        self.snapshots: list[BanPolicySnapshot] = []

    def apply_policy_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        self.snapshots.append(snapshot)


class TestLotBanRegistry(unittest.TestCase):
    """Tests for SQLite WAL optimistic locking, ban/restore, and hash broadcast."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "test_ban_wal.db"
        self.store = IvdSqliteWalStore(self.db_path)
        self.service = LotBanRegistryService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_mode_enabled_and_initial_snapshot_valid(self) -> None:
        """Verify SQLite WAL journal_mode is active and initial revision is 1."""
        self.assertEqual(self.store.get_wal_mode().lower(), "wal")
        snap = self.service.current_snapshot()
        self.assertEqual(snap.revision, 1)
        self.assertEqual(len(snap.config_hash), 64)
        self.assertFalse(snap.circuit_open)

    def test_optimistic_lock_rejects_stale_revision(self) -> None:
        """Concurrent mutation with stale expected_revision raises RevisionConflictError."""
        snap1 = self.service.ban_lot(
            {
                "lot_id": "LOT-EX-01",
                "reason_code": "COLDCHAIN_BREAK",
                "excursion_temp_c": 12.1,
                "expected_revision": 1,
                "operator": "qa-lead",
            }
        )
        self.assertEqual(snap1.revision, 2)
        with self.assertRaises(RevisionConflictError) as ctx:
            self.service.ban_lot(
                {
                    "lot_id": "LOT-EX-02",
                    "reason_code": "LOT_RECALLED",
                    "expected_revision": 1,
                    "operator": "qa-stale",
                }
            )
        self.assertEqual(ctx.exception.expected_revision, 1)
        self.assertEqual(ctx.exception.actual_revision, 2)
        self.assertNotIn("LOT-EX-02", self.service.current_snapshot().banned_lots)

    def test_concurrent_threads_exactly_one_wins_same_revision(self) -> None:
        """Under parallel threads targeting revision 1, only one succeeds under BEGIN IMMEDIATE."""
        results: list[str] = []
        lock = threading.Lock()

        def _attempt(lot_id: str) -> None:
            try:
                self.service.ban_lot(
                    {
                        "lot_id": lot_id,
                        "reason_code": "COLDCHAIN_BREAK",
                        "expected_revision": 1,
                    }
                )
                with lock:
                    results.append("OK")
            except RevisionConflictError:
                with lock:
                    results.append("CONFLICT")

        t1 = threading.Thread(target=_attempt, args=("LOT-RACE-A",))
        t2 = threading.Thread(target=_attempt, args=("LOT-RACE-B",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(sorted(results), ["CONFLICT", "OK"])

    def test_ban_restore_and_circuit_broadcast_config_hash(self) -> None:
        """Subscribers receive updated config_hash on ban, restore, and circuit trip."""
        sub1 = _DummySubscriber()
        sub2 = _DummySubscriber()
        self.service.register_subscriber(sub1)
        self.service.register_subscriber(sub2)

        snap_ban = self.service.ban_lot(
            {"lot_id": "LOT-B1", "reason_code": "COLDCHAIN_BREAK", "expected_revision": 1}
        )
        snap_restore = self.service.restore_lot("LOT-B1", expected_revision=2)
        snap_cb = self.service.set_circuit_breaker(True, expected_revision=3)

        self.assertEqual(sub1.snapshots[-1].config_hash, snap_cb.config_hash)
        self.assertEqual(sub2.snapshots[-1].config_hash, snap_cb.config_hash)
        self.assertEqual(len({snap_ban.config_hash, snap_restore.config_hash, snap_cb.config_hash}), 3)
        self.assertTrue(snap_cb.circuit_open)

    def test_audit_log_and_list_banned_entries(self) -> None:
        """Verify audit trail records BAN_LOT and RESTORE_LOT transitions."""
        self.service.ban_lot({"lot_id": "LOT-AUD-1", "expected_revision": 1})
        self.service.restore_lot("LOT-AUD-1", expected_revision=2)
        active = self.service.list_banned_lots(include_inactive=False)
        all_entries = self.service.list_banned_lots(include_inactive=True)
        audits = self.service.list_audit_log(limit=10)
        self.assertEqual(len(active), 0)
        self.assertEqual(len(all_entries), 1)
        self.assertEqual([a.action for a in audits], ["RESTORE_LOT", "BAN_LOT"])

    def test_atomic_export_snapshot_json(self) -> None:
        """Verify export_snapshot_json writes valid JSON without leaving temp files."""
        self.service.ban_lot({"lot_id": "LOT-EXP-1", "expected_revision": 1})
        out_path = self.tmp_dir / "exports" / "ban_snapshot.json"
        written = self.service.export_snapshot_json(out_path)
        self.assertTrue(written.exists())
        data = json.loads(written.read_text(encoding="utf-8"))
        self.assertIn("LOT-EXP-1", data["snapshot"]["banned_lots"])
        leftover_tmps = list((self.tmp_dir / "exports").glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])
