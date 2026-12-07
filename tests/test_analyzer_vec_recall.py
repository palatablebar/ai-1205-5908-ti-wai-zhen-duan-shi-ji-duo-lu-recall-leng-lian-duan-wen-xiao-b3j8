"""Unit tests for analyzer_vec_recall module."""

from __future__ import annotations

import unittest

from ivd_kit_recall.analyzer_vec_recall import (
    AnalyzerVecConfig,
    AnalyzerVecRecallService,
)
from ivd_kit_recall.assay_query_encoder import (
    AssayQueryEncoderService,
    ReagentLotRecord,
)


def _sample_analyzer_lots() -> list[ReagentLotRecord]:
    return [
        ReagentLotRecord.from_dict(
            {
                "lot_id": "LOT-MR-CLOSED",
                "sku_code": "SKU-MR-100T",
                "assay_code": "HS-CTNI",
                "assay_name": "肌钙蛋白I试剂盒",
                "methodology": "CLIA",
                "biomarkers": ["cTnI"],
                "tests_per_kit": 100,
                "sample_types": ["serum"],
                "compatible_analyzers": ["Mindray CL-2000i", "Mindray CL-6000i"],
                "channel_mode": "CLOSED",
            }
        ),
        ReagentLotRecord.from_dict(
            {
                "lot_id": "LOT-RC-CLOSED",
                "sku_code": "SKU-RC-100T",
                "assay_code": "HS-CTNI",
                "assay_name": "肌钙蛋白I电化学发光试剂盒",
                "methodology": "CLIA",
                "biomarkers": ["cTnI"],
                "tests_per_kit": 100,
                "sample_types": ["serum"],
                "compatible_analyzers": ["Roche cobas e801"],
                "channel_mode": "CLOSED",
            }
        ),
        ReagentLotRecord.from_dict(
            {
                "lot_id": "LOT-ABI-OPEN",
                "sku_code": "SKU-ABI-48T",
                "assay_code": "HBV-DNA",
                "assay_name": "乙肝病毒核酸定量试剂盒",
                "methodology": "PCR",
                "biomarkers": ["HBV-DNA"],
                "tests_per_kit": 48,
                "sample_types": ["plasma"],
                "compatible_analyzers": ["ABI 7500", "SLAN-96P"],
                "channel_mode": "OPEN",
            }
        ),
    ]


class TestAnalyzerVecRecall(unittest.TestCase):
    """Independent tests for dense instrument compatibility and channel-mode recall."""

    def setUp(self) -> None:
        self.encoder = AssayQueryEncoderService()
        self.service = AnalyzerVecRecallService(AnalyzerVecConfig())
        self.service.index_lots(_sample_analyzer_lots())

    def test_exact_analyzer_match_outranks_competing_instrument(self) -> None:
        """Verify Mindray CL-2000i request ranks LOT-MR-CLOSED ahead of Roche kit."""
        query = self.encoder.encode_request(
            {
                "request_id": "V1",
                "raw_query": "HS-CTNI 100T serum",
                "analyzer": "Mindray CL-2000i",
                "channel_mode": "CLOSED",
            }
        )
        hits = self.service.recall(query)
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(hits[0].lot_id, "LOT-MR-CLOSED")
        self.assertTrue(hits[0].analyzer_matched)
        self.assertTrue(hits[0].channel_compatible)

    def test_open_channel_pcr_recall_flags_channel_compatibility(self) -> None:
        """Verify OPEN channel request marks OPEN lots compatible and CLOSED incompatible."""
        query = self.encoder.encode_request(
            {
                "request_id": "V2",
                "raw_query": "HBV-DNA 48T plasma 开放通道",
                "analyzer": "ABI 7500",
                "channel_mode": "OPEN",
            }
        )
        hits = self.service.recall(query)
        self.assertEqual(hits[0].lot_id, "LOT-ABI-OPEN")
        self.assertTrue(hits[0].channel_compatible)
        for hit in hits:
            if hit.lot_id != "LOT-ABI-OPEN":
                self.assertFalse(hit.channel_compatible)

    def test_empty_query_returns_empty_vector_hits(self) -> None:
        """Verify empty query returns no vector recall hits."""
        query = self.encoder.encode_request({"request_id": "V3", "raw_query": ""})
        self.assertEqual(self.service.recall(query), [])

    def test_filter_compatible_analyzers_by_model_and_channel(self) -> None:
        """Verify filter_compatible_analyzers returns exact matching lot IDs."""
        roche_lots = self.service.filter_compatible_analyzers("Roche cobas e801", "CLOSED")
        open_lots = self.service.filter_compatible_analyzers("ABI 7500", "OPEN")
        self.assertEqual(roche_lots, ["LOT-RC-CLOSED"])
        self.assertEqual(open_lots, ["LOT-ABI-OPEN"])

    def test_index_stats_reports_closed_and_open_counts(self) -> None:
        """Verify index statistics accurately count closed vs open channel lots."""
        stats = self.service.get_stats()
        self.assertEqual(stats.lot_count, 3)
        self.assertEqual(stats.embedding_dim, 64)
        self.assertEqual(stats.closed_channel_lots, 2)
        self.assertEqual(stats.open_channel_lots, 1)

    def test_update_config_rebuilds_embeddings_with_new_dim(self) -> None:
        """Verify dynamic embedding dimension update preserves indexed lots."""
        self.service.update_config({"dim": 32, "analyzer_exact_bonus": 0.4})
        self.assertEqual(self.service.get_stats().embedding_dim, 32)
        query = self.encoder.encode_request(
            {"request_id": "V6", "raw_query": "cTnI", "analyzer": "Roche cobas e801"}
        )
        hits = self.service.recall(query)
        self.assertEqual(hits[0].lot_id, "LOT-RC-CLOSED")
