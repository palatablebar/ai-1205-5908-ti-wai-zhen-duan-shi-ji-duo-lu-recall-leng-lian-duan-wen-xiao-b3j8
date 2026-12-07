"""Contracts for sparse lexical BM25 biomarker recall."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Bm25Config:
    """Hyperparameters controlling Okapi BM25 scoring and exact-field boosts."""

    k1: float = 1.4
    b: float = 0.75
    assay_code_boost: float = 1.85
    biomarker_exact_boost: float = 1.35
    sample_match_boost: float = 0.45

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Bm25Config":
        """Build Bm25Config from configuration dictionary."""
        return cls(
            k1=max(0.1, float(payload.get("k1", 1.4))),
            b=min(1.0, max(0.0, float(payload.get("b", 0.75)))),
            assay_code_boost=max(0.0, float(payload.get("assay_code_boost", 1.85))),
            biomarker_exact_boost=max(0.0, float(payload.get("biomarker_exact_boost", 1.35))),
            sample_match_boost=max(0.0, float(payload.get("sample_match_boost", 0.45))),
        )


@dataclass(frozen=True)
class LexicalRecallHit:
    """Ranked candidate returned by the biomarker sparse lexical channel."""

    lot_id: str
    sku_code: str
    assay_code: str
    bm25_score: float
    matched_terms: tuple[str, ...]
    rank: int
    exposure_propensity: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize lexical recall hit to dictionary."""
        return {
            "lot_id": self.lot_id,
            "sku_code": self.sku_code,
            "assay_code": self.assay_code,
            "bm25_score": round(self.bm25_score, 6),
            "matched_terms": list(self.matched_terms),
            "rank": self.rank,
            "exposure_propensity": self.exposure_propensity,
        }


@dataclass(frozen=True)
class BiomarkerIndexStats:
    """Diagnostic summary of the indexed reagent lexical corpus."""

    lot_count: int
    vocab_size: int
    avg_doc_len: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize index statistics to dictionary."""
        return {
            "lot_count": self.lot_count,
            "vocab_size": self.vocab_size,
            "avg_doc_len": round(self.avg_doc_len, 4),
        }
