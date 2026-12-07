"""Regression tests for the five requested retrieval behaviours:

1. Scenario-aware fused ranking trade-off (ROUTINE FEFO vs EMERGENCY stability).
2. Post-gate remaining shelf life and open-vial usable duration influencing rank.
3. Low-exposure (IPS) weighting guarded by expiry and spec fit (no distortion).
4. Catalog index refresh invalidates the stale lexicon's rejection of new aliases.
5. Garbled queries matching only an analyzer model are still OOD-rejected.
"""

from __future__ import annotations

import json
import math
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ivd_kit_recall.assay_query_encoder.contracts import (
    SCENARIO_EMERGENCY,
    SCENARIO_NEUTRAL,
    SCENARIO_ROUTINE,
    ReagentLotRecord,
    normalize_usage_scenario,
    resolve_usage_scenario,
)
from ivd_kit_recall.reagent_ips_blender import (
    LotRankingFeatures,
    RankingPolicyConfig,
    guarded_ips_weight,
    rank_row_features,
    spec_alignment,
)
from ivd_kit_recall.reagent_ips_blender.ips_rank_blender import (
    compute_clipped_ips_weight,
)
from ivd_kit_recall.server import IvdPipelineEngine, create_http_server

REQUEST_TS = 1796428800
TNI_FULL_LOT = "LOT-CLIA-TNI-2601A"
TNI_SHORT_SMALL_LOT = "LOT-CLIA-TNI-2511Z"

TNI_PAYLOAD = {
    "request_id": "TNI-SCENE-TEST",
    "raw_query": "HS-CTNI 高敏肌钙蛋白I 100T serum",
    "analyzer": "Mindray CL-2000i",
    "channel_mode": "CLOSED",
    "sample_type": "serum",
    "desired_tests_per_kit": 100,
    "request_ts": REQUEST_TS,
    "top_k": 5,
}


def tni_payload(scenario: str | None = None, department: str | None = None) -> dict:
    payload = dict(TNI_PAYLOAD)
    if scenario is not None:
        payload["scenario"] = scenario
    if department is not None:
        payload["department"] = department
    return payload


def make_pair_lots() -> list[ReagentLotRecord]:
    """Two otherwise identical lots differing only in shelf/open-vial freshness."""
    common = {
        "assay_code": "HS-CTNI",
        "assay_name": "高敏肌钙蛋白I测定试剂盒",
        "methodology": "CLIA",
        "biomarkers": ["cTnI", "hs-cTnI", "肌钙蛋白I"],
        "tests_per_kit": 100,
        "sample_types": ["serum", "plasma"],
        "compatible_analyzers": ["Mindray CL-2000i"],
        "channel_mode": "CLOSED",
        "storage_mode": "REFRIGERATED_2_8C",
        "temp_min_c": 2.0,
        "temp_max_c": 8.0,
        "valid_from_ts": 1770000000,
        "excursion_records": [],
        "recalled": False,
        "exposure_propensity": 0.5,
        "stock_kits": 12,
    }
    short = ReagentLotRecord.from_dict(
        {
            **common,
            "lot_id": "LOT-EQ-SHORT",
            "sku_code": "SKU-EQ-SHORT",
            "expiry_ts": REQUEST_TS + 20 * 86400,
            "open_vial_hours_used": 90.0,
            "open_vial_hours_limit": 100.0,
        }
    )
    long = ReagentLotRecord.from_dict(
        {
            **common,
            "lot_id": "LOT-EQ-LONG",
            "sku_code": "SKU-EQ-LONG",
            "expiry_ts": REQUEST_TS + 300 * 86400,
            "open_vial_hours_used": 10.0,
            "open_vial_hours_limit": 720.0,
        }
    )
    return [short, long]


class TestUsageScenarioResolution(unittest.TestCase):
    """Scenario labels and department/query cues resolve to canonical modes."""

    def test_explicit_labels_normalize_to_canonical_codes(self) -> None:
        self.assertEqual(normalize_usage_scenario("ROUTINE"), SCENARIO_ROUTINE)
        self.assertEqual(normalize_usage_scenario("routine"), SCENARIO_ROUTINE)
        self.assertEqual(normalize_usage_scenario("常规"), SCENARIO_ROUTINE)
        self.assertEqual(normalize_usage_scenario("门诊"), SCENARIO_ROUTINE)
        self.assertEqual(normalize_usage_scenario("fefo"), SCENARIO_ROUTINE)
        self.assertEqual(normalize_usage_scenario("EMERGENCY"), SCENARIO_EMERGENCY)
        self.assertEqual(normalize_usage_scenario("emergency"), SCENARIO_EMERGENCY)
        self.assertEqual(normalize_usage_scenario("急诊"), SCENARIO_EMERGENCY)
        self.assertEqual(normalize_usage_scenario("抢救"), SCENARIO_EMERGENCY)
        self.assertEqual(normalize_usage_scenario("neutral"), SCENARIO_NEUTRAL)
        self.assertEqual(normalize_usage_scenario(""), "")

    def test_department_and_query_cues_resolve(self) -> None:
        self.assertEqual(
            resolve_usage_scenario(None, department="急诊检验科"), SCENARIO_EMERGENCY
        )
        self.assertEqual(
            resolve_usage_scenario(None, department="常规生化室"), SCENARIO_ROUTINE
        )
        self.assertEqual(
            resolve_usage_scenario(None, department="临床检验科"), SCENARIO_NEUTRAL
        )
        self.assertEqual(
            resolve_usage_scenario(None, raw_query="急诊抢救 HS-CTNI"),
            SCENARIO_EMERGENCY,
        )
        # An explicit concrete code overrides department cues.
        self.assertEqual(
            resolve_usage_scenario("ROUTINE", department="急诊检验科"), SCENARIO_ROUTINE
        )
        # An auto label falls through to contextual cues.
        self.assertEqual(
            resolve_usage_scenario("auto", department="急诊检验科"), SCENARIO_EMERGENCY
        )


class TestCanonicalTniScenarioTradeoff(unittest.TestCase):
    """The shipped TNI pair (near-expiry 50T low-exposure pack vs 100T full pack)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.engine = IvdPipelineEngine(db_path=self.tmp / "scenario.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _candidates_by_id(self, payload: dict) -> dict[str, dict]:
        result = self.engine.execute_recall(payload)
        self.assertEqual(result["blend_result"]["status"], "OK", result["blend_result"])
        return {c["lot_id"]: c for c in result["blend_result"]["candidates"]}

    def test_neutral_default_keeps_spec_full_pack_first_and_guards_ips(self) -> None:
        """Without scene cues the anti-distortion guard restores the fitting full pack."""
        result = self.engine.execute_recall(tni_payload())
        blend = result["blend_result"]
        self.assertEqual(blend["candidates"][0]["lot_id"], TNI_FULL_LOT)
        by_id = {c["lot_id"]: c for c in blend["candidates"]}
        small = by_id[TNI_SHORT_SMALL_LOT]
        full = by_id[TNI_FULL_LOT]

        # The low-exposure boost of the near-expiry 50T pack is visibly damped.
        self.assertLess(small["ips_weight"], small["raw_ips_weight"])
        self.assertGreater(small["raw_ips_weight"], 1.4)
        self.assertLess(small["spec_fit"], 0.6)  # 50T vs desired 100T
        self.assertLess(small["shelf_health"], 0.25)  # ~18 days vs 120d horizon
        # The exact-spec long-dated full pack keeps the unguarded IPS weight.
        self.assertEqual(full["spec_fit"], 1.0)
        self.assertEqual(full["shelf_health"], 1.0)
        self.assertAlmostEqual(full["ips_weight"], full["raw_ips_weight"], places=6)
        self.assertEqual(full["usage_scenario"], SCENARIO_NEUTRAL)
        for key in ("freshness_score", "shelf_health", "open_health", "scene_adjustment"):
            self.assertIn(key, full)
        # Raw post-gate time quantities are carried onto the candidate.
        self.assertAlmostEqual(small["remaining_shelf_seconds"], 1798000000 - REQUEST_TS, places=1)
        self.assertAlmostEqual(small["open_vial_remaining_hours"], 312.0, places=1)
        self.assertAlmostEqual(full["remaining_shelf_seconds"], 1812000000 - REQUEST_TS, places=1)
        self.assertAlmostEqual(full["open_vial_remaining_hours"], 660.0, places=1)

    def test_routine_scenario_fefo_promotes_short_dated_batch(self) -> None:
        """ROUTINE/常规 scene: short-expiry batch first to reduce waste (FEFO)."""
        by_id = self._candidates_by_id(tni_payload(scenario=SCENARIO_ROUTINE))
        ordered = self.engine.execute_recall(tni_payload(scenario=SCENARIO_ROUTINE))[
            "blend_result"
        ]["candidates"]
        self.assertEqual(ordered[0]["lot_id"], TNI_SHORT_SMALL_LOT)
        self.assertEqual(ordered[1]["lot_id"], TNI_FULL_LOT)
        self.assertEqual(by_id[TNI_SHORT_SMALL_LOT]["usage_scenario"], SCENARIO_ROUTINE)
        self.assertGreater(
            by_id[TNI_SHORT_SMALL_LOT]["scene_adjustment"],
            by_id[TNI_FULL_LOT]["scene_adjustment"],
        )
        # The small pack still cannot win via an unguarded IPS boost.
        self.assertLess(
            by_id[TNI_SHORT_SMALL_LOT]["ips_weight"],
            by_id[TNI_SHORT_SMALL_LOT]["raw_ips_weight"],
        )

    def test_routine_department_keyword_triggers_fefo(self) -> None:
        result = self.engine.execute_recall(
            tni_payload(department="常规生化室")
        )
        self.assertEqual(result["query"]["usage_scenario"], SCENARIO_ROUTINE)
        self.assertEqual(
            result["blend_result"]["candidates"][0]["lot_id"], TNI_SHORT_SMALL_LOT
        )

    def test_emergency_scenario_prefers_stable_spec_full_pack(self) -> None:
        """EMERGENCY scene: long-dated spec-exact pack avoids frequent lot switches/QC."""
        for scenario in (SCENARIO_EMERGENCY, "emergency", "急诊"):
            result = self.engine.execute_recall(tni_payload(scenario=scenario))
            self.assertEqual(result["query"]["usage_scenario"], SCENARIO_EMERGENCY)
            self.assertEqual(
                result["blend_result"]["candidates"][0]["lot_id"],
                TNI_FULL_LOT,
                msg=f"scenario label {scenario!r} should rank the full pack first",
            )
        dept_result = self.engine.execute_recall(
            tni_payload(department="急诊检验科")
        )
        self.assertEqual(dept_result["query"]["usage_scenario"], SCENARIO_EMERGENCY)
        self.assertEqual(
            dept_result["blend_result"]["candidates"][0]["lot_id"], TNI_FULL_LOT
        )


class TestFreshnessFactorsDriveEqualMatchOrder(unittest.TestCase):
    """Remaining shelf life and open-vial duration both enter the rank policy."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.engine = IvdPipelineEngine(db_path=self.tmp / "fresh.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gate_decision_exposes_remaining_open_vial_hours(self) -> None:
        lots = {lot.lot_id: lot for lot in self.engine.catalog_lots}
        query = self.engine.encoder.encode_request(tni_payload())
        small = self.engine.coldchain_gate.evaluate_lot(
            lots[TNI_SHORT_SMALL_LOT], query=query, reference_ts=REQUEST_TS
        )
        full = self.engine.coldchain_gate.evaluate_lot(
            lots[TNI_FULL_LOT], query=query, reference_ts=REQUEST_TS
        )
        self.assertIsNotNone(small.open_vial_remaining_hours)
        self.assertAlmostEqual(small.open_vial_remaining_hours, 336.0 - 24.0)
        self.assertAlmostEqual(full.open_vial_remaining_hours, 672.0 - 12.0)
        self.assertEqual(small.remaining_shelf_seconds, 1798000000 - REQUEST_TS)
        decision_dict = small.to_dict()
        self.assertIn("open_vial_remaining_hours", decision_dict)

    def test_policy_adjustment_responds_to_both_freshness_dimensions(self) -> None:
        cfg = RankingPolicyConfig()
        short = LotRankingFeatures(
            lot_id="S", remaining_shelf_seconds=20 * 86400,
            open_vial_remaining_hours=10.0, open_vial_limit_hours=720.0,
            tests_per_kit=100, stock_kits=12,
        )
        long = LotRankingFeatures(
            lot_id="L", remaining_shelf_seconds=300 * 86400,
            open_vial_remaining_hours=710.0, open_vial_limit_hours=720.0,
            tests_per_kit=100, stock_kits=12,
        )
        short_rou = rank_row_features(
            short, 100, None, None, SCENARIO_ROUTINE, cfg
        )
        long_rou = rank_row_features(
            long, 100, None, None, SCENARIO_ROUTINE, cfg
        )
        self.assertGreater(short_rou["scene_adjustment"], long_rou["scene_adjustment"])
        self.assertLess(short_rou["shelf_health"], long_rou["shelf_health"])
        self.assertLess(short_rou["open_health"], long_rou["open_health"])

        short_eme = rank_row_features(
            short, 100, None, None, SCENARIO_EMERGENCY, cfg
        )
        long_eme = rank_row_features(
            long, 100, None, None, SCENARIO_EMERGENCY, cfg
        )
        self.assertGreater(long_eme["scene_adjustment"], short_eme["scene_adjustment"])

        # Open-vial duration alone moves the factor even with identical shelf life.
        only_open_low = LotRankingFeatures(
            lot_id="O1", remaining_shelf_seconds=100 * 86400,
            open_vial_remaining_hours=20.0, open_vial_limit_hours=720.0,
        )
        only_open_high = LotRankingFeatures(
            lot_id="O2", remaining_shelf_seconds=100 * 86400,
            open_vial_remaining_hours=600.0, open_vial_limit_hours=720.0,
        )
        low_f = rank_row_features(only_open_low, None, None, None, SCENARIO_NEUTRAL, cfg)
        high_f = rank_row_features(only_open_high, None, None, None, SCENARIO_NEUTRAL, cfg)
        self.assertLess(low_f["open_health"], high_f["open_health"])
        self.assertLess(low_f["freshness_score"], high_f["freshness_score"])

    def test_equally_matched_pair_flips_order_by_scenario(self) -> None:
        pair = make_pair_lots()
        base = {
            "request_id": "EQ-PAIR",
            "raw_query": "HS-CTNI cTnI 100T serum",
            "analyzer": "Mindray CL-2000i",
            "channel_mode": "CLOSED",
            "sample_type": "serum",
            "desired_tests_per_kit": 100,
            "request_ts": REQUEST_TS,
            "top_k": 5,
        }
        routine = self.engine.execute_recall(
            {**base, "scenario": SCENARIO_ROUTINE}, lots_override=pair
        )
        emergency = self.engine.execute_recall(
            {**base, "scenario": SCENARIO_EMERGENCY}, lots_override=pair
        )
        neutral = self.engine.execute_recall(
            {**base, "scenario": SCENARIO_NEUTRAL}, lots_override=pair
        )
        self.assertEqual(
            routine["blend_result"]["candidates"][0]["lot_id"], "LOT-EQ-SHORT"
        )
        self.assertEqual(
            emergency["blend_result"]["candidates"][0]["lot_id"], "LOT-EQ-LONG"
        )
        self.assertEqual(
            neutral["blend_result"]["candidates"][0]["lot_id"], "LOT-EQ-LONG"
        )


class TestIpsAlignmentGuard(unittest.TestCase):
    """The low-exposure IPS lift must account for expiry and spec fit."""

    def test_spec_alignment_curve(self) -> None:
        self.assertEqual(spec_alignment(100, 100), 1.0)
        self.assertAlmostEqual(spec_alignment(50, 100), math.exp(-1.0), places=9)
        self.assertEqual(spec_alignment(100, None), 1.0)
        self.assertEqual(spec_alignment(None, 100), 1.0)

    def test_guarded_weight_damps_near_expiry_small_pack_lift(self) -> None:
        cfg = RankingPolicyConfig()
        raw = compute_clipped_ips_weight(0.14, min_propensity=0.05, max_propensity=0.98)
        self.assertGreater(raw, 1.4)
        distorted = guarded_ips_weight(
            raw, spec_fit=math.exp(-1.0), shelf_health_value=0.15, config=cfg
        )
        aligned = guarded_ips_weight(
            raw, spec_fit=1.0, shelf_health_value=1.0, config=cfg
        )
        self.assertLess(distorted, raw)
        self.assertLess(distorted, 1.3)
        self.assertAlmostEqual(aligned, raw, places=9)
        # Guarded weight stays a valid positive IPS factor.
        self.assertGreater(distorted, 1.0)


class TestCatalogAliasRefresh(unittest.TestCase):
    """After a catalog index update, newly published aliases must be recognised."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.alias = "zxq-newalias-5566"
        self.v1 = self.tmp / "catalog_v1.json"
        self.v2 = self.tmp / "catalog_v2.json"
        lot = {
            "lot_id": "LOT-ALIAS-TARGET",
            "sku_code": "SKU-ALIAS-TARGET",
            "assay_code": "ALIAS-TEST",
            "assay_name": "别名刷新验证试剂盒",
            "methodology": "CLIA",
            "biomarkers": ["旧标志物甲"],
            "tests_per_kit": 100,
            "sample_types": ["serum"],
            "compatible_analyzers": ["Mindray CL-2000i"],
            "channel_mode": "CLOSED",
            "temp_min_c": 2.0,
            "temp_max_c": 8.0,
            "valid_from_ts": 1770000000,
            "expiry_ts": 1820000000,
            "open_vial_hours_used": 1.0,
            "open_vial_hours_limit": 480.0,
            "excursion_records": [],
            "recalled": False,
            "exposure_propensity": 0.5,
            "stock_kits": 5,
        }
        self.v1.write_text(
            json.dumps({"reference_ts": REQUEST_TS, "lots": [lot]}, ensure_ascii=False),
            encoding="utf-8",
        )
        updated = {**lot, "aliases": [self.alias], "biomarkers": ["旧标志物甲", self.alias]}
        self.v2.write_text(
            json.dumps({"reference_ts": REQUEST_TS, "lots": [updated]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.payload = {
            "request_id": "ALIAS-REFRESH",
            "raw_query": self.alias,
            "analyzer": "Mindray CL-2000i",
            "channel_mode": "CLOSED",
            "request_ts": REQUEST_TS,
            "top_k": 5,
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stale_lexicon_rejects_new_alias_until_reindex_then_hits_project(self) -> None:
        engine = IvdPipelineEngine(db_path=self.tmp / "alias.db", catalog_path=self.v1)

        before = engine.encoder.encode_request(self.payload)
        self.assertNotIn("ALIAS-TEST", before.assay_codes)
        res_before = engine.execute_recall(self.payload)
        # The unknown alias with only an analyzer model match is OOD under the
        # stale vocabulary/index state.
        self.assertEqual(res_before["blend_result"]["status"], "OOD_REJECTED")

        reloaded = engine.reload_catalog(self.v2)
        self.assertEqual(reloaded, 1)
        self.assertEqual(
            engine.encoder.catalog_alias_map.get(self.alias), "ALIAS-TEST"
        )
        after_encoded = engine.encoder.encode_request(self.payload)
        self.assertIn("ALIAS-TEST", after_encoded.assay_codes)

        res_after = engine.execute_recall(self.payload)
        self.assertEqual(res_after["blend_result"]["status"], "OK")
        self.assertEqual(
            res_after["blend_result"]["candidates"][0]["lot_id"], "LOT-ALIAS-TARGET"
        )
        self.assertFalse(res_after["blend_result"]["ood_rejected"])

    def test_fresh_engine_on_updated_catalog_hits_new_alias(self) -> None:
        engine = IvdPipelineEngine(db_path=self.tmp / "alias_fresh.db", catalog_path=self.v2)
        encoded = engine.encoder.encode_request(self.payload)
        self.assertIn("ALIAS-TEST", encoded.assay_codes)
        result = engine.execute_recall(self.payload)
        self.assertEqual(result["blend_result"]["status"], "OK")
        self.assertEqual(
            result["blend_result"]["candidates"][0]["lot_id"], "LOT-ALIAS-TARGET"
        )


class TestAnalyzerOnlyGarbleRejected(unittest.TestCase):
    """Garbled queries that only match an analyzer model must remain OOD."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.engine = IvdPipelineEngine(db_path=self.tmp / "garble.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_garble_with_real_analyzer_model_is_rejected(self) -> None:
        payload = {
            "request_id": "GARBLE-ANALYZER-ONLY",
            "raw_query": "zxqw_plugh_999 未知外源乱码",
            "analyzer": "Mindray CL-2000i",
            "channel_mode": "CLOSED",
            "request_ts": REQUEST_TS,
            "top_k": 5,
        }
        result = self.engine.execute_recall(payload)
        blend = result["blend_result"]
        self.assertEqual(blend["status"], "OOD_REJECTED")
        self.assertTrue(blend["ood_rejected"])
        self.assertIn("ANALYZER_ONLY", blend["degraded_reason"])
        self.assertEqual(blend["candidates"], [])

    def test_known_degraded_gibberish_still_rejected(self) -> None:
        payload = {
            "request_id": "GARBLE-MASSPEC",
            "department": "质谱特检组",
            "raw_query": "XYZZY_QUANTUM_FLUX_999 未知外源靶标",
            "analyzer": "MassSpec-X9",
            "channel_mode": "OPEN",
            "sample_type": "csf",
            "desired_tests_per_kit": 24,
            "request_ts": REQUEST_TS,
            "top_k": 5,
        }
        result = self.engine.execute_recall(payload)
        self.assertEqual(result["blend_result"]["status"], "OOD_REJECTED")
        self.assertTrue(result["blend_result"]["ood_rejected"])

    def test_real_alias_with_same_analyzer_is_not_rejected(self) -> None:
        result = self.engine.execute_recall(tni_payload())
        self.assertEqual(result["blend_result"]["status"], "OK")
        self.assertFalse(result["blend_result"]["ood_rejected"])


class TestHttpScenarioAndCatalogReloadEndpoint(unittest.TestCase):
    """HTTP layer passes scenario through and exposes catalog reload."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.server, self.engine = create_http_server(
            host="127.0.0.1", port=0, db_path=self.tmp / "http.db"
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # pragma: no cover - defensive
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_emergency_scenario_and_catalog_reload(self) -> None:
        status, rec = self._post(
            "/api/v1/ivd/recall",
            {**tni_payload(), "scenario": "emergency"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(rec["blend_result"]["candidates"][0]["lot_id"], TNI_FULL_LOT)
        self.assertEqual(rec["query"]["usage_scenario"], "EMERGENCY")

        catalog = {
            "reference_ts": REQUEST_TS,
            "lots": [
                {
                    "lot_id": "LOT-HTTP-ALIAS",
                    "sku_code": "SKU-HTTP-ALIAS",
                    "assay_code": "HTTP-ALIAS",
                    "assay_name": "HTTP别名试剂盒",
                    "methodology": "CLIA",
                    "biomarkers": ["httpmarker"],
                    "aliases": ["http-new-alias-314"],
                    "tests_per_kit": 48,
                    "sample_types": ["serum"],
                    "compatible_analyzers": ["Mindray CL-2000i"],
                    "channel_mode": "CLOSED",
                    "temp_min_c": 2.0,
                    "temp_max_c": 8.0,
                    "valid_from_ts": 1770000000,
                    "expiry_ts": 1820000000,
                    "open_vial_hours_used": 0.0,
                    "open_vial_hours_limit": 480.0,
                    "excursion_records": [],
                    "recalled": False,
                    "exposure_propensity": 0.5,
                    "stock_kits": 3,
                }
            ],
        }
        catalog_path = self.tmp / "http_catalog.json"
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

        status, reload_res = self._post(
            "/api/v1/ivd/catalog/reload", {"catalog_path": str(catalog_path)}
        )
        self.assertEqual(status, 200)
        self.assertEqual(reload_res["reloaded_lots"], 1)
        self.assertGreaterEqual(reload_res["alias_vocab_size"], 1)

        status, rec2 = self._post(
            "/api/v1/ivd/recall",
            {
                "request_id": "HTTP-ALIAS-Q",
                "raw_query": "http-new-alias-314",
                "analyzer": "Mindray CL-2000i",
                "channel_mode": "CLOSED",
                "request_ts": REQUEST_TS,
                "top_k": 5,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(rec2["blend_result"]["status"], "OK")
        self.assertEqual(
            rec2["blend_result"]["candidates"][0]["lot_id"], "LOT-HTTP-ALIAS"
        )


if __name__ == "__main__":
    unittest.main()
