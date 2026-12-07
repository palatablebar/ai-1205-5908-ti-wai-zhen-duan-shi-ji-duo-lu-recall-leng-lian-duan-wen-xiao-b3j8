"""Service interface for IVD dispatch tracing, quarantine orders, and atomic JSON export."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from ivd_kit_recall.assay_query_encoder.contracts import EncodedAssayQuery
from ivd_kit_recall.coldchain_expiry_gate.contracts import LotGateDecision
from ivd_kit_recall.core.ivd_sqlite_wal import IvdSqliteWalStore
from ivd_kit_recall.ivd_dispatch_trace.contracts import (
    DispatchTraceRecord,
    QuarantineIsolationOrder,
)
from ivd_kit_recall.ivd_dispatch_trace.dispatch_journal import DispatchJournal
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot
from ivd_kit_recall.reagent_ips_blender.contracts import BlendedRecallResult


class IvdDispatchTraceService:
    """Coordinates dispatch trace persistence, quarantine extraction, and policy sync."""

    def __init__(self, store: IvdSqliteWalStore | str | Path | None = None) -> None:
        if store is None:
            resolved_store = None
        elif isinstance(store, IvdSqliteWalStore):
            resolved_store = store
        else:
            resolved_store = IvdSqliteWalStore(store)
        self._journal = DispatchJournal(resolved_store)

    @property
    def active_config_hash(self) -> str:
        """Return currently synced policy config_hash."""
        return self._journal.active_snapshot.config_hash

    @property
    def policy_revision(self) -> int:
        """Return currently synced policy revision."""
        return self._journal.active_snapshot.revision

    def apply_policy_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        """Receive updated policy revision and config_hash from lot_ban_registry."""
        self._journal.sync_snapshot(snapshot)

    def record_dispatch(
        self,
        query: EncodedAssayQuery,
        blend_result: BlendedRecallResult,
        blocked_decisions: list[LotGateDecision] | None = None,
    ) -> DispatchTraceRecord:
        """Build and persist an auditable dispatch + quarantine isolation trace."""
        trace = self._journal.build_trace(
            query=query,
            blend_result=blend_result,
            blocked_decisions=blocked_decisions,
        )
        return self._journal.persist_trace(trace)

    def list_traces(
        self,
        limit: int = 20,
        request_id: str | None = None,
    ) -> list[DispatchTraceRecord]:
        """List recent dispatch trace records from SQLite WAL or memory buffer."""
        return self._journal.query_traces(limit=limit, request_id=request_id)

    def list_quarantine_orders(self, limit: int = 50) -> list[QuarantineIsolationOrder]:
        """Collect deduplicated recent quarantine isolation orders across traces."""
        traces = self._journal.query_traces(limit=limit)
        seen: set[str] = set()
        orders: list[QuarantineIsolationOrder] = []
        for trace in traces:
            for order in trace.quarantine_orders:
                key = f"{order.lot_id}:{order.config_hash}"
                if key not in seen:
                    seen.add(key)
                    orders.append(order)
        return orders

    def summarize_ledger(self, limit: int = 50) -> dict[str, Any]:
        """Return status counts and quarantine reason breakdown for recent traces."""
        traces = self._journal.query_traces(limit=limit)
        status_counts = Counter(t.status for t in traces)
        reason_counts = Counter(
            order.primary_reason for t in traces for order in t.quarantine_orders
        )
        return {
            "policy_revision": self.policy_revision,
            "config_hash": self.active_config_hash,
            "trace_count": len(traces),
            "status_breakdown": dict(status_counts),
            "quarantine_reason_breakdown": dict(reason_counts),
        }

    def export_traces_json(self, output_path: str | Path, limit: int = 50) -> Path:
        """Atomically export recent dispatch traces and quarantine isolation orders."""
        return self._journal.export_ledger_json(output_path, limit=limit)
