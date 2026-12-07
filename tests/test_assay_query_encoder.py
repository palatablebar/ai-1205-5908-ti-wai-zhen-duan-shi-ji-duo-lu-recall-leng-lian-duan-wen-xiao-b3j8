"""Unit tests for assay_query_encoder module."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ivd_kit_recall.assay_query_encoder import (
    AssayQueryEncoderService,
    AssayQueryInput,
    ReagentLotRecord,
)


class TestAssayQueryEncoder(unittest.TestCase):
    """Independent tests for assay query normalization, extraction, and lot loading."""

    def setUp(self) -> None:
        self.service = AssayQueryEncoderService()

    def test_encode_clia_troponin_query_extracts_code_tests_sample_channel(self) -> None:
        """Verify HS-CTNI alias, 100T test count, serum sample, and CLIA methodology."""
        encoded = self.service.encode_request(
            {
                "request_id": "REQ-01",
                "raw_query": "高敏肌钙蛋白I 100T 血清 封闭通道",
                "analyzer": "Mindray CL-2000i",
            }
        )
        self.assertIn("HS-CTNI", encoded.assay_codes)
        self.assertEqual(encoded.desired_tests_per_kit, 100)
        self.assertEqual(encoded.sample_type, "serum")
        self.assertEqual(encoded.channel_mode, "CLOSED")
        self.assertEqual(encoded.methodology, "CLIA")
        self.assertFalse(encoded.is_empty_query)

    def test_encode_pcr_open_channel_query_with_nfkc_normalization(self) -> None:
        """Verify full-width NFKC normalization and PCR open-channel inference."""
        encoded = self.service.encode_request(
            {
                "request_id": "REQ-02",
                "raw_query": "ＨＢＶ－ＤＮＡ 48T 血浆 开放通道",
                "analyzer": "ABI 7500",
            }
        )
        self.assertIn("HBV-DNA", encoded.assay_codes)
        self.assertEqual(encoded.desired_tests_per_kit, 48)
        self.assertEqual(encoded.sample_type, "plasma")
        self.assertEqual(encoded.channel_mode, "OPEN")
        self.assertEqual(encoded.methodology, "PCR")

    def test_encode_empty_query_sets_warning_and_empty_flag(self) -> None:
        """Verify whitespace-only query sets is_empty_query and parse warning."""
        encoded = self.service.encode_request(
            AssayQueryInput(request_id="REQ-EMPTY", raw_query="   \t\n  ")
        )
        self.assertTrue(encoded.is_empty_query)
        self.assertIn("EMPTY_RAW_QUERY", encoded.parse_warnings)
        self.assertEqual(encoded.sample_type, "unknown")

    def test_reagent_lot_from_dict_sanitizes_nan_and_negative_propensity(self) -> None:
        """Verify malformed temperature NaN, null tests_per_kit, and negative propensity."""
        lot = ReagentLotRecord.from_dict(
            {
                "lot_id": "LOT-DIRTY-99",
                "sku_code": "SKU-99",
                "assay_code": "alt-ifcc",
                "assay_name": "ALT测定试剂盒",
                "methodology": "BIO",
                "tests_per_kit": None,
                "temp_min_c": 2.0,
                "temp_max_c": "NaN",
                "exposure_propensity": -0.5,
            }
        )
        self.assertEqual(lot.assay_code, "ALT-IFCC")
        self.assertEqual(lot.tests_per_kit, 100)
        self.assertEqual(lot.temp_max_c, 8.0)
        self.assertEqual(lot.exposure_propensity, 0.5)
        self.assertIn("tests_per_kit", lot.malformed_fields)
        self.assertIn("temp_max_c", lot.malformed_fields)
        self.assertIn("exposure_propensity", lot.malformed_fields)

    def test_encode_batch_and_assess_completeness(self) -> None:
        """Verify batch encoding preserves order and reports completeness flags."""
        batch = self.service.encode_batch(
            [
                {"request_id": "R1", "raw_query": "PCT 50T plasma", "analyzer": "CL-2000i"},
                {"request_id": "R2", "raw_query": "未知词条"},
            ]
        )
        self.assertEqual(len(batch), 2)
        diag_1 = self.service.assess_query_completeness(batch[0])
        diag_2 = self.service.assess_query_completeness(batch[1])
        self.assertTrue(diag_1["has_assay_code"])
        self.assertTrue(diag_1["has_test_count"])
        self.assertFalse(diag_2["has_assay_code"])
        self.assertFalse(diag_2["has_analyzer"])

    def test_load_reagent_lots_and_summarize_catalog_from_json(self) -> None:
        """Verify loading JSON catalog and computing methodology/malformed summary."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lots.json"
            payload = {
                "reference_ts": 1796428800,
                "lots": [
                    {"lot_id": "L1", "assay_code": "PCT-QUANT", "methodology": "CLIA", "channel_mode": "CLOSED"},
                    {"lot_id": "L2", "assay_code": "ALT-IFCC", "methodology": "BIO", "channel_mode": "OPEN", "recalled": True},
                ],
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
            ref_ts, lots = self.service.load_reagent_lots(path)
            summary = self.service.summarize_catalog(lots)
            self.assertEqual(ref_ts, 1796428800)
            self.assertEqual(summary["total_lots"], 2)
            self.assertEqual(summary["recalled_lot_ids"], ["L2"])
