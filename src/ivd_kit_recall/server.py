"""HTTP API server and multi-module IVD reagent recall orchestration runtime."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ivd_kit_recall.analyzer_vec_recall.service import AnalyzerVecRecallService
from ivd_kit_recall.assay_query_encoder.contracts import ReagentLotRecord
from ivd_kit_recall.assay_query_encoder.service import AssayQueryEncoderService
from ivd_kit_recall.biomarker_lex_recall.service import BiomarkerLexRecallService
from ivd_kit_recall.coldchain_expiry_gate.service import ColdchainExpiryGateService
from ivd_kit_recall.core.ivd_sqlite_wal import (
    IvdSqliteWalStore,
    RevisionConflictError,
    load_json_config,
)
from ivd_kit_recall.ivd_dispatch_trace.service import IvdDispatchTraceService
from ivd_kit_recall.lot_ban_registry.service import LotBanRegistryService
from ivd_kit_recall.reagent_ips_blender.ranking_policy import LotRankingFeatures
from ivd_kit_recall.reagent_ips_blender.service import ReagentIpsBlenderService

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REGISTERED_ROUTES = (
    "GET /healthz",
    "GET /routes",
    "POST /api/v1/ivd/recall",
    "POST /api/v1/ivd/lot/ban",
    "POST /api/v1/ivd/lot/restore",
    "POST /api/v1/ivd/catalog/reload",
    "GET /api/v1/ivd/traces",
)


class IvdPipelineEngine:
    """Orchestrates all 7 IVD recall, gating, IPS blending, ban registry, and trace modules."""

    def __init__(
        self,
        db_path: str | Path,
        catalog_path: str | Path | None = None,
        defaults_path: str | Path | None = None,
        policies_path: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.catalog_path = Path(
            catalog_path or (PROJECT_ROOT / "sample_data" / "ivd_reagent_lots.json")
        )
        defaults_file = Path(
            defaults_path or (PROJECT_ROOT / "configs" / "ivd_defaults.json")
        )
        policies_file = Path(
            policies_path or (PROJECT_ROOT / "configs" / "ivd_policies.json")
        )

        defaults_cfg = load_json_config(defaults_file) if defaults_file.exists() else {}
        policies_cfg = load_json_config(policies_file) if policies_file.exists() else {}

        coldchain_cfg = dict(defaults_cfg.get("coldchain", {}))
        coldchain_cfg.update(
            {
                "rule_precedence": policies_cfg.get("rule_precedence", []),
                "hard_block_rules": policies_cfg.get("hard_block_rules", []),
            }
        )

        self.store = IvdSqliteWalStore(self.db_path)
        self.encoder = AssayQueryEncoderService()
        self.lex_recall = BiomarkerLexRecallService(defaults_cfg.get("bm25"))
        self.vec_recall = AnalyzerVecRecallService(defaults_cfg.get("vector_recall"))
        self.coldchain_gate = ColdchainExpiryGateService(coldchain_cfg)
        self.ips_blender = ReagentIpsBlenderService(defaults_cfg.get("ips_blender"))
        self.ban_registry = LotBanRegistryService(self.store)
        self.dispatch_trace = IvdDispatchTraceService(self.store)

        # Register  downstream subscribers for synchronous config_hash broadcast
        self.ban_registry.register_subscriber(self.coldchain_gate)
        self.ban_registry.register_subscriber(self.ips_blender)
        self.ban_registry.register_subscriber(self.dispatch_trace)

        self.reference_ts, self.catalog_lots = self.encoder.load_reagent_lots(
            self.catalog_path
        )
        self._reindex(self.catalog_lots)

    def _reindex(self, lots: list[ReagentLotRecord]) -> None:
        self.catalog_lots = lots
        self.lex_recall.index_lots(lots)
        self.vec_recall.index_lots(lots)
        # Refresh the catalog-derived alias vocabulary so a directory index
        # update immediately recognises newly published aliases.
        self.encoder.update_catalog_aliases(lots)

    def reload_catalog(self, catalog_path: str | Path) -> int:
        """Load and re-index a reagent lot catalog file."""
        self.catalog_path = Path(catalog_path)
        self.reference_ts, lots = self.encoder.load_reagent_lots(self.catalog_path)
        self._reindex(lots)
        return len(lots)

    def catalog_alias_stats(self) -> dict[str, Any]:
        """Return catalog alias vocabulary diagnostics after the latest index."""
        alias_map = self.encoder.catalog_alias_map
        return {
            "alias_vocab_size": len(alias_map),
            "catalog_lot_count": len(self.catalog_lots),
            "lex_vocab_size": self.lex_recall.get_stats().vocab_size,
        }

    def execute_recall(
        self,
        request_payload: dict[str, Any],
        lots_override: list[ReagentLotRecord] | None = None,
    ) -> dict[str, Any]:
        """Run full multi-way recall, cold-chain gating, IPS blending, and trace logging."""
        if lots_override is not None:
            self._reindex(lots_override)

        if "request_ts" not in request_payload or request_payload.get("request_ts") is None:
            request_payload = dict(request_payload)
            request_payload["request_ts"] = self.reference_ts

        encoded_query = self.encoder.encode_request(request_payload)
        lex_hits = self.lex_recall.recall(encoded_query)
        vec_hits = self.vec_recall.recall(encoded_query)
        decisions, _, blocked_decisions = self.coldchain_gate.filter_lots(
            self.catalog_lots,
            query=encoded_query,
            reference_ts=encoded_query.request_ts,
        )
        # Post-gate ranking features: remaining shelf life + open-vial usable
        # duration, packaging spec and stock, keyed by lot for the scenario policy.
        ranking_features = {
            lot.lot_id: LotRankingFeatures.from_lot(lot, encoded_query.request_ts)
            for lot in self.catalog_lots
        }
        blended = self.ips_blender.blend_candidates(
            query=encoded_query,
            lex_hits=lex_hits,
            vec_hits=vec_hits,
            gate_decisions=decisions,
            top_k=encoded_query.top_k,
            ranking_features=ranking_features,
        )
        trace = self.dispatch_trace.record_dispatch(
            query=encoded_query,
            blend_result=blended,
            blocked_decisions=blocked_decisions,
        )
        return {
            "query": encoded_query.to_dict(),
            "lex_hits_count": len(lex_hits),
            "vec_hits_count": len(vec_hits),
            "gate_summary": self.coldchain_gate.summarize_decisions(
                list(decisions.values())
            ).to_dict(),
            "blend_result": blended.to_dict(),
            "trace": trace.to_dict(),
        }

    def ban_lot(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Register banned lot with optimistic locking and broadcast config_hash."""
        snapshot = self.ban_registry.ban_lot(payload)
        return {
            "snapshot": snapshot.to_dict(),
            "synced_modules": {
                "coldchain_expiry_gate": self.coldchain_gate.active_config_hash,
                "reagent_ips_blender": self.ips_blender.active_config_hash,
                "ivd_dispatch_trace": self.dispatch_trace.active_config_hash,
            },
        }

    def restore_lot(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Restore lot with optimistic locking and broadcast updated config_hash."""
        lot_id = str(payload.get("lot_id") or "").strip()
        if not lot_id:
            raise ValueError("lot_id must be provided")
        expected_rev = payload.get("expected_revision")
        operator = str(payload.get("operator") or "qc-supervisor").strip()
        reason_code = str(payload.get("reason_code") or "QA_CLEARED").strip().upper()
        snapshot = self.ban_registry.restore_lot(
            lot_id=lot_id,
            expected_revision=int(expected_rev) if expected_rev is not None else None,
            operator=operator,
            reason_code=reason_code,
        )
        return {
            "snapshot": snapshot.to_dict(),
            "synced_modules": {
                "coldchain_expiry_gate": self.coldchain_gate.active_config_hash,
                "reagent_ips_blender": self.ips_blender.active_config_hash,
                "ivd_dispatch_trace": self.dispatch_trace.active_config_hash,
            },
        }

    def health_payload(self) -> dict[str, Any]:
        """Return service health, WAL journal mode, and active policy hash."""
        snap = self.ban_registry.current_snapshot()
        return {
            "status": "ok",
            "service": "ivd-kit-recall",
            "wal_mode": self.store.get_wal_mode(),
            "revision": snap.revision,
            "config_hash": snap.config_hash,
            "indexed_lots": len(self.catalog_lots),
        }


def make_handler(engine: IvdPipelineEngine) -> type[BaseHTTPRequestHandler]:
    """Create ThreadingHTTPServer request handler bound to an IvdPipelineEngine."""

    class IvdHttpHandler(BaseHTTPRequestHandler):
        """Standard-library HTTP JSON API handler for IVD reagent recall."""

        server_version = "IvdKitRecall/0.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length", "0")
            try:
                content_len = int(length_hdr)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if content_len <= 0:
                return {}
            raw = self.rfile.read(content_len)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json(HTTPStatus.OK, engine.health_payload())
                return
            if parsed.path == "/routes":
                self._send_json(
                    HTTPStatus.OK,
                    {"service": "ivd-kit-recall", "routes": list(REGISTERED_ROUTES)},
                )
                return
            if parsed.path == "/api/v1/ivd/traces":
                qs = parse_qs(parsed.query)
                limit = int(qs.get("limit", ["20"])[0])
                req_id = qs.get("request_id", [None])[0]
                traces = engine.dispatch_trace.list_traces(limit=limit, request_id=req_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "count": len(traces),
                        "policy_revision": engine.dispatch_trace.policy_revision,
                        "config_hash": engine.dispatch_trace.active_config_hash,
                        "traces": [t.to_dict() for t in traces],
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {parsed.path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                body = self._read_json_body()
                if parsed.path == "/api/v1/ivd/recall":
                    result = engine.execute_recall(body)
                    self._send_json(HTTPStatus.OK, result)
                    return
                if parsed.path == "/api/v1/ivd/lot/ban":
                    result = engine.ban_lot(body)
                    self._send_json(HTTPStatus.OK, result)
                    return
                if parsed.path == "/api/v1/ivd/lot/restore":
                    result = engine.restore_lot(body)
                    self._send_json(HTTPStatus.OK, result)
                    return
                if parsed.path == "/api/v1/ivd/catalog/reload":
                    catalog_path = str(body.get("catalog_path") or "").strip()
                    if not catalog_path:
                        raise ValueError("catalog_path must be provided for catalog reload")
                    reloaded = engine.reload_catalog(catalog_path)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "reloaded_lots": reloaded,
                            "catalog_path": str(engine.catalog_path),
                            "alias_vocab_size": engine.catalog_alias_stats()["alias_vocab_size"],
                            "index_stats": engine.catalog_alias_stats(),
                        },
                    )
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {parsed.path}"})
            except RevisionConflictError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": str(exc),
                        "expected_revision": exc.expected_revision,
                        "actual_revision": exc.actual_revision,
                    },
                )
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:  # pragma: no cover
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return IvdHttpHandler


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
) -> tuple[ThreadingHTTPServer, IvdPipelineEngine]:
    """Create configured ThreadingHTTPServer and underlying IvdPipelineEngine."""
    resolved_db = db_path or os.environ.get("IVD_DB_PATH") or str(
        Path(tempfile.gettempdir()) / "ivd_recall.db"
    )
    engine = IvdPipelineEngine(db_path=resolved_db, catalog_path=catalog_path)
    handler_cls = make_handler(engine)
    server = ThreadingHTTPServer((host, port), handler_cls)
    return server, engine


def main(argv: list[str] | None = None) -> int:
    """Start the IVD kit recall HTTP API server."""
    parser = argparse.ArgumentParser(description="IVD reagent recall HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("IVD_DB_PATH"))
    parser.add_argument("--catalog", default=None)
    args = parser.parse_args(argv)

    server, _ = create_http_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        catalog_path=args.catalog,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
