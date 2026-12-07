"""End-to-end integration tests for IVD kit recall workflow, CLI, and live HTTP server."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ivd_kit_recall.server import PROJECT_ROOT, IvdPipelineEngine, create_http_server


class TestEndToEndIvdRecall(unittest.TestCase):
    """End-to-end tests covering full pipeline, version broadcast, CLI, and HTTP API."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e_ivd.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _http_json(
        self,
        url: str,
        method: str = "GET",
        payload: dict | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_full_pipeline_ranks_compliant_kits_and_quarantines_broken_lots(self) -> None:
        """Verify end-to-end recall ranks compliant troponin kit #1 and isolates cold-chain/recalled lots."""
        engine = IvdPipelineEngine(db_path=self.db_path)
        res = engine.execute_recall(
            {
                "request_id": "E2E-TNI",
                "raw_query": "HS-CTNI 高敏肌钙蛋白I 100T serum",
                "analyzer": "Mindray CL-2000i",
                "channel_mode": "CLOSED",
                "sample_type": "serum",
                "desired_tests_per_kit": 100,
                "top_k": 5,
            }
        )
        blend = res["blend_result"]
        self.assertEqual(blend["status"], "OK")
        top_lots = [c["lot_id"] for c in blend["candidates"]]
        self.assertIn(blend["candidates"][0]["lot_id"], {"LOT-CLIA-TNI-2601A", "LOT-CLIA-TNI-2511Z"})
        self.assertIn("LOT-CLIA-TNI-2601A", top_lots[:2])
        quarantined_ids = {q["lot_id"]: q["primary_reason"] for q in res["trace"]["quarantine_orders"]}
        self.assertEqual(quarantined_ids.get("LOT-CLIA-TNI-2508X"), "COLDCHAIN_BREAK")
        self.assertEqual(quarantined_ids.get("LOT-PCR-MTB-2601R"), "LOT_RECALLED")

    def test_ban_propagation_across_three_downstream_modules(self) -> None:
        """Banning and restoring a lot propagates config_hash across 3 modules and traces."""
        engine = IvdPipelineEngine(db_path=self.db_path)
        initial_hash = engine.ban_registry.current_snapshot().config_hash
        ban_res = engine.ban_lot(
            {
                "lot_id": "LOT-CLIA-TNI-2601A",
                "reason_code": "COLDCHAIN_BREAK",
                "excursion_temp_c": 11.2,
                "expected_revision": 1,
                "operator": "e2e-supervisor",
            }
        )
        new_hash = ban_res["snapshot"]["config_hash"]
        self.assertNotEqual(initial_hash, new_hash)
        self.assertEqual(engine.coldchain_gate.active_config_hash, new_hash)
        self.assertEqual(engine.ips_blender.active_config_hash, new_hash)
        self.assertEqual(engine.dispatch_trace.active_config_hash, new_hash)

        recall_after_ban = engine.execute_recall(
            {
                "request_id": "E2E-AFTER-BAN",
                "raw_query": "HS-CTNI 高敏肌钙蛋白I 100T",
                "analyzer": "Mindray CL-2000i",
                "channel_mode": "CLOSED",
            }
        )
        top_ids = [c["lot_id"] for c in recall_after_ban["blend_result"]["candidates"]]
        self.assertNotIn("LOT-CLIA-TNI-2601A", top_ids)
        self.assertEqual(recall_after_ban["trace"]["config_hash"], new_hash)

        restore_res = engine.restore_lot(
            {"lot_id": "LOT-CLIA-TNI-2601A", "expected_revision": 2}
        )
        restored_hash = restore_res["snapshot"]["config_hash"]
        self.assertEqual(engine.coldchain_gate.active_config_hash, restored_hash)
        self.assertEqual(engine.ips_blender.active_config_hash, restored_hash)
        self.assertEqual(engine.dispatch_trace.active_config_hash, restored_hash)

    def test_cli_demo_and_degraded_subcommands_return_valid_json(self) -> None:
        """Verify CLI demo and degraded execute cleanly and output structured JSON."""
        env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
        demo_proc = subprocess.run(
            [sys.executable, "-m", "ivd_kit_recall.cli", "demo"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        demo_json = json.loads(demo_proc.stdout)
        self.assertEqual(demo_json["mode"], "demo")
        self.assertEqual(demo_json["requests_processed"], 5)
        self.assertTrue(demo_json["ledger_exported"])

        deg_proc = subprocess.run(
            [sys.executable, "-m", "ivd_kit_recall.cli", "degraded"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        deg_json = json.loads(deg_proc.stdout)
        self.assertEqual(deg_json["mode"], "degraded")
        statuses = {c["request_id"]: c["status"] for c in deg_json["degraded_cases"]}
        self.assertEqual(statuses["REQ-DEGRADED-ALL-BLOCKED"], "EMPTY_RECALL")
        self.assertEqual(statuses["REQ-DEGRADED-EMPTY-QUERY"], "EMPTY_RECALL")
        self.assertEqual(statuses["REQ-DEGRADED-OOD-GIBBERISH"], "OOD_REJECTED")

    def test_cli_recall_kits_and_ban_lot_subcommands(self) -> None:
        """Verify CLI recall-kits and ban-lot persist to specified WAL DB path."""
        env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
        cli_db = str(self.tmp_dir / "cli_ops.db")
        ban_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ivd_kit_recall.cli",
                "ban-lot",
                "--lot-id",
                "LOT-CLIA-PCT-2603A",
                "--expected-revision",
                "1",
                "--db",
                cli_db,
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        ban_out = json.loads(ban_proc.stdout)
        self.assertEqual(ban_out["snapshot"]["revision"], 2)

        rec_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ivd_kit_recall.cli",
                "recall-kits",
                "--query",
                "PCT 降钙素原 50T",
                "--analyzer",
                "Mindray CL-2000i",
                "--db",
                cli_db,
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        rec_out = json.loads(rec_proc.stdout)
        cand_ids = [c["lot_id"] for c in rec_out["blend_result"]["candidates"]]
        self.assertNotIn("LOT-CLIA-PCT-2603A", cand_ids)

    def test_live_http_server_health_routes_recall_ban_conflict_and_traces(self) -> None:
        """Verify live ThreadingHTTPServer endpoints on ephemeral port 0."""
        server, _ = create_http_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            st_h, health = self._http_json(f"{base}/healthz")
            self.assertEqual(st_h, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["wal_mode"].lower(), "wal")

            st_r, routes = self._http_json(f"{base}/routes")
            self.assertEqual(st_r, 200)
            self.assertIn("POST /api/v1/ivd/recall", routes["routes"])

            st_rec, rec = self._http_json(
                f"{base}/api/v1/ivd/recall",
                method="POST",
                payload={
                    "request_id": "HTTP-01",
                    "raw_query": "HBV-DNA 48T plasma",
                    "analyzer": "ABI 7500",
                    "channel_mode": "OPEN",
                },
            )
            self.assertEqual(st_rec, 200)
            self.assertEqual(rec["blend_result"]["candidates"][0]["lot_id"], "LOT-PCR-HBV-2602A")

            st_ban, ban = self._http_json(
                f"{base}/api/v1/ivd/lot/ban",
                method="POST",
                payload={
                    "lot_id": "LOT-PCR-HBV-2602A",
                    "reason_code": "COLDCHAIN_BREAK",
                    "expected_revision": 1,
                },
            )
            self.assertEqual(st_ban, 200)
            self.assertEqual(ban["snapshot"]["revision"], 2)

            st_conf, conf = self._http_json(
                f"{base}/api/v1/ivd/lot/ban",
                method="POST",
                payload={"lot_id": "LOT-BIO-ALT-2602A", "expected_revision": 1},
            )
            self.assertEqual(st_conf, 409)
            self.assertEqual(conf["actual_revision"], 2)

            st_res, restored = self._http_json(
                f"{base}/api/v1/ivd/lot/restore",
                method="POST",
                payload={"lot_id": "LOT-PCR-HBV-2602A", "expected_revision": 2},
            )
            self.assertEqual(st_res, 200)
            self.assertEqual(restored["snapshot"]["revision"], 3)

            st_tr, traces = self._http_json(f"{base}/api/v1/ivd/traces?limit=5")
            self.assertEqual(st_tr, 200)
            self.assertEqual(traces["count"], 1)
            self.assertEqual(traces["policy_revision"], 3)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_live_http_server_handles_bad_requests_and_not_found(self) -> None:
        """Verify live HTTP server returns 400 on invalid payload and 404 on unknown path."""
        server, _ = create_http_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            st_404, _ = self._http_json(f"{base}/api/v1/ivd/nonexistent")
            self.assertEqual(st_404, 404)
            st_400, err = self._http_json(
                f"{base}/api/v1/ivd/lot/ban",
                method="POST",
                payload={"reason_code": "COLDCHAIN_BREAK"},
            )
            self.assertEqual(st_400, 400)
            self.assertIn("error", err)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
