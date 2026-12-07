"""Contracts for IVD reagent dispatch traces and quarantine isolation orders."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DispatchCandidateLine:
    """Single approved reagent lot line on a clinical dispatch trace."""

    lot_id: str
    sku_code: str
    assay_code: str
    rank: int
    calibrated_prob: float
    ips_weight: float
    near_expiry_warning: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize dispatch candidate line to dictionary."""
        return {
            "lot_id": self.lot_id,
            "sku_code": self.sku_code,
            "assay_code": self.assay_code,
            "rank": self.rank,
            "calibrated_prob": round(self.calibrated_prob, 6),
            "ips_weight": round(self.ips_weight, 6),
            "near_expiry_warning": self.near_expiry_warning,
        }


@dataclass(frozen=True)
class QuarantineIsolationOrder:
    """Formal quarantine isolation order generated for a blocked cold-chain/expired lot."""

    order_id: str
    lot_id: str
    sku_code: str
    primary_reason: str
    triggered_rules: tuple[str, ...]
    policy_revision: int
    config_hash: str
    detail_message: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize quarantine isolation order to dictionary."""
        return {
            "order_id": self.order_id,
            "lot_id": self.lot_id,
            "sku_code": self.sku_code,
            "primary_reason": self.primary_reason,
            "triggered_rules": list(self.triggered_rules),
            "policy_revision": self.policy_revision,
            "config_hash": self.config_hash,
            "detail_message": self.detail_message,
        }


@dataclass(frozen=True)
class DispatchTraceRecord:
    """Complete auditable ledger entry for an IVD recall and gating execution."""

    trace_id: str
    request_id: str
    normalized_query: str
    analyzer: str
    channel_mode: str
    sample_type: str
    status: str
    policy_revision: int
    config_hash: str
    candidates: tuple[DispatchCandidateLine, ...]
    quarantine_orders: tuple[QuarantineIsolationOrder, ...]
    degraded_reason: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize dispatch trace record to JSON-compatible dictionary."""
        return {
            "trace_id": self.trace_id,
            "request_id": self.request_id,
            "normalized_query": self.normalized_query,
            "analyzer": self.analyzer,
            "channel_mode": self.channel_mode,
            "sample_type": self.sample_type,
            "status": self.status,
            "policy_revision": self.policy_revision,
            "config_hash": self.config_hash,
            "eligible_count": len(self.candidates),
            "quarantine_count": len(self.quarantine_orders),
            "candidates": [line.to_dict() for line in self.candidates],
            "quarantine_orders": [order.to_dict() for order in self.quarantine_orders],
            "degraded_reason": self.degraded_reason,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DispatchTraceRecord":
        """Reconstruct DispatchTraceRecord from persisted JSON payload."""
        cands = tuple(
            DispatchCandidateLine(
                lot_id=str(item["lot_id"]),
                sku_code=str(item["sku_code"]),
                assay_code=str(item["assay_code"]),
                rank=int(item["rank"]),
                calibrated_prob=float(item["calibrated_prob"]),
                ips_weight=float(item["ips_weight"]),
                near_expiry_warning=bool(item["near_expiry_warning"]),
            )
            for item in payload.get("candidates", [])
        )
        orders = tuple(
            QuarantineIsolationOrder(
                order_id=str(item["order_id"]),
                lot_id=str(item["lot_id"]),
                sku_code=str(item["sku_code"]),
                primary_reason=str(item["primary_reason"]),
                triggered_rules=tuple(item.get("triggered_rules", [])),
                policy_revision=int(item["policy_revision"]),
                config_hash=str(item["config_hash"]),
                detail_message=str(item["detail_message"]),
            )
            for item in payload.get("quarantine_orders", [])
        )
        return cls(
            trace_id=str(payload["trace_id"]),
            request_id=str(payload["request_id"]),
            normalized_query=str(payload["normalized_query"]),
            analyzer=str(payload["analyzer"]),
            channel_mode=str(payload["channel_mode"]),
            sample_type=str(payload["sample_type"]),
            status=str(payload["status"]),
            policy_revision=int(payload["policy_revision"]),
            config_hash=str(payload["config_hash"]),
            candidates=cands,
            quarantine_orders=orders,
            degraded_reason=str(payload.get("degraded_reason", "")),
            created_at=float(payload["created_at"]),
        )
