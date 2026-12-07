"""Contracts for instrument compatibility and dense channel-mode vector recall."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AnalyzerVecConfig:
    """Configuration for 64-dim hashed embedding and analyzer compatibility scoring."""

    dim: int = 64
    analyzer_exact_bonus: float = 0.28
    channel_compat_bonus: float = 0.18
    methodology_bonus: float = 0.14
    test_count_tolerance: float = 0.25
    min_cosine_threshold: float = 0.05

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AnalyzerVecConfig":
        """Construct AnalyzerVecConfig from configuration dictionary."""
        return cls(
            dim=max(16, min(256, int(payload.get("dim", 64)))),
            analyzer_exact_bonus=max(0.0, float(payload.get("analyzer_exact_bonus", 0.28))),
            channel_compat_bonus=max(0.0, float(payload.get("channel_compat_bonus", 0.18))),
            methodology_bonus=max(0.0, float(payload.get("methodology_bonus", 0.14))),
            test_count_tolerance=max(0.05, float(payload.get("test_count_tolerance", 0.25))),
            min_cosine_threshold=max(0.0, float(payload.get("min_cosine_threshold", 0.05))),
        )


@dataclass(frozen=True)
class VectorRecallHit:
    """Ranked candidate returned by the analyzer/channel dense vector recall channel."""

    lot_id: str
    sku_code: str
    assay_code: str
    cosine_sim: float
    compatibility_score: float
    channel_compatible: bool
    analyzer_matched: bool
    rank: int
    exposure_propensity: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize vector recall hit to JSON-compatible dictionary."""
        return {
            "lot_id": self.lot_id,
            "sku_code": self.sku_code,
            "assay_code": self.assay_code,
            "cosine_sim": round(self.cosine_sim, 6),
            "compatibility_score": round(self.compatibility_score, 6),
            "channel_compatible": self.channel_compatible,
            "analyzer_matched": self.analyzer_matched,
            "rank": self.rank,
            "exposure_propensity": self.exposure_propensity,
        }


@dataclass(frozen=True)
class AnalyzerIndexStats:
    """Diagnostic summary of the dense instrument vector index."""

    lot_count: int
    embedding_dim: int
    closed_channel_lots: int
    open_channel_lots: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize analyzer vector index summary."""
        return {
            "lot_count": self.lot_count,
            "embedding_dim": self.embedding_dim,
            "closed_channel_lots": self.closed_channel_lots,
            "open_channel_lots": self.open_channel_lots,
        }
