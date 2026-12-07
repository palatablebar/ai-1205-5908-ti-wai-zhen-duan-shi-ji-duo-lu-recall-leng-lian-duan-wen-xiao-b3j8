"""Okapi BM25 sparse inverted-index engine for IVD biomarkers and assay codes."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from ivd_kit_recall.assay_query_encoder.contracts import (
    EncodedAssayQuery,
    ReagentLotRecord,
)
from ivd_kit_recall.biomarker_lex_recall.contracts import (
    BiomarkerIndexStats,
    Bm25Config,
    LexicalRecallHit,
)

_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+(?:[-_/][a-zA-Z0-9]+)*|[\u4e00-\u9fff]{2,}")


def _extract_lex_terms(text: str) -> list[str]:
    """Extract normalized alphanumeric and Chinese biomarker terms."""
    terms: list[str] = []
    for raw in _TOKEN_RE.findall(text or ""):
        low = raw.lower()
        terms.append(low)
        if "-" in low or "/" in low or "_" in low:
            for part in re.split(r"[-_/]", low):
                if len(part) >= 2:
                    terms.append(part)
        if "\u4e00" <= low[0] <= "\u9fff" and len(low) > 2:
            for idx in range(len(low) - 1):
                terms.append(low[idx : idx + 2])
    return terms


class BiomarkerBm25Index:
    """In-memory Okapi BM25 inverted index over IVD reagent lot specifications."""

    def __init__(self, config: Bm25Config | None = None) -> None:
        self.config = config or Bm25Config()
        self._lots: dict[str, ReagentLotRecord] = {}
        self._doc_tf: dict[str, Counter[str]] = {}
        self._doc_len: dict[str, int] = {}
        self._biomarker_sets: dict[str, set[str]] = {}
        self._postings: dict[str, set[str]] = defaultdict(set)
        self._avg_dl: float = 0.0

    def build(self, lots: list[ReagentLotRecord]) -> BiomarkerIndexStats:
        """Build inverted index from normalized reagent lot records."""
        self._lots.clear()
        self._doc_tf.clear()
        self._doc_len.clear()
        self._biomarker_sets.clear()
        self._postings.clear()

        total_len = 0
        for lot in lots:
            self._lots[lot.lot_id] = lot
            weighted_terms: list[str] = []
            # Up-weight assay code and biomarkers/controlled aliases via field repetition
            weighted_terms.extend(_extract_lex_terms(lot.assay_code) * 3)
            marker_tokens: set[str] = set()
            marker_fields = (*lot.biomarkers, *lot.aliases)
            for marker in marker_fields:
                extracted = _extract_lex_terms(marker)
                weighted_terms.extend(extracted * 2)
                marker_tokens.update(extracted)
            weighted_terms.extend(_extract_lex_terms(lot.assay_name))
            weighted_terms.extend(_extract_lex_terms(lot.sku_code))
            weighted_terms.extend(_extract_lex_terms(f"{lot.tests_per_kit}T"))
            weighted_terms.extend(_extract_lex_terms(" ".join(lot.sample_types)))

            tf = Counter(weighted_terms)
            doc_len = sum(tf.values())
            self._doc_tf[lot.lot_id] = tf
            self._doc_len[lot.lot_id] = max(1, doc_len)
            self._biomarker_sets[lot.lot_id] = marker_tokens
            total_len += self._doc_len[lot.lot_id]
            for term in tf:
                self._postings[term].add(lot.lot_id)

        n_docs = len(self._lots)
        self._avg_dl = (total_len / n_docs) if n_docs > 0 else 1.0
        return self.stats()

    def stats(self) -> BiomarkerIndexStats:
        """Return index statistics."""
        return BiomarkerIndexStats(
            lot_count=len(self._lots),
            vocab_size=len(self._postings),
            avg_doc_len=self._avg_dl,
        )

    def _idf(self, term: str) -> float:
        """Compute Robertson-Sparck Jones BM25 IDF with positive floor."""
        n_docs = len(self._lots)
        if n_docs == 0:
            return 0.0
        df = len(self._postings.get(term, ()))
        return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))

    def search(self, query: EncodedAssayQuery, top_k: int | None = None) -> list[LexicalRecallHit]:
        """Execute BM25 scoring with assay-code and biomarker exact match boosts."""
        if not self._lots or query.is_empty_query or not query.tokens:
            return []

        limit = top_k if top_k is not None else max(query.top_k * 2, 10)
        query_terms = list(dict.fromkeys(query.tokens))
        candidate_ids: set[str] = set()
        for term in query_terms:
            candidate_ids.update(self._postings.get(term, ()))
        if not candidate_ids:
            return []

        scored: list[tuple[float, str, list[str]]] = []
        k1 = self.config.k1
        b = self.config.b
        avg_dl = max(1.0, self._avg_dl)

        for lot_id in candidate_ids:
            lot = self._lots[lot_id]
            tf_map = self._doc_tf[lot_id]
            dl = self._doc_len[lot_id]
            score = 0.0
            matched: list[str] = []

            for term in query_terms:
                tf = tf_map.get(term, 0)
                if tf <= 0:
                    continue
                matched.append(term)
                idf = self._idf(term)
                denom = tf + k1 * (1.0 - b + b * (dl / avg_dl))
                score += idf * ((tf * (k1 + 1.0)) / max(1e-9, denom))

            if lot.assay_code and lot.assay_code in query.assay_codes:
                score += self.config.assay_code_boost
            marker_overlap = self._biomarker_sets[lot_id].intersection(query_terms)
            if marker_overlap:
                score += self.config.biomarker_exact_boost * min(2, len(marker_overlap))
            if query.sample_type != "unknown" and query.sample_type in lot.sample_types:
                score += self.config.sample_match_boost

            if score > 0.0:
                scored.append((score, lot_id, matched))

        scored.sort(key=lambda item: (-item[0], item[1]))
        hits: list[LexicalRecallHit] = []
        for idx, (score, lot_id, matched) in enumerate(scored[:limit], start=1):
            lot = self._lots[lot_id]
            hits.append(
                LexicalRecallHit(
                    lot_id=lot.lot_id,
                    sku_code=lot.sku_code,
                    assay_code=lot.assay_code,
                    bm25_score=score,
                    matched_terms=tuple(matched),
                    rank=idx,
                    exposure_propensity=lot.exposure_propensity,
                )
            )
        return hits
