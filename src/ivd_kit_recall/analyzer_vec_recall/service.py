"""Service wrapper for analyzer and channel-mode dense vector recall."""

from __future__ import annotations

from typing import Any

from ivd_kit_recall.analyzer_vec_recall.contracts import (
    AnalyzerIndexStats,
    AnalyzerVecConfig,
    VectorRecallHit,
)
from ivd_kit_recall.analyzer_vec_recall.instrument_vec import AnalyzerVectorIndex
from ivd_kit_recall.assay_query_encoder.contracts import (
    EncodedAssayQuery,
    ReagentLotRecord,
)


class AnalyzerVecRecallService:
    """Service managing dense instrument compatibility embeddings and vector recall."""

    def __init__(self, config: AnalyzerVecConfig | dict[str, Any] | None = None) -> None:
        self.config = self._coerce_config(config)
        self._index = AnalyzerVectorIndex(self.config)
        self._indexed_lots: dict[str, ReagentLotRecord] = {}

    @staticmethod
    def _coerce_config(config: AnalyzerVecConfig | dict[str, Any] | None) -> AnalyzerVecConfig:
        if isinstance(config, dict):
            return AnalyzerVecConfig.from_dict(config)
        if isinstance(config, AnalyzerVecConfig):
            return config
        return AnalyzerVecConfig()

    def update_config(self, config: AnalyzerVecConfig | dict[str, Any]) -> None:
        """Apply new vector recall parameters and rebuild cached embeddings."""
        self.config = self._coerce_config(config)
        self._index = AnalyzerVectorIndex(self.config)
        if self._indexed_lots:
            self._index.build(list(self._indexed_lots.values()))

    def index_lots(self, lots: list[ReagentLotRecord]) -> AnalyzerIndexStats:
        """Build dense vector index over reagent lots."""
        self._indexed_lots = {lot.lot_id: lot for lot in lots}
        return self._index.build(lots)

    def recall(
        self,
        query: EncodedAssayQuery,
        lots: list[ReagentLotRecord] | None = None,
        top_k: int | None = None,
    ) -> list[VectorRecallHit]:
        """Run analyzer vector recall; optionally rebuilds index when lots are provided."""
        if lots is not None:
            self.index_lots(lots)
        return self._index.search(query, top_k=top_k)

    def filter_compatible_analyzers(
        self,
        analyzer: str,
        channel_mode: str = "ANY",
    ) -> list[str]:
        """List lot IDs from the indexed catalog matching an analyzer and channel mode."""
        target = analyzer.strip().lower()
        matched: list[str] = []
        for lot_id, lot in self._indexed_lots.items():
            if channel_mode == "OPEN" and lot.channel_mode != "OPEN":
                continue
            if channel_mode == "CLOSED" and lot.channel_mode != "CLOSED":
                continue
            if not target or any(target in cand.lower() for cand in lot.compatible_analyzers):
                matched.append(lot_id)
        return sorted(matched)

    def get_stats(self) -> AnalyzerIndexStats:
        """Return current dense vector index statistics."""
        return self._index.stats()
