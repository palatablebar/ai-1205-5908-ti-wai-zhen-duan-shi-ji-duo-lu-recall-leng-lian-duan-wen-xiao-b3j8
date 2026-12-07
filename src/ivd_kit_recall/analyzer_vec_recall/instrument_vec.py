"""Feature-hashed dense vector engine for analyzer and channel-mode recall."""

from __future__ import annotations

import hashlib
import math
import re

from ivd_kit_recall.analyzer_vec_recall.contracts import (
    AnalyzerIndexStats,
    AnalyzerVecConfig,
    VectorRecallHit,
)
from ivd_kit_recall.assay_query_encoder.contracts import (
    EncodedAssayQuery,
    ReagentLotRecord,
)

_PART_RE = re.compile(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]+")


def _feature_grams(text: str) -> list[str]:
    """Generate subword character trigrams and full tokens for dense hashing."""
    features: list[str] = []
    for raw in _PART_RE.findall((text or "").lower()):
        features.append(f"tok:{raw}")
        if len(raw) >= 3:
            for idx in range(len(raw) - 2):
                features.append(f"g3:{raw[idx : idx + 3]}")
    return features


def _hash_project(features: list[tuple[str, float]], dim: int) -> list[float]:
    """Project weighted symbolic features into an L2-normalized dense vector."""
    vec = [0.0] * dim
    for feat, weight in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight
    norm = math.sqrt(sum(val * val for val in vec))
    if norm <= 1e-12:
        return vec
    return [val / norm for val in vec]


def _cosine_dot(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two pre-normalized dense vectors."""
    if not vec_a or not vec_b:
        return 0.0
    total = sum(a * b for a, b in zip(vec_a, vec_b))
    return max(0.0, min(1.0, total))


def _lot_features(lot: ReagentLotRecord) -> list[tuple[str, float]]:
    """Build weighted feature list describing an IVD reagent lot and instrument affinity."""
    feats: list[tuple[str, float]] = []
    for feat in _feature_grams(lot.assay_code):
        feats.append((feat, 2.2))
    for marker in lot.biomarkers:
        for feat in _feature_grams(marker):
            feats.append((feat, 1.6))
    for analyzer in lot.compatible_analyzers:
        feats.append((f"anl:{analyzer.lower()}", 2.5))
        for feat in _feature_grams(analyzer):
            feats.append((feat, 1.3))
    feats.append((f"chan:{lot.channel_mode}", 1.5))
    feats.append((f"meth:{lot.methodology}", 1.4))
    feats.append((f"tests:{lot.tests_per_kit}", 1.0))
    for sample in lot.sample_types:
        feats.append((f"smp:{sample}", 1.1))
    return feats


def _query_features(query: EncodedAssayQuery) -> list[tuple[str, float]]:
    """Build weighted feature list for an encoded laboratory request."""
    feats: list[tuple[str, float]] = []
    for code in query.assay_codes:
        for feat in _feature_grams(code):
            feats.append((feat, 2.2))
    for feat in _feature_grams(query.normalized_query):
        feats.append((feat, 1.4))
    if query.analyzer:
        feats.append((f"anl:{query.analyzer.lower()}", 2.5))
        for feat in _feature_grams(query.analyzer):
            feats.append((feat, 1.3))
    if query.channel_mode != "ANY":
        feats.append((f"chan:{query.channel_mode}", 1.5))
    if query.methodology != "UNKNOWN":
        feats.append((f"meth:{query.methodology}", 1.4))
    if query.desired_tests_per_kit is not None:
        feats.append((f"tests:{query.desired_tests_per_kit}", 1.0))
    if query.sample_type != "unknown":
        feats.append((f"smp:{query.sample_type}", 1.1))
    return feats


class AnalyzerVectorIndex:
    """Dense feature-hashed similarity and analyzer compatibility recall engine."""

    def __init__(self, config: AnalyzerVecConfig | None = None) -> None:
        self.config = config or AnalyzerVecConfig()
        self._lots: dict[str, ReagentLotRecord] = {}
        self._vectors: dict[str, list[float]] = {}

    def build(self, lots: list[ReagentLotRecord]) -> AnalyzerIndexStats:
        """Encode and index dense embeddings for all reagent lots."""
        self._lots.clear()
        self._vectors.clear()
        for lot in lots:
            self._lots[lot.lot_id] = lot
            self._vectors[lot.lot_id] = _hash_project(_lot_features(lot), self.config.dim)
        return self.stats()

    def stats(self) -> AnalyzerIndexStats:
        """Return index statistics including closed/open channel counts."""
        closed_cnt = sum(1 for lot in self._lots.values() if lot.channel_mode == "CLOSED")
        open_cnt = sum(1 for lot in self._lots.values() if lot.channel_mode == "OPEN")
        return AnalyzerIndexStats(
            lot_count=len(self._lots),
            embedding_dim=self.config.dim,
            closed_channel_lots=closed_cnt,
            open_channel_lots=open_cnt,
        )

    def _is_channel_compatible(self, lot: ReagentLotRecord, query: EncodedAssayQuery) -> bool:
        if query.channel_mode == "ANY":
            return True
        if query.channel_mode == "OPEN":
            return lot.channel_mode == "OPEN"
        return lot.channel_mode == "CLOSED"

    def _is_analyzer_matched(self, lot: ReagentLotRecord, analyzer: str) -> bool:
        if not analyzer:
            return False
        target = analyzer.strip().lower()
        return any(
            target == cand.lower() or target in cand.lower() or cand.lower() in target
            for cand in lot.compatible_analyzers
        )

    def search(self, query: EncodedAssayQuery, top_k: int | None = None) -> list[VectorRecallHit]:
        """Compute dense cosine similarity fused with instrument and channel affinity."""
        if not self._lots or query.is_empty_query:
            return []
        q_feats = _query_features(query)
        if not q_feats:
            return []
        q_vec = _hash_project(q_feats, self.config.dim)
        limit = top_k if top_k is not None else max(query.top_k * 2, 10)

        scored: list[tuple[float, float, bool, bool, str]] = []
        for lot_id, lot in self._lots.items():
            cos_sim = _cosine_dot(q_vec, self._vectors[lot_id])
            if cos_sim < self.config.min_cosine_threshold:
                continue
            anl_match = self._is_analyzer_matched(lot, query.analyzer)
            chan_compat = self._is_channel_compatible(lot, query)

            score = cos_sim
            if anl_match:
                score += self.config.analyzer_exact_bonus
            if chan_compat and query.channel_mode != "ANY":
                score += self.config.channel_compat_bonus
            if query.methodology != "UNKNOWN" and lot.methodology == query.methodology:
                score += self.config.methodology_bonus
            if query.desired_tests_per_kit is not None and lot.tests_per_kit > 0:
                rel_diff = abs(lot.tests_per_kit - query.desired_tests_per_kit) / float(
                    query.desired_tests_per_kit
                )
                if rel_diff <= self.config.test_count_tolerance:
                    score += 0.12 * (1.0 - rel_diff / self.config.test_count_tolerance)

            scored.append((score, cos_sim, chan_compat, anl_match, lot_id))

        scored.sort(key=lambda item: (-item[0], -item[1], item[4]))
        hits: list[VectorRecallHit] = []
        for idx, (comp_score, cos_sim, chan_compat, anl_match, lot_id) in enumerate(
            scored[:limit], start=1
        ):
            lot = self._lots[lot_id]
            hits.append(
                VectorRecallHit(
                    lot_id=lot.lot_id,
                    sku_code=lot.sku_code,
                    assay_code=lot.assay_code,
                    cosine_sim=cos_sim,
                    compatibility_score=comp_score,
                    channel_compatible=chan_compat,
                    analyzer_matched=anl_match,
                    rank=idx,
                    exposure_propensity=lot.exposure_propensity,
                )
            )
        return hits
