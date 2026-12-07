"""Contracts for IPS-debiased rank fusion, calibration, and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class IpsBlenderConfig:
    """Configuration for IPS clipping, RRF/quantile fusion, temperature scaling, and OOD gate."""

    min_propensity: float = 0.05
    max_propensity: float = 0.98
    rrf_k: int = 60
    lex_weight: float = 0.45
    vec_weight: float = 0.55
    temperature: float = 1.25
    ood_prob_threshold: float = 0.16
    ood_sim_threshold: float = 0.12

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "IpsBlenderConfig":
        """Build IpsBlenderConfig from defaults JSON dictionary."""
        return cls(
            min_propensity=max(0.01, min(0.5, float(payload.get("min_propensity", 0.05)))),
            max_propensity=min(1.0, max(0.5, float(payload.get("max_propensity", 0.98)))),
            rrf_k=max(1, int(payload.get("rrf_k", 60))),
            lex_weight=max(0.0, float(payload.get("lex_weight", 0.45))),
            vec_weight=max(0.0, float(payload.get("vec_weight", 0.55))),
            temperature=max(0.05, float(payload.get("temperature", 1.25))),
            ood_prob_threshold=min(0.95, max(0.0, float(payload.get("ood_prob_threshold", 0.16)))),
            ood_sim_threshold=min(0.95, max(0.0, float(payload.get("ood_sim_threshold", 0.12)))),
        )


@dataclass(frozen=True)
class BlendedCandidate:
    """Single eligible reagent lot candidate after IPS debiasing and calibration."""

    lot_id: str
    sku_code: str
    assay_code: str
    rank: int
    lex_score: float
    vec_score: float
    quantile_score: float
    rrf_score: float
    ips_weight: float
    blended_logit: float
    calibrated_prob: float
    near_expiry_warning: bool
    gate_reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize blended candidate to JSON-compatible dictionary."""
        return {
            "lot_id": self.lot_id,
            "sku_code": self.sku_code,
            "assay_code": self.assay_code,
            "rank": self.rank,
            "lex_score": round(self.lex_score, 6),
            "vec_score": round(self.vec_score, 6),
            "quantile_score": round(self.quantile_score, 6),
            "rrf_score": round(self.rrf_score, 6),
            "ips_weight": round(self.ips_weight, 6),
            "blended_logit": round(self.blended_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "near_expiry_warning": self.near_expiry_warning,
            "gate_reason": self.gate_reason,
        }


@dataclass(frozen=True)
class BlendedRecallResult:
    """Final multi-way fused recall response paired with quarantine isolation decisions."""

    request_id: str
    status: str
    candidates: tuple[BlendedCandidate, ...]
    quarantine_lots: tuple[dict[str, Any], ...]
    ood_rejected: bool
    max_calibrated_prob: float
    max_raw_signal: float
    policy_revision: int
    config_hash: str
    degraded_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize blended recall result to dictionary."""
        return {
            "request_id": self.request_id,
            "status": self.status,
            "candidates": [cand.to_dict() for cand in self.candidates],
            "quarantine_lots": list(self.quarantine_lots),
            "ood_rejected": self.ood_rejected,
            "max_calibrated_prob": round(self.max_calibrated_prob, 6),
            "max_raw_signal": round(self.max_raw_signal, 6),
            "policy_revision": self.policy_revision,
            "config_hash": self.config_hash,
            "degraded_reason": self.degraded_reason,
        }
