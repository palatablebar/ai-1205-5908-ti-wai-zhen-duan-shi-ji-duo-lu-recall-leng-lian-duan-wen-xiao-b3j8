"""Unit tests for coldchain_expiry_gate including , , and ."""

from __future__ import annotations

import unittest

from ivd_kit_recall.assay_query_encoder import (
    AssayQueryEncoderService,
    ReagentLotRecord,
)
from ivd_kit_recall.coldchain_expiry_gate import ColdchainExpiryGateService
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot


def _base_lot(**overrides: object) -> ReagentLotRecord:
    payload: dict[str, object] = {
        "lot_id": "LOT-BASE-01",
        "sku_code": "SKU-BASE-100T",
        "assay_code": "HS-CTNI",
        "assay_name": "高敏肌钙蛋白I试剂盒",
        "methodology": "CLIA",
        "biomarkers": ["cTnI"],
        "tests_per_kit": 100,
        "sample_types": ["serum"],
        "compatible_analyzers": ["Mindray CL-2000i"],
        "channel_mode": "CLOSED",
        "temp_min_c": 2.0,
        "temp_max_c": 8.0,
        "valid_from_ts": 1000,
        "expiry_ts": 5000,
        "open_vial_hours_used": 4.0,
        "open_vial_hours_limit": 240.0,
        "excursion_records": [],
        "recalled": False,
    }
    payload.update(overrides)
    return ReagentLotRecord.from_dict(payload)


class TestColdchainExpiryGate(unittest.TestCase):
    """Tests for half-open expiry windows, multi-rule precedence, and hash sync."""

    def setUp(self) -> None:
        self.gate = ColdchainExpiryGateService(
            {"max_excursion_minutes": 120, "near_expiry_seconds": 300}
        )
        self.encoder = AssayQueryEncoderService()

    def test_half_open_expiry_window_boundaries(self) -> None:
        """Half-open [valid_from_ts, expiry_ts) allows start and blocks exact end."""
        lot = _base_lot(valid_from_ts=1000, expiry_ts=5000)
        at_start = self.gate.evaluate_lot(lot, reference_ts=1000)
        just_before_end = self.gate.evaluate_lot(lot, reference_ts=4999)
        at_exact_end = self.gate.evaluate_lot(lot, reference_ts=5000)
        before_start = self.gate.evaluate_lot(lot, reference_ts=999)

        self.assertTrue(at_start.allowed)
        self.assertTrue(just_before_end.allowed)
        self.assertTrue(just_before_end.near_expiry_warning)
        self.assertFalse(at_exact_end.allowed)
        self.assertEqual(at_exact_end.primary_reason, "LOT_EXPIRED")
        self.assertFalse(before_start.allowed)
        self.assertEqual(before_start.primary_reason, "LOT_EXPIRED")

    def test_inverted_window_and_excursion_boundary(self) -> None:
        """Inverted [start, end) is INVALID_WINDOW; excursion >= 120m triggers COLDCHAIN_BREAK."""
        inverted = _base_lot(lot_id="LOT-INV", valid_from_ts=6000, expiry_ts=5000)
        dec_inv = self.gate.evaluate_lot(inverted, reference_ts=5500)
        self.assertFalse(dec_inv.allowed)
        self.assertEqual(dec_inv.primary_reason, "INVALID_WINDOW")

        safe_excursion = _base_lot(
            lot_id="LOT-EX-SAFE",
            excursion_records=[{"temp_c": 10.5, "duration_minutes": 119, "recorded_ts": 2000}],
        )
        break_excursion = _base_lot(
            lot_id="LOT-EX-BREAK",
            excursion_records=[{"temp_c": 10.5, "duration_minutes": 120, "recorded_ts": 2000}],
        )
        self.assertTrue(self.gate.evaluate_lot(safe_excursion, reference_ts=2000).allowed)
        dec_break = self.gate.evaluate_lot(break_excursion, reference_ts=2000)
        self.assertFalse(dec_break.allowed)
        self.assertEqual(dec_break.primary_reason, "COLDCHAIN_BREAK")

    def test_explicit_multi_rule_priority_arbitration(self) -> None:
        """Multiple violations resolve deterministically via explicit RULE_PRECEDENCE."""
        multi_bad = _base_lot(
            lot_id="LOT-MULTI-BAD",
            recalled=True,
            valid_from_ts=1000,
            expiry_ts=2000,
            open_vial_hours_used=300.0,
            open_vial_hours_limit=240.0,
            excursion_records=[{"temp_c": 15.0, "duration_minutes": 200, "recorded_ts": 1500}],
        )
        query = self.encoder.encode_request(
            {"request_id": "Q1", "raw_query": "HS-CTNI", "channel_mode": "OPEN", "request_ts": 2500}
        )
        dec = self.gate.evaluate_lot(multi_bad, query=query, reference_ts=2500)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.primary_reason, "COLDCHAIN_BREAK")
        self.assertEqual(
            dec.triggered_rules,
            (
                "COLDCHAIN_BREAK",
                "LOT_RECALLED",
                "LOT_EXPIRED",
                "OPEN_VIAL_EXCEEDED",
                "CHANNEL_MISMATCH",
            ),
        )

    def test_policy_snapshot_sync_blocks_registry_banned_lot(self) -> None:
        """Syncing BanPolicySnapshot updates active_config_hash and blocks banned lot."""
        snapshot = BanPolicySnapshot(
            revision=7,
            config_hash="abc123" * 10 + "abcd",
            banned_lots={"LOT-BASE-01": "TEMP_EXCURSION_AUDIT"},
            circuit_open=False,
            updated_at=1234.5,
        )
        self.gate.apply_policy_snapshot(snapshot)
        dec = self.gate.evaluate_lot(_base_lot(), reference_ts=2000)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.primary_reason, "REGISTRY_LOT_BANNED")
        self.assertEqual(dec.policy_revision, 7)
        self.assertEqual(dec.config_hash, snapshot.config_hash)

    def test_circuit_breaker_open_overrides_compliant_lot(self) -> None:
        """Verify CIRCUIT_BREAKER_OPEN takes top precedence when circuit_open is True."""
        snapshot = BanPolicySnapshot(
            revision=9,
            config_hash="f" * 64,
            banned_lots={},
            circuit_open=True,
            updated_at=2000.0,
        )
        self.gate.apply_policy_snapshot(snapshot)
        dec = self.gate.evaluate_lot(_base_lot(), reference_ts=2000)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.primary_reason, "CIRCUIT_BREAKER_OPEN")

    def test_filter_lots_and_summarize_decisions(self) -> None:
        """Verify batch partition into eligible vs blocked and GateBatchSummary counts."""
        lots = [
            _base_lot(lot_id="L-OK", valid_from_ts=1000, expiry_ts=5000),
            _base_lot(lot_id="L-WARN", valid_from_ts=1000, expiry_ts=2200),
            _base_lot(lot_id="L-EXP", valid_from_ts=1000, expiry_ts=2000),
        ]
        decisions, eligible, blocked = self.gate.filter_lots(lots, reference_ts=2000)
        summary = self.gate.summarize_decisions(list(decisions.values()))
        self.assertEqual([l.lot_id for l in eligible], ["L-OK", "L-WARN"])
        self.assertEqual([b.lot_id for b in blocked], ["L-EXP"])
        self.assertEqual(summary.near_expiry_count, 1)
        self.assertEqual(summary.blocked_by_reason, {"LOT_EXPIRED": 1})
