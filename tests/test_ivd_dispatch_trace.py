"""Unit tests for ivd_dispatch_trace module including  hash stamping."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ivd_kit_recall.assay_query_encoder import AssayQueryEncoderService
from ivd_kit_recall.coldchain_expiry_gate.contracts import LotGateDecision
from ivd_kit_recall.core.ivd_sqlite_wal import IvdSqliteWalStore
from ivd_kit_recall.ivd_dispatch_trace import IvdDispatchTraceService
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot
from ivd_kit_recall.reagent_ips_blender.contracts import (
    BlendedCandidate,
    BlendedRecallResult,
)


def _sample_blend_result(request_id: str, config_hash: str, revision: int) -> BlendedRecallResult:
    return BlendedRecallResult(
        request_id=request_id,
        status="OK",
        candidates=(
            BlendedCandidate(
                lot_id="LOT-TNI-1",
                sku_code="SKU-TNI-100T",
                assay_code="HS-CTNI",
                rank=1,
                lex_score=4.2,
                vec_score=0.95,
                quantile_score=1.0,
                rrf_score=0.016,
                ips_weight=1.15,
                blended_logit=4.4,
                calibrated_prob=0.88,
                near_expiry_warning=False,
                gate_reason="PASS",
            ),
        ),
        quarantine_lots=(),
        ood_rejected=False,
        max_calibrated_prob=0.88,
        max_raw_signal=0.84,
        policy_revision=revision,
        config_hash=config_hash,
    )


class TestIvdDispatchTrace(unittest.TestCase):
    """Tests for dispatch trace persistence, quarantine order generation, and atomic export."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = IvdSqliteWalStore(self.tmp_dir / "trace_wal.db")
        self.service = IvdDispatchTraceService(self.store)
        self.encoder = AssayQueryEncoderService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trace_stamps_synced_policy_hash_and_revision(self) -> None:
        """Syncing BanPolicySnapshot stamps config_hash onto persisted dispatch traces."""
        snap = BanPolicySnapshot(
            revision=5,
            config_hash="c" * 64,
            banned_lots={"LOT-BAD-1": "COLDCHAIN_BREAK"},
            circuit_open=False,
            updated_at=500.0,
        )
        self.service.apply_policy_snapshot(snap)
        query = self.encoder.encode_request({"request_id": "TR-01", "raw_query": "HS-CTNI 100T"})
        blend = _sample_blend_result("TR-01", "c" * 64, 5)
        blocked = [
            LotGateDecision(
                lot_id="LOT-BAD-1",
                sku_code="SKU-BAD",
                allowed=False,
                block_dispatch=True,
                primary_reason="COLDCHAIN_BREAK",
                triggered_rules=("COLDCHAIN_BREAK",),
                near_expiry_warning=False,
                remaining_shelf_seconds=0,
                policy_revision=5,
                config_hash="c" * 64,
                detail_message="Excursion 12C",
            )
        ]
        trace = self.service.record_dispatch(query, blend, blocked_decisions=blocked)
        self.assertEqual(trace.policy_revision, 5)
        self.assertEqual(trace.config_hash, "c" * 64)
        self.assertEqual(len(trace.quarantine_orders), 1)
        self.assertEqual(trace.quarantine_orders[0].lot_id, "LOT-BAD-1")

    def test_sqlite_wal_persistence_across_service_reopen(self) -> None:
        """Verify dispatch trace survives reopening IvdDispatchTraceService on same WAL DB."""
        query = self.encoder.encode_request({"request_id": "TR-PERSIST", "raw_query": "PCT 50T"})
        blend = _sample_blend_result("TR-PERSIST", "a" * 64, 2)
        self.service.record_dispatch(query, blend)
        reopened = IvdDispatchTraceService(self.tmp_dir / "trace_wal.db")
        rows = reopened.list_traces(request_id="TR-PERSIST")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].request_id, "TR-PERSIST")

    def test_quarantine_order_deduplication_across_traces(self) -> None:
        """Verify list_quarantine_orders deduplicates identical lot+config_hash orders."""
        q1 = self.encoder.encode_request({"request_id": "Q1", "raw_query": "ALT"})
        q2 = self.encoder.encode_request({"request_id": "Q2", "raw_query": "CREA"})
        blocked = [
            LotGateDecision("LOT-DUP", "SKU-D", False, True, "LOT_EXPIRED", ("LOT_EXPIRED",), False, 0, 1, "0" * 64, "exp")
        ]
        self.service.record_dispatch(q1, _sample_blend_result("Q1", "0" * 64, 1), blocked_decisions=blocked)
        self.service.record_dispatch(q2, _sample_blend_result("Q2", "0" * 64, 1), blocked_decisions=blocked)
        orders = self.service.list_quarantine_orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].lot_id, "LOT-DUP")

    def test_summarize_ledger_counts_statuses_and_reasons(self) -> None:
        """Verify summarize_ledger aggregates status and quarantine reason counts."""
        q = self.encoder.encode_request({"request_id": "SUM", "raw_query": "HS-CTNI"})
        blocked = [
            LotGateDecision("LOT-X", "SKU-X", False, True, "LOT_RECALLED", ("LOT_RECALLED",), False, 0, 1, "0" * 64, "rec")
        ]
        self.service.record_dispatch(q, _sample_blend_result("SUM", "0" * 64, 1), blocked_decisions=blocked)
        summary = self.service.summarize_ledger()
        self.assertEqual(summary["trace_count"], 1)
        self.assertEqual(summary["status_breakdown"]["OK"], 1)
        self.assertEqual(summary["quarantine_reason_breakdown"]["LOT_RECALLED"], 1)

    def test_atomic_export_traces_json(self) -> None:
        """Verify atomic JSON export writes complete ledger without leaving .tmp files."""
        q = self.encoder.encode_request({"request_id": "EXP-1", "raw_query": "HBV-DNA"})
        self.service.record_dispatch(q, _sample_blend_result("EXP-1", "b" * 64, 3))
        out_file = self.tmp_dir / "ledger" / "traces.json"
        written = self.service.export_traces_json(out_file)
        self.assertTrue(written.exists())
        loaded = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(loaded["trace_count"], 1)
        self.assertEqual(list((self.tmp_dir / "ledger").glob("*.tmp")), [])

    def test_memory_only_mode_without_sqlite_store(self) -> None:
        """Verify IvdDispatchTraceService operates cleanly in memory-only mode when store=None."""
        mem_service = IvdDispatchTraceService(store=None)
        q = self.encoder.encode_request({"request_id": "MEM-1", "raw_query": "TSH"})
        mem_service.record_dispatch(q, _sample_blend_result("MEM-1", "0" * 64, 1))
        self.assertEqual(len(mem_service.list_traces()), 1)
