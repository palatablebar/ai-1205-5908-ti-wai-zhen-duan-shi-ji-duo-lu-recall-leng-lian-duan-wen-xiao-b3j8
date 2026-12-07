"""Service orchestrating SQLite WAL lot bans and config_hash version broadcast."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ivd_kit_recall.core.ivd_sqlite_wal import IvdSqliteWalStore, atomic_write_json
from ivd_kit_recall.lot_ban_registry.ban_wal_registry import BanWalRegistry
from ivd_kit_recall.lot_ban_registry.contracts import (
    BanAuditEntry,
    BanMutationRequest,
    BanPolicySnapshot,
    BannedLotEntry,
    PolicySnapshotSubscriber,
)


class LotBanRegistryService:
    """Manages lot ban mutations and synchronous config_hash broadcast to subscribers."""

    def __init__(self, store: IvdSqliteWalStore | str | Path) -> None:
        self._store = store if isinstance(store, IvdSqliteWalStore) else IvdSqliteWalStore(store)
        self._registry = BanWalRegistry(self._store)
        self._subscribers: list[PolicySnapshotSubscriber] = []

    def register_subscriber(self, subscriber: PolicySnapshotSubscriber) -> None:
        """Register downstream module to receive BanPolicySnapshot on every mutation."""
        if subscriber not in self._subscribers:
            self._subscribers.append(subscriber)
        subscriber.apply_policy_snapshot(self.current_snapshot())

    def broadcast_snapshot(self, snapshot: BanPolicySnapshot) -> int:
        """Propagate committed policy revision and config_hash to all subscribers."""
        delivered = 0
        for subscriber in self._subscribers:
            subscriber.apply_policy_snapshot(snapshot)
            delivered += 1
        return delivered

    def current_snapshot(self) -> BanPolicySnapshot:
        """Return latest committed BanPolicySnapshot from SQLite WAL."""
        return self._registry.get_snapshot()

    def ban_lot(self, payload: BanMutationRequest | dict[str, Any]) -> BanPolicySnapshot:
        """Register banned lot with optimistic revision check and broadcast config_hash."""
        if isinstance(payload, BanMutationRequest):
            req = payload
        else:
            current_rev = self.current_snapshot().revision
            req = BanMutationRequest.from_dict(payload, default_revision=current_rev)
        snapshot = self._registry.ban_lot(req)
        self.broadcast_snapshot(snapshot)
        return snapshot

    def restore_lot(
        self,
        lot_id: str,
        expected_revision: int | None = None,
        operator: str = "qc-supervisor",
        reason_code: str = "QA_CLEARED",
    ) -> BanPolicySnapshot:
        """Restore banned lot with optimistic revision check and broadcast config_hash."""
        rev = self.current_snapshot().revision if expected_revision is None else int(expected_revision)
        snapshot = self._registry.restore_lot(
            lot_id=lot_id.strip(),
            expected_revision=rev,
            operator=operator,
            reason_code=reason_code,
        )
        self.broadcast_snapshot(snapshot)
        return snapshot

    def set_circuit_breaker(
        self,
        circuit_open: bool,
        expected_revision: int | None = None,
        operator: str = "coldchain-sentinel",
        reason_code: str = "CIRCUIT_STATE_CHANGE",
    ) -> BanPolicySnapshot:
        """Update cold-chain circuit breaker state and broadcast config_hash."""
        rev = self.current_snapshot().revision if expected_revision is None else int(expected_revision)
        snapshot = self._registry.set_circuit_breaker(
            circuit_open=circuit_open,
            expected_revision=rev,
            operator=operator,
            reason_code=reason_code,
        )
        self.broadcast_snapshot(snapshot)
        return snapshot

    def list_banned_lots(self, include_inactive: bool = False) -> list[BannedLotEntry]:
        """Return active or historical banned lots."""
        return self._registry.list_banned_entries(include_inactive=include_inactive)

    def list_audit_log(self, limit: int = 50) -> list[BanAuditEntry]:
        """Return recent policy mutation audit entries."""
        return self._registry.list_audit_log(limit=limit)

    def export_snapshot_json(self, output_path: str | Path) -> Path:
        """Atomically export current ban policy snapshot and audit trail to JSON."""
        snapshot = self.current_snapshot()
        payload = {
            "snapshot": snapshot.to_dict(),
            "entries": [entry.to_dict() for entry in self.list_banned_lots(include_inactive=False)],
            "recent_audit": [entry.to_dict() for entry in self.list_audit_log(limit=20)],
        }
        return atomic_write_json(output_path, payload)
