"""Command-line interface for IVD reagent multi-way recall and cold-chain gating."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from ivd_kit_recall.core.ivd_sqlite_wal import RevisionConflictError
from ivd_kit_recall.server import PROJECT_ROOT, IvdPipelineEngine


def _default_db_path() -> str:
    env_db = os.environ.get("IVD_DB_PATH")
    if env_db:
        return env_db
    return str(Path(tempfile.gettempdir()) / "ivd_recall_cli.db")


def run_demo(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Execute end-to-end demonstration using normal IVD catalog and lab requests."""
    with tempfile.TemporaryDirectory(prefix="ivd_demo_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_path = tmp_path / "demo_ivd.db"
        engine = IvdPipelineEngine(
            db_path=db_path,
            catalog_path=PROJECT_ROOT / "sample_data" / "ivd_reagent_lots.json",
        )
        requests = engine.encoder.load_assay_requests(
            PROJECT_ROOT / "sample_data" / "lab_assay_requests.json"
        )
        initial_hash = engine.ban_registry.current_snapshot().config_hash

        # Exercise lot ban propagation across coldchain_gate, ips_blender, and dispatch_trace
        ban_outcome = engine.ban_lot(
            {
                "lot_id": "LOT-CLIA-TNI-2511Z",
                "reason_code": "COLDCHAIN_BREAK",
                "excursion_temp_c": 10.8,
                "expected_revision": 1,
                "operator": "demo-qc-lead",
            }
        )

        recall_outputs: list[dict[str, Any]] = []
        for req in requests:
            res = engine.execute_recall(req.to_dict())
            recall_outputs.append(
                {
                    "request_id": req.request_id,
                    "status": res["blend_result"]["status"],
                    "top_candidates": [
                        {
                            "lot_id": c["lot_id"],
                            "rank": c["rank"],
                            "calibrated_prob": c["calibrated_prob"],
                            "ips_weight": c["ips_weight"],
                        }
                        for c in res["blend_result"]["candidates"]
                    ],
                    "quarantine_count": len(res["trace"]["quarantine_orders"]),
                    "config_hash": res["trace"]["config_hash"],
                }
            )

        export_base = Path(output_dir) if output_dir else tmp_path
        ledger_file = engine.dispatch_trace.export_traces_json(
            export_base / "ivd_dispatch_ledger.json"
        )
        ban_file = engine.ban_registry.export_snapshot_json(
            export_base / "ivd_ban_snapshot.json"
        )
        return {
            "mode": "demo",
            "status": "OK",
            "initial_config_hash": initial_hash,
            "updated_config_hash": ban_outcome["snapshot"]["config_hash"],
            "hash_propagated_synced": ban_outcome["synced_modules"],
            "requests_processed": len(recall_outputs),
            "results": recall_outputs,
            "ledger_exported": ledger_file.exists(),
            "ban_snapshot_exported": ban_file.exists(),
        }


def run_degraded() -> dict[str, Any]:
    """Execute degraded/dirty cold-chain scenario testing edge cases and OOD guards."""
    with tempfile.TemporaryDirectory(prefix="ivd_degraded_") as tmp_dir:
        db_path = Path(tmp_dir) / "degraded_ivd.db"
        dirty_path = PROJECT_ROOT / "sample_data" / "dirty_ivd_coldchain.json"
        engine = IvdPipelineEngine(db_path=db_path, catalog_path=dirty_path)
        degraded_reqs = engine.encoder.load_assay_requests(dirty_path)
        catalog_summary = engine.encoder.summarize_catalog(engine.catalog_lots)

        outcomes: list[dict[str, Any]] = []
        for req in degraded_reqs:
            res = engine.execute_recall(req.to_dict())
            outcomes.append(
                {
                    "request_id": req.request_id,
                    "status": res["blend_result"]["status"],
                    "ood_rejected": res["blend_result"]["ood_rejected"],
                    "degraded_reason": res["blend_result"]["degraded_reason"],
                    "eligible_count": len(res["blend_result"]["candidates"]),
                    "quarantine_orders": [
                        {
                            "lot_id": q["lot_id"],
                            "primary_reason": q["primary_reason"],
                            "triggered_rules": q["triggered_rules"],
                        }
                        for q in res["trace"]["quarantine_orders"]
                    ],
                }
            )

        return {
            "mode": "degraded",
            "status": "OK",
            "catalog_summary": catalog_summary,
            "degraded_cases": outcomes,
        }


def run_recall_kits(args: argparse.Namespace) -> dict[str, Any]:
    """Execute single ad-hoc recall query via CLI."""
    engine = IvdPipelineEngine(db_path=args.db, catalog_path=args.data)
    payload = {
        "request_id": args.request_id,
        "raw_query": args.query,
        "analyzer": args.analyzer,
        "channel_mode": args.channel,
        "sample_type": args.sample_type,
        "desired_tests_per_kit": args.tests,
        "top_k": args.top_k,
    }
    if getattr(args, "scenario", None):
        payload["scenario"] = args.scenario
    if getattr(args, "department", None):
        payload["department"] = args.department
    return engine.execute_recall(payload)


def run_ban_lot(args: argparse.Namespace) -> dict[str, Any]:
    """Ban or restore a reagent lot with optimistic revision verification."""
    engine = IvdPipelineEngine(db_path=args.db, catalog_path=args.data)
    if args.restore:
        return engine.restore_lot(
            {
                "lot_id": args.lot_id,
                "expected_revision": args.expected_revision,
                "operator": args.operator,
                "reason_code": args.reason,
            }
        )
    return engine.ban_lot(
        {
            "lot_id": args.lot_id,
            "reason_code": args.reason,
            "excursion_temp_c": args.excursion_temp,
            "expected_revision": args.expected_revision
            if args.expected_revision is not None
            else engine.ban_registry.current_snapshot().revision,
            "operator": args.operator,
        }
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser with demo, degraded, recall-kits, and ban-lot."""
    parser = argparse.ArgumentParser(
        prog="ivd-kit-recall",
        description="IVD reagent multi-way recall & cold-chain expiry gating CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo_p = sub.add_parser("demo", help="Run end-to-end sample workflow")
    demo_p.add_argument("--output-dir", default=None)

    sub.add_parser("degraded", help="Run dirty/degraded cold-chain and OOD scenarios")

    rec_p = sub.add_parser("recall-kits", help="Recall IVD reagent kits for a clinical request")
    rec_p.add_argument("--query", required=True)
    rec_p.add_argument("--request-id", default="CLI-REQ-001")
    rec_p.add_argument("--analyzer", default="")
    rec_p.add_argument("--channel", default="ANY", choices=["ANY", "CLOSED", "OPEN"])
    rec_p.add_argument("--sample-type", default="unknown")
    rec_p.add_argument("--tests", type=int, default=None)
    rec_p.add_argument("--top-k", type=int, default=5)
    rec_p.add_argument(
        "--scenario",
        default=None,
        help="取用场景: ROUTINE(常规/FEFO短效先用) | EMERGENCY(急诊/稳定少换批) | NEUTRAL",
    )
    rec_p.add_argument("--department", default=None, help="申请科室(如 急诊检验科/常规生化室)")
    rec_p.add_argument("--db", default=_default_db_path())
    rec_p.add_argument("--data", default=None)

    ban_p = sub.add_parser("ban-lot", help="Ban or restore an IVD reagent lot in SQLite WAL")
    ban_p.add_argument("--lot-id", required=True)
    ban_p.add_argument("--reason", default="COLDCHAIN_BREAK")
    ban_p.add_argument("--excursion-temp", type=float, default=None)
    ban_p.add_argument("--expected-revision", type=int, default=None)
    ban_p.add_argument("--operator", default="cli-qc-operator")
    ban_p.add_argument("--restore", action="store_true")
    ban_p.add_argument("--db", default=_default_db_path())
    ban_p.add_argument("--data", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning JSON output and standard exit codes."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            result = run_demo(output_dir=args.output_dir)
        elif args.command == "degraded":
            result = run_degraded()
        elif args.command == "recall-kits":
            result = run_recall_kits(args)
        elif args.command == "ban-lot":
            result = run_ban_lot(args)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except RevisionConflictError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "expected_revision": exc.expected_revision,
                    "actual_revision": exc.actual_revision,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
