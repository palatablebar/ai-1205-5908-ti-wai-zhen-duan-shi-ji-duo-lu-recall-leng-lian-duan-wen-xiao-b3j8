"""Unit tests for reagent_ips_blender including , , , ."""

from __future__ import annotations

import math
import unittest

from ivd_kit_recall.analyzer_vec_recall.contracts import VectorRecallHit
from ivd_kit_recall.assay_query_encoder import AssayQueryEncoderService
from ivd_kit_recall.biomarker_lex_recall.contracts import LexicalRecallHit
from ivd_kit_recall.coldchain_expiry_gate.contracts import LotGateDecision
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot
from ivd_kit_recall.reagent_ips_blender import (
    IpsBlenderConfig,
    ReagentIpsBlenderService,
)
from ivd_kit_recall.reagent_ips_blender.ips_rank_blender import (
    compute_clipped_ips_weight,
    stable_log_sum_exp,
    stable_softmax,
)


def _pass_decision(lot_id: str) -> LotGateDecision:
    return LotGateDecision(
        lot_id=lot_id,
        sku_code=f"SKU-{lot_id}",
        allowed=True,
        block_dispatch=False,
        primary_reason="PASS",
        triggered_rules=(),
        near_expiry_warning=False,
        remaining_shelf_seconds=100000,
        policy_revision=1,
        config_hash="0" * 64,
        detail_message="OK",
    )


def _blocked_decision(lot_id: str, reason: str = "COLDCHAIN_BREAK") -> LotGateDecision:
    return LotGateDecision(
        lot_id=lot_id,
        sku_code=f"SKU-{lot_id}",
        allowed=False,
        block_dispatch=True,
        primary_reason=reason,
        triggered_rules=(reason,),
        near_expiry_warning=False,
        remaining_shelf_seconds=0,
        policy_revision=1,
        config_hash="0" * 64,
        detail_message=f"Blocked by {reason}",
    )


class TestReagentIpsBlender(unittest.TestCase):
    """Tests for IPS debiasing, stable LogSumExp/Softmax, empty recall, and OOD gate."""

    def setUp(self) -> None:
        self.encoder = AssayQueryEncoderService()
        self.service = ReagentIpsBlenderService(IpsBlenderConfig())

    def test_stable_log_sum_exp_and_softmax_avoid_overflow(self) -> None:
        """Extreme logits (1000.0, -1000.0) compute finite LSE and softmax sums to 1."""
        extreme = [1000.0, 999.0, -1000.0]
        lse = stable_log_sum_exp(extreme)
        probs = stable_softmax(extreme, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(lse, 1000.0 + math.log(1.0 + math.exp(-1.0)), places=6)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertGreater(probs[0], probs[1])
        self.assertEqual(probs[2], 0.0)
        with self.assertRaises(ValueError):
            stable_softmax([1.0, 2.0], temperature=0.0)

    def test_empty_hit_and_all_blocked_protection(self) -> None:
        """Empty channel hits or 100% gate-blocked lots return EMPTY_RECALL cleanly."""
        empty_q = self.encoder.encode_request({"request_id": "E1", "raw_query": "   "})
        res_empty = self.service.blend_candidates(empty_q, [], [], {})
        self.assertEqual(res_empty.status, "EMPTY_RECALL")
        self.assertEqual(len(res_empty.candidates), 0)

        normal_q = self.encoder.encode_request({"request_id": "E2", "raw_query": "HS-CTNI"})
        lex = [LexicalRecallHit("LOT-BAD", "SKU-1", "HS-CTNI", 3.5, ("hs-ctni",), 1, 0.5)]
        res_blocked = self.service.blend_candidates(
            normal_q, lex, [], {"LOT-BAD": _blocked_decision("LOT-BAD")}
        )
        self.assertEqual(res_blocked.status, "EMPTY_RECALL")
        self.assertEqual(len(res_blocked.quarantine_lots), 1)
        self.assertEqual(res_blocked.quarantine_lots[0]["lot_id"], "LOT-BAD")

    def test_temperature_calibration_and_ood_rejection(self) -> None:
        """Temperature scaling smooths probs and weak unknown OOD query is rejected."""
        diag_cool = self.service.calibrate_logits([3.0, 1.0], temperature=0.5)
        diag_warm = self.service.calibrate_logits([3.0, 1.0], temperature=3.0)
        self.assertGreater(diag_cool["max_probability"], diag_warm["max_probability"])

        ood_q = self.encoder.encode_request(
            {"request_id": "OOD-1", "raw_query": "XYZZY_QUANTUM_999", "analyzer": "MassSpec"}
        )
        weak_vec = [VectorRecallHit("LOT-GLU", "SKU-G", "GLU-HK", 0.08, 0.08, True, False, 1, 0.8)]
        res = self.service.blend_candidates(
            ood_q, [], weak_vec, {"LOT-GLU": _pass_decision("LOT-GLU")}
        )
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.status, "OOD_REJECTED")
        self.assertEqual(len(res.candidates), 0)

    def test_clipped_ips_debiasing_and_rrf_quantile_blend(self) -> None:
        """Clipped IPS bounds rare propensity lift and promotes rare equivalent lot."""
        tiny_w = compute_clipped_ips_weight(1e-9, min_propensity=0.05, max_propensity=0.98)
        floor_w = compute_clipped_ips_weight(0.05, min_propensity=0.05, max_propensity=0.98)
        self.assertTrue(math.isfinite(tiny_w))
        self.assertAlmostEqual(tiny_w, floor_w, places=9)

        query = self.encoder.encode_request({"request_id": "IPS-1", "raw_query": "HS-CTNI 100T"})
        lex = [
            LexicalRecallHit("LOT-COMMON", "SKU-C", "HS-CTNI", 4.0, ("hs-ctni",), 1, 0.90),
            LexicalRecallHit("LOT-RARE", "SKU-R", "HS-CTNI", 3.9, ("hs-ctni",), 2, 0.08),
        ]
        vec = [
            VectorRecallHit("LOT-COMMON", "SKU-C", "HS-CTNI", 0.72, 0.95, True, True, 1, 0.90),
            VectorRecallHit("LOT-RARE", "SKU-R", "HS-CTNI", 0.70, 0.93, True, True, 2, 0.08),
        ]
        decisions = {"LOT-COMMON": _pass_decision("LOT-COMMON"), "LOT-RARE": _pass_decision("LOT-RARE")}
        res = self.service.blend_candidates(query, lex, vec, decisions)
        self.assertEqual(res.status, "OK")
        self.assertEqual(res.candidates[0].lot_id, "LOT-RARE")
        self.assertGreater(res.candidates[0].ips_weight, res.candidates[1].ips_weight)

    def test_circuit_open_snapshot_suspends_dispatch(self) -> None:
        """Syncing circuit_open snapshot sets CIRCUIT_OPEN_BLOCKED and config_hash."""
        snap = BanPolicySnapshot(
            revision=4,
            config_hash="d" * 64,
            banned_lots={},
            circuit_open=True,
            updated_at=100.0,
        )
        self.service.apply_policy_snapshot(snap)
        query = self.encoder.encode_request({"request_id": "CB-1", "raw_query": "HS-CTNI"})
        lex = [LexicalRecallHit("LOT-1", "SKU-1", "HS-CTNI", 4.0, ("hs-ctni",), 1, 0.5)]
        res = self.service.blend_candidates(query, lex, [], {"LOT-1": _pass_decision("LOT-1")})
        self.assertEqual(res.status, "CIRCUIT_OPEN_BLOCKED")
        self.assertEqual(res.config_hash, "d" * 64)
        self.assertEqual(res.policy_revision, 4)

    def test_summarize_result_and_update_config(self) -> None:
        """Verify summarize_result telemetry and update_config preserving snapshot."""
        snap = BanPolicySnapshot(3, "e" * 64, {}, False, 10.0)
        self.service.apply_policy_snapshot(snap)
        self.service.update_config({"temperature": 1.5, "rrf_k": 40})
        self.assertEqual(self.service.active_config_hash, "e" * 64)
        query = self.encoder.encode_request({"request_id": "SUM-1", "raw_query": "HS-CTNI"})
        lex = [LexicalRecallHit("LOT-1", "SKU-1", "HS-CTNI", 4.0, ("hs-ctni",), 1, 0.5)]
        vec = [VectorRecallHit("LOT-1", "SKU-1", "HS-CTNI", 0.8, 1.0, True, True, 1, 0.5)]
        res = self.service.blend_candidates(query, lex, vec, {"LOT-1": _pass_decision("LOT-1")})
        summary = self.service.summarize_result(res)
        self.assertEqual(summary["top_lot_id"], "LOT-1")
        self.assertEqual(summary["policy_revision"], 3)
