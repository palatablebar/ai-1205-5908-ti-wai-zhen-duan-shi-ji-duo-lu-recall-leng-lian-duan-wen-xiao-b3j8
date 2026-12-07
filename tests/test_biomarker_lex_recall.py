"""Unit tests for biomarker_lex_recall module."""

from __future__ import annotations

import unittest

from ivd_kit_recall.assay_query_encoder import (
    AssayQueryEncoderService,
    ReagentLotRecord,
)
from ivd_kit_recall.biomarker_lex_recall import (
    BiomarkerLexRecallService,
    Bm25Config,
)


def _sample_lots() -> list[ReagentLotRecord]:
    return [
        ReagentLotRecord.from_dict(
            {
                "lot_id": "LOT-TNI-1",
                "sku_code": "SKU-TNI-100T",
                "assay_code": "HS-CTNI",
                "assay_name": "高敏肌钙蛋白I测定试剂盒",
                "methodology": "CLIA",
                "biomarkers": ["cTnI", "hs-cTnI", "肌钙蛋白I"],
                "tests_per_kit": 100,
                "sample_types": ["serum", "plasma"],
                "compatible_analyzers": ["Mindray CL-2000i"],
                "channel_mode": "CLOSED",
                "exposure_propensity": 0.75,
            }
        ),
        ReagentLotRecord.from_dict(
            {
                "lot_id": "LOT-PCT-1",
                "sku_code": "SKU-PCT-50T",
                "assay_code": "PCT-QUANT",
                "assay_name": "降钙素原定量检测试剂盒",
                "methodology": "CLIA",
                "biomarkers": ["PCT", "降钙素原"],
                "tests_per_kit": 50,
                "sample_types": ["serum", "plasma"],
                "compatible_analyzers": ["Mindray CL-2000i"],
                "channel_mode": "CLOSED",
                "exposure_propensity": 0.30,
            }
        ),
        ReagentLotRecord.from_dict(
            {
                "lot_id": "LOT-HBV-1",
                "sku_code": "SKU-HBV-48T",
                "assay_code": "HBV-DNA",
                "assay_name": "乙型肝炎病毒核酸定量试剂盒",
                "methodology": "PCR",
                "biomarkers": ["HBV-DNA", "乙肝病毒核酸"],
                "tests_per_kit": 48,
                "sample_types": ["plasma"],
                "compatible_analyzers": ["ABI 7500"],
                "channel_mode": "OPEN",
                "exposure_propensity": 0.12,
            }
        ),
    ]


class TestBiomarkerLexRecall(unittest.TestCase):
    """Independent tests for BM25 sparse biomarker and assay-code retrieval."""

    def setUp(self) -> None:
        self.encoder = AssayQueryEncoderService()
        self.service = BiomarkerLexRecallService(Bm25Config())
        self.lots = _sample_lots()
        self.service.index_lots(self.lots)

    def test_exact_assay_code_and_biomarker_ranks_first(self) -> None:
        """Verify HS-CTNI query ranks troponin lot #1 ahead of all others."""
        query = self.encoder.encode_request(
            {"request_id": "L1", "raw_query": "HS-CTNI 高敏肌钙蛋白I 100T serum"}
        )
        hits = self.service.recall(query)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0].lot_id, "LOT-TNI-1")
        self.assertEqual(hits[0].rank, 1)

    def test_chinese_biomarker_match_for_pct(self) -> None:
        """Verify Chinese biomarker query retrieves PCT kit cleanly."""
        query = self.encoder.encode_request(
            {"request_id": "L2", "raw_query": "降钙素原 50T"}
        )
        hits = self.service.recall(query)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0].lot_id, "LOT-PCT-1")

    def test_empty_query_returns_no_hits_without_error(self) -> None:
        """Verify empty query returns empty list safely."""
        query = self.encoder.encode_request({"request_id": "L3", "raw_query": "   "})
        hits = self.service.recall(query)
        self.assertEqual(hits, [])

    def test_unknown_terms_return_empty_hits(self) -> None:
        """Verify completely unseen tokens yield empty lexical hits."""
        query = self.encoder.encode_request(
            {"request_id": "L4", "raw_query": "XYZZY_QUANTUM_FLUX_999"}
        )
        hits = self.service.recall(query)
        self.assertEqual(hits, [])

    def test_batch_recall_and_explain_lot_match(self) -> None:
        """Verify recall_batch and explain_lot_match diagnostics."""
        q1 = self.encoder.encode_request({"request_id": "B1", "raw_query": "HBV-DNA 48T"})
        q2 = self.encoder.encode_request({"request_id": "B2", "raw_query": "PCT plasma"})
        batch = self.service.recall_batch([q1, q2])
        self.assertEqual(batch["B1"][0].lot_id, "LOT-HBV-1")
        self.assertEqual(batch["B2"][0].lot_id, "LOT-PCT-1")
        diag = self.service.explain_lot_match(q1, "LOT-HBV-1")
        self.assertTrue(diag["matched"])
        self.assertGreater(diag["bm25_score"], 0.0)

    def test_update_config_and_index_stats(self) -> None:
        """Verify index statistics and dynamic BM25 config updates."""
        stats = self.service.get_stats()
        self.assertEqual(stats.lot_count, 3)
        self.assertGreater(stats.vocab_size, 5)
        self.service.update_config({"k1": 1.8, "b": 0.6})
        self.assertEqual(self.service.config.k1, 1.8)
        self.assertEqual(self.service.get_stats().lot_count, 3)
