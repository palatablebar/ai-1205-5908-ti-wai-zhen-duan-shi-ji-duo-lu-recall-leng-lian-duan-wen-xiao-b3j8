"""Service wrapper for sparse biomarker lexical recall."""

from __future__ import annotations

from typing import Any

from ivd_kit_recall.assay_query_encoder.contracts import (
    EncodedAssayQuery,
    ReagentLotRecord,
)
from ivd_kit_recall.biomarker_lex_recall.contracts import (
    BiomarkerIndexStats,
    Bm25Config,
    LexicalRecallHit,
)
from ivd_kit_recall.biomarker_lex_recall.marker_bm25 import BiomarkerBm25Index


class BiomarkerLexRecallService:
    """Stateless-friendly service owning a rebuildable BM25 index for IVD lots."""

    def __init__(self, config: Bm25Config | dict[str, Any] | None = None) -> None:
        self.config = self._coerce_config(config)
        self._index = BiomarkerBm25Index(self.config)
        self._indexed_lots: dict[str, ReagentLotRecord] = {}

    @staticmethod
    def _coerce_config(config: Bm25Config | dict[str, Any] | None) -> Bm25Config:
        if isinstance(config, dict):
            return Bm25Config.from_dict(config)
        if isinstance(config, Bm25Config):
            return config
        return Bm25Config()

    def update_config(self, config: Bm25Config | dict[str, Any]) -> None:
        """Update BM25 scoring configuration and re-index cached lots."""
        self.config = self._coerce_config(config)
        self._index = BiomarkerBm25Index(self.config)
        if self._indexed_lots:
            self._index.build(list(self._indexed_lots.values()))

    def index_lots(self, lots: list[ReagentLotRecord]) -> BiomarkerIndexStats:
        """Rebuild the BM25 inverted index from normalized reagent lots."""
        self._indexed_lots = {lot.lot_id: lot for lot in lots}
        return self._index.build(lots)

    def recall(
        self,
        query: EncodedAssayQuery,
        lots: list[ReagentLotRecord] | None = None,
        top_k: int | None = None,
    ) -> list[LexicalRecallHit]:
        """Run sparse lexical BM25 recall; optionally rebuilds index when lots are passed."""
        if lots is not None:
            self.index_lots(lots)
        return self._index.search(query, top_k=top_k)

    def recall_batch(
        self,
        queries: list[EncodedAssayQuery],
        lots: list[ReagentLotRecord] | None = None,
        top_k: int | None = None,
    ) -> dict[str, list[LexicalRecallHit]]:
        """Execute sparse BM25 recall across multiple queries sharing the same index."""
        if lots is not None:
            self.index_lots(lots)
        return {
            query.request_id: self._index.search(query, top_k=top_k)
            for query in queries
        }

    def explain_lot_match(self, query: EncodedAssayQuery, lot_id: str) -> dict[str, Any]:
        """Return lexical match diagnostics for a specific lot ID against a query."""
        hits = self._index.search(query, top_k=max(20, len(self._indexed_lots)))
        for hit in hits:
            if hit.lot_id == lot_id:
                return {
                    "matched": True,
                    "lot_id": lot_id,
                    "bm25_score": hit.bm25_score,
                    "rank": hit.rank,
                    "matched_terms": list(hit.matched_terms),
                }
        return {
            "matched": False,
            "lot_id": lot_id,
            "bm25_score": 0.0,
            "rank": None,
            "matched_terms": [],
        }

    def get_stats(self) -> BiomarkerIndexStats:
        """Return current inverted index statistics."""
        return self._index.stats()
