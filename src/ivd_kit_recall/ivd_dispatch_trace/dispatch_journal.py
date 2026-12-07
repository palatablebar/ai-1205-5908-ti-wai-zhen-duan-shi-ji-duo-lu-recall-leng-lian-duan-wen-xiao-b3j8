"""SQLite WAL dispatch ledger journal and atomic JSON isolation order exporter."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from ivd_kit_recall.assay_query_encoder.contracts import EncodedAssayQuery
from ivd_kit_recall.coldchain_expiry_gate.contracts import LotGateDecision
from ivd_kit_recall.core.ivd_sqlite_wal import IvdSqliteWalStore, atomic_write_json
from ivd_kit_recall.ivd_dispatch_trace.contracts import (
    DispatchCandidateLine,
    DispatchTraceRecord,
    QuarantineIsolationOrder,
)
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot
from ivd_kit_recall.reagent_ips_blender.contracts import BlendedRecallResult


class DispatchJournal:
    """Persists IVD recall dispatch traces and quarantine isolation orders in SQLite WAL."""

    def __init__(self, store: IvdSqliteWalStore | None = None) -> None:
        self.store = store
        self.active_snapshot = BanPolicySnapshot(
            revision=1,
            config_hash="0" * 64,
            banned_lots={},
            circuit_open=False,
            updated_at=0.0,
        )
        self._memory_traces: list[DispatchTraceRecord] = []

    def sync_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        """Synchronize active policy revision and config_hash from lot_ban_registry."""
        self.active_snapshot = snapshot

    def build_trace(
        self,
        query: EncodedAssayQuery,
        blend_result: BlendedRecallResult,
        blocked_decisions: list[LotGateDecision] | None = None,
    ) -> DispatchTraceRecord:
        """Construct an auditable DispatchTraceRecord stamped with active config_hash."""
        now = time.time()
        effective_hash = (
            self.active_snapshot.config_hash
            if self.active_snapshot.revision >= blend_result.policy_revision
            else blend_result.config_hash
        )
        effective_rev = max(self.active_snapshot.revision, blend_result.policy_revision)

        seed = f"{query.request_id}|{effective_rev}|{effective_hash}|{now:.6f}"
        trace_id = f"TRC-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12].upper()}"

        cand_lines = tuple(
            DispatchCandidateLine(
                lot_id=cand.lot_id,
                sku_code=cand.sku_code,
                assay_code=cand.assay_code,
                rank=cand.rank,
                calibrated_prob=cand.calibrated_prob,
                ips_weight=cand.ips_weight,
                near_expiry_warning=cand.near_expiry_warning,
            )
            for cand in blend_result.candidates
        )

        # Merge quarantine entries from blend_result plus explicit blocked_decisions deduplicated by lot_id
        seen_lot_ids: set[str] = set()
        orders: list[QuarantineIsolationOrder] = []
        raw_quarantine: list[dict] = list(blend_result.quarantine_lots)
        if blocked_decisions:
            for dec in blocked_decisions:
                raw_quarantine.append(dec.to_dict())

        for idx, item in enumerate(raw_quarantine, start=1):
            lot_id = str(item["lot_id"])
            if lot_id in seen_lot_ids:
                continue
            seen_lot_ids.add(lot_id)
            orders.append(
                QuarantineIsolationOrder(
                    order_id=f"QIO-{trace_id[4:10]}-{idx:02d}",
                    lot_id=lot_id,
                    sku_code=str(item.get("sku_code", "UNKNOWN-SKU")),
                    primary_reason=str(item.get("primary_reason", "BLOCKED")),
                    triggered_rules=tuple(item.get("triggered_rules", [])),
                    policy_revision=effective_rev,
                    config_hash=effective_hash,
                    detail_message=str(item.get("detail_message", "")),
                )
            )

        return DispatchTraceRecord(
            trace_id=trace_id,
            request_id=query.request_id,
            normalized_query=query.normalized_query,
            analyzer=query.analyzer,
            channel_mode=query.channel_mode,
            sample_type=query.sample_type,
            status=blend_result.status,
            policy_revision=effective_rev,
            config_hash=effective_hash,
            candidates=cand_lines,
            quarantine_orders=tuple(orders),
            degraded_reason=blend_result.degraded_reason,
            created_at=now,
        )

    def persist_trace(self, trace: DispatchTraceRecord) -> DispatchTraceRecord:
        """Persist trace to SQLite WAL ledger when store is configured, and in-memory buffer."""
        self._memory_traces.insert(0, trace)
        if len(self._memory_traces) > 500:
            self._memory_traces.pop()

        if self.store is not None:
            payload_json = json.dumps(trace.to_dict(), ensure_ascii=False, sort_keys=True)
            with self.store.immediate_transaction() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ivd_dispatch_ledger (
                        trace_id, request_id, assay_query, status, policy_revision,
                        config_hash, eligible_count, quarantine_count, payload_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        trace.trace_id,
                        trace.request_id,
                        trace.normalized_query,
                        trace.status,
                        trace.policy_revision,
                        trace.config_hash,
                        len(trace.candidates),
                        len(trace.quarantine_orders),
                        payload_json,
                        trace.created_at,
                    ),
                )
        return trace

    def query_traces(
        self,
        limit: int = 20,
        request_id: str | None = None,
    ) -> list[DispatchTraceRecord]:
        """Fetch recent dispatch traces from SQLite WAL or memory buffer."""
        safe_limit = max(1, min(200, limit))
        if self.store is not None:
            with self.store.read_connection() as conn:
                if request_id:
                    rows = conn.execute(
                        """
                        SELECT payload_json FROM ivd_dispatch_ledger
                        WHERE request_id = ?
                        ORDER BY created_at DESC
                        LIMIT ?;
                        """,
                        (request_id, safe_limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT payload_json FROM ivd_dispatch_ledger
                        ORDER BY created_at DESC
                        LIMIT ?;
                        """,
                        (safe_limit,),
                    ).fetchall()
                return [
                    DispatchTraceRecord.from_dict(json.loads(str(row["payload_json"])))
                    for row in rows
                ]

        items = self._memory_traces
        if request_id:
            items = [item for item in items if item.request_id == request_id]
        return items[:safe_limit]

    def export_ledger_json(self, output_path: str | Path, limit: int = 50) -> Path:
        """Atomically export recent dispatch traces and quarantine isolation orders."""
        traces = self.query_traces(limit=limit)
        payload = {
            "active_policy_revision": self.active_snapshot.revision,
            "active_config_hash": self.active_snapshot.config_hash,
            "trace_count": len(traces),
            "traces": [trace.to_dict() for trace in traces],
        }
        return atomic_write_json(output_path, payload)
