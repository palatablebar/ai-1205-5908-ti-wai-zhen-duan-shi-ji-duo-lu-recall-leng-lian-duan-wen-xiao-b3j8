"""IPS inverse propensity weighting, quantile/RRF blending, LogSumExp, and OOD gate."""

from __future__ import annotations

import math

from ivd_kit_recall.analyzer_vec_recall.contracts import VectorRecallHit
from ivd_kit_recall.assay_query_encoder.contracts import (
    EncodedAssayQuery,
    SCENARIO_NEUTRAL,
)
from ivd_kit_recall.biomarker_lex_recall.contracts import LexicalRecallHit
from ivd_kit_recall.coldchain_expiry_gate.contracts import LotGateDecision
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot
from ivd_kit_recall.reagent_ips_blender.contracts import (
    BlendedCandidate,
    BlendedRecallResult,
    IpsBlenderConfig,
)
from ivd_kit_recall.reagent_ips_blender.ranking_policy import (
    LotRankingFeatures,
    guarded_ips_weight,
    rank_row_features,
)


def stable_log_sum_exp(scores: list[float]) -> float:
    """Numerically stable LogSumExp guarding empty, NaN, Inf, and overflow."""
    if not scores:
        return float("-inf")
    finite_scores = [val for val in scores if math.isfinite(val)]
    if not finite_scores:
        return float("-inf")
    max_val = max(finite_scores)
    shifted_sum = sum(math.exp(val - max_val) for val in finite_scores)
    return max_val + math.log(max(1e-300, shifted_sum))


def stable_softmax(logits: list[float], temperature: float = 1.0) -> list[float]:
    """ & Temperature-scaled max-shifted softmax over arbitrary logits."""
    if not logits:
        return []
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError(f"Temperature must be positive finite float, got {temperature}")
    sanitized = [val / temperature if math.isfinite(val) else -1e9 for val in logits]
    lse = stable_log_sum_exp(sanitized)
    if not math.isfinite(lse):
        uniform = 1.0 / len(logits)
        return [uniform] * len(logits)
    probs = [math.exp(val - lse) for val in sanitized]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(logits)
        return [uniform] * len(logits)
    return [p / total for p in probs]


def compute_clipped_ips_weight(
    propensity: float,
    min_propensity: float,
    max_propensity: float,
) -> float:
    """Compute clipped Inverse Propensity Score weight bounded against variance blowup."""
    if not math.isfinite(propensity) or propensity <= 0.0:
        clipped = min_propensity
    else:
        clipped = min(max_propensity, max(min_propensity, propensity))
    raw_ips = 0.5 / clipped
    # Bounded log-damped IPS factor prevents rare-lot noise from overriding strong relevance gaps
    return 1.0 + 0.35 * math.log1p(max(0.0, raw_ips - 0.5))


def _quantile_rank_scores(total_count: int, rank: int | None) -> float:
    """Convert 1-based channel rank into quantile percentile score in (0, 1]."""
    if rank is None or total_count <= 0:
        return 0.0
    return max(0.0, (total_count - rank + 1) / float(total_count))


class ReagentIpsBlender:
    """Multi-channel rank blender applying IPS debiasing, cold-chain filtering, and OOD check."""

    def __init__(self, config: IpsBlenderConfig | None = None) -> None:
        self.config = config or IpsBlenderConfig()
        self.active_snapshot = BanPolicySnapshot(
            revision=1,
            config_hash="0" * 64,
            banned_lots={},
            circuit_open=False,
            updated_at=0.0,
        )

    def sync_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        """Synchronize active policy revision and config_hash."""
        self.active_snapshot = snapshot

    def blend(
        self,
        query: EncodedAssayQuery,
        lex_hits: list[LexicalRecallHit],
        vec_hits: list[VectorRecallHit],
        gate_decisions: dict[str, LotGateDecision],
        top_k: int | None = None,
        ranking_features: dict[str, LotRankingFeatures] | None = None,
        scenario: str | None = None,
    ) -> BlendedRecallResult:
        """Fuse lexical + vector channels with IPS debiasing, compliance gate, scenario ranking, and OOD guard."""
        limit = top_k if top_k is not None else query.top_k
        policy_cfg = self.config.ranking
        scenario = scenario or getattr(query, "usage_scenario", None) or SCENARIO_NEUTRAL
        features_by_lot = ranking_features or {}

        # Collect quarantine notices for any recalled lots blocked by coldchain_expiry_gate
        recalled_ids: list[str] = []
        seen_ids: set[str] = set()
        for hit in lex_hits:
            if hit.lot_id not in seen_ids:
                seen_ids.add(hit.lot_id)
                recalled_ids.append(hit.lot_id)
        for hit in vec_hits:
            if hit.lot_id not in seen_ids:
                seen_ids.add(hit.lot_id)
                recalled_ids.append(hit.lot_id)

        quarantine_lots: list[dict[str, Any]] = []
        for lot_id in recalled_ids:
            decision = gate_decisions.get(lot_id)
            if decision is not None and decision.block_dispatch:
                quarantine_lots.append(decision.to_dict())

        # Guard empty query, empty recall channels, or circuit-open state
        if self.active_snapshot.circuit_open:
            return BlendedRecallResult(
                request_id=query.request_id,
                status="CIRCUIT_OPEN_BLOCKED",
                candidates=(),
                quarantine_lots=tuple(quarantine_lots),
                ood_rejected=False,
                max_calibrated_prob=0.0,
                max_raw_signal=0.0,
                policy_revision=self.active_snapshot.revision,
                config_hash=self.active_snapshot.config_hash,
                degraded_reason="Cold-chain circuit breaker is open; dispatch suspended",
            )

        if query.is_empty_query or (not lex_hits and not vec_hits):
            return BlendedRecallResult(
                request_id=query.request_id,
                status="EMPTY_RECALL",
                candidates=(),
                quarantine_lots=tuple(quarantine_lots),
                ood_rejected=False,
                max_calibrated_prob=0.0,
                max_raw_signal=0.0,
                policy_revision=self.active_snapshot.revision,
                config_hash=self.active_snapshot.config_hash,
                degraded_reason="Empty query or zero hits from lexical and vector recall channels",
            )

        lex_map = {hit.lot_id: hit for hit in lex_hits}
        vec_map = {hit.lot_id: hit for hit in vec_hits}
        n_lex = len(lex_hits)
        n_vec = len(vec_hits)
        max_lex_score = max((hit.bm25_score for hit in lex_hits), default=1.0) or 1.0
        max_vec_score = max((hit.compatibility_score for hit in vec_hits), default=1.0) or 1.0

        eligible_rows: list[dict[str, float | str | bool]] = []
        for lot_id in recalled_ids:
            decision = gate_decisions.get(lot_id)
            if decision is not None and decision.block_dispatch:
                continue
            l_hit = lex_map.get(lot_id)
            v_hit = vec_map.get(lot_id)
            l_rank = l_hit.rank if l_hit is not None else None
            v_rank = v_hit.rank if v_hit is not None else None
            l_score = l_hit.bm25_score if l_hit is not None else 0.0
            v_score = v_hit.compatibility_score if v_hit is not None else 0.0
            cos_sim = v_hit.cosine_sim if v_hit is not None else 0.0

            q_lex = _quantile_rank_scores(n_lex, l_rank)
            q_vec = _quantile_rank_scores(n_vec, v_rank)
            quantile_blend = (
                self.config.lex_weight * q_lex + self.config.vec_weight * q_vec
            )

            rrf_lex = (1.0 / (self.config.rrf_k + l_rank)) if l_rank is not None else 0.0
            rrf_vec = (1.0 / (self.config.rrf_k + v_rank)) if v_rank is not None else 0.0
            rrf_blend = self.config.lex_weight * rrf_lex + self.config.vec_weight * rrf_vec
            scaled_rrf = rrf_blend * (self.config.rrf_k + 1.0)

            norm_score = (
                self.config.lex_weight * (l_score / max_lex_score)
                + self.config.vec_weight * (v_score / max_vec_score)
            )

            propensity = (
                l_hit.exposure_propensity
                if l_hit is not None
                else (v_hit.exposure_propensity if v_hit is not None else 0.5)
            )
            raw_ips_weight = compute_clipped_ips_weight(
                propensity,
                self.config.min_propensity,
                self.config.max_propensity,
            )
            base_fusion = 0.40 * quantile_blend + 0.30 * scaled_rrf + 0.30 * norm_score
            relevance_logit = base_fusion * 4.0

            # Scenario-aware freshness/spec factors built from post-gate features.
            features = features_by_lot.get(lot_id)
            if features is None and decision is not None:
                features = LotRankingFeatures.from_gate_decision(decision)
            elif features is None:
                features = LotRankingFeatures(lot_id=lot_id)
            factor = rank_row_features(
                features,
                query.desired_tests_per_kit,
                decision_remaining_seconds=(
                    decision.remaining_shelf_seconds if decision is not None else None
                ),
                decision_open_remaining_hours=(
                    getattr(decision, "open_vial_remaining_hours", None)
                    if decision is not None
                    else None
                ),
                scenario=scenario,
                config=policy_cfg,
            )
            raw_remaining_seconds = features.remaining_shelf_seconds
            if raw_remaining_seconds <= 0.0 and decision is not None:
                raw_remaining_seconds = float(decision.remaining_shelf_seconds or 0.0)
            raw_open_remaining = features.open_vial_remaining_hours
            if raw_open_remaining is None and decision is not None:
                raw_open_remaining = getattr(decision, "open_vial_remaining_hours", None)
            # Clause C: the low-exposure IPS lift is guarded by expiry and spec
            # alignment so a near-expiry small pack cannot win on the boost alone.
            ips_weight = guarded_ips_weight(
                raw_ips_weight,
                factor["spec_fit"],
                factor["shelf_health"],
                policy_cfg,
            )
            # Exact match against a resolved alias (including catalog-published
            # new aliases) gives the carrier a bounded promotion; shared assay
            # aliases fire equally for all lots of the same assay and therefore
            # do not perturb the scenario ordering between sibling batches.
            alias_match_count = 0
            if l_hit is not None and query.biomarker_terms:
                matched_term_set = set(l_hit.matched_terms)
                alias_match_count = sum(
                    1 for term in query.biomarker_terms if term in matched_term_set
                )
            alias_bonus = self.config.alias_exact_bonus * min(2, alias_match_count)
            blended_logit = (
                relevance_logit * ips_weight
                + factor["scene_adjustment"]
                + alias_bonus
            )

            raw_signal = max(cos_sim, min(1.0, l_score / 5.0))
            sku_code = l_hit.sku_code if l_hit is not None else v_hit.sku_code  # type: ignore[union-attr]
            assay_code = l_hit.assay_code if l_hit is not None else v_hit.assay_code  # type: ignore[union-attr]
            near_warn = decision.near_expiry_warning if decision is not None else False
            gate_reason = decision.primary_reason if decision is not None else "PASS"

            eligible_rows.append(
                {
                    "lot_id": lot_id,
                    "sku_code": sku_code,
                    "assay_code": assay_code,
                    "lex_score": l_score,
                    "vec_score": v_score,
                    "quantile_score": quantile_blend,
                    "rrf_score": rrf_blend,
                    "ips_weight": ips_weight,
                    "raw_ips_weight": raw_ips_weight,
                    "blended_logit": blended_logit,
                    "raw_signal": raw_signal,
                    "analyzer_matched": bool(v_hit.analyzer_matched) if v_hit is not None else False,
                    "near_warn": near_warn,
                    "gate_reason": gate_reason,
                    "usage_scenario": scenario,
                    "freshness_score": factor["freshness_score"],
                    "shelf_health": factor["shelf_health"],
                    "open_health": factor["open_health"],
                    "spec_fit": factor["spec_fit"],
                    "scene_adjustment": factor["scene_adjustment"],
                    "alias_bonus": alias_bonus,
                    "remaining_shelf_seconds": raw_remaining_seconds,
                    "open_vial_remaining_hours": raw_open_remaining,
                }
            )

        # All recalled candidates were quarantined by cold-chain/expiry gate
        if not eligible_rows:
            return BlendedRecallResult(
                request_id=query.request_id,
                status="EMPTY_RECALL",
                candidates=(),
                quarantine_lots=tuple(quarantine_lots),
                ood_rejected=False,
                max_calibrated_prob=0.0,
                max_raw_signal=0.0,
                policy_revision=self.active_snapshot.revision,
                config_hash=self.active_snapshot.config_hash,
                degraded_reason="All recalled lots blocked by cold-chain or expiry gate",
            )

        eligible_rows.sort(
            key=lambda row: (-float(row["blended_logit"]), str(row["lot_id"]))
        )
        logits = [float(row["blended_logit"]) for row in eligible_rows]
        probs = stable_softmax(logits, temperature=self.config.temperature)
        max_prob = max(probs)
        max_raw_sig = max(float(row["raw_signal"]) for row in eligible_rows)
        any_analyzer_match = any(bool(row["analyzer_matched"]) for row in eligible_rows)
        # Instrument-model match across the raw vector channel (including lots the
        # gate later blocks) is the weakest domain signal: a garbled query that
        # only shares an analyzer model must still be refused.
        any_analyzer_match_all = any(bool(hit.analyzer_matched) for hit in vec_hits)
        analyzer_only_support = (
            bool(getattr(self.config, "analyzer_only_ood", True))
            and len(lex_hits) == 0
            and len(query.assay_codes) == 0
            and len(query.biomarker_terms) == 0
            and any_analyzer_match_all
        )

        # OOD rejection on weak raw semantic/lexical alignment or flat low probability
        no_domain_support = (
            len(lex_hits) == 0 and len(query.assay_codes) == 0 and not any_analyzer_match
        )
        weak_alignment_ood = max_raw_sig < self.config.ood_sim_threshold
        no_support_ood = no_domain_support and max_raw_sig < 0.35
        flat_prob_ood = (
            len(probs) >= 2
            and max_prob < self.config.ood_prob_threshold
            and len(lex_hits) == 0
        )
        ood_rejected = (
            weak_alignment_ood
            or no_support_ood
            or flat_prob_ood
            or analyzer_only_support
        )
        if ood_rejected:
            if analyzer_only_support:
                ood_reason_code = "ANALYZER_ONLY_NO_ASSAY_SUPPORT"
            elif weak_alignment_ood:
                ood_reason_code = "WEAK_RAW_ALIGNMENT"
            elif no_support_ood:
                ood_reason_code = "NO_DOMAIN_SUPPORT"
            else:
                ood_reason_code = "FLAT_CALIBRATED_PROB"
            return BlendedRecallResult(
                request_id=query.request_id,
                status="OOD_REJECTED",
                candidates=(),
                quarantine_lots=tuple(quarantine_lots),
                ood_rejected=True,
                max_calibrated_prob=max_prob,
                max_raw_signal=max_raw_sig,
                policy_revision=self.active_snapshot.revision,
                config_hash=self.active_snapshot.config_hash,
                degraded_reason=(
                    f"OOD query rejected [{ood_reason_code}]: "
                    f"max_raw_signal={max_raw_sig:.4f} "
                    f"max_calibrated_prob={max_prob:.4f}"
                ),
            )

        candidates: list[BlendedCandidate] = []
        for idx, (row, prob) in enumerate(zip(eligible_rows[:limit], probs[:limit]), start=1):
            candidates.append(
                BlendedCandidate(
                    lot_id=str(row["lot_id"]),
                    sku_code=str(row["sku_code"]),
                    assay_code=str(row["assay_code"]),
                    rank=idx,
                    lex_score=float(row["lex_score"]),
                    vec_score=float(row["vec_score"]),
                    quantile_score=float(row["quantile_score"]),
                    rrf_score=float(row["rrf_score"]),
                    ips_weight=float(row["ips_weight"]),
                    blended_logit=float(row["blended_logit"]),
                    calibrated_prob=prob,
                    near_expiry_warning=bool(row["near_warn"]),
                    gate_reason=str(row["gate_reason"]),
                    usage_scenario=str(row.get("usage_scenario", scenario)),
                    freshness_score=float(row.get("freshness_score", 0.0)),
                    shelf_health=float(row.get("shelf_health", 0.0)),
                    open_health=float(row.get("open_health", 0.0)),
                    spec_fit=float(row.get("spec_fit", 1.0)),
                    scene_adjustment=float(row.get("scene_adjustment", 0.0)),
                    alias_match_bonus=float(row.get("alias_bonus", 0.0)),
                    raw_ips_weight=float(row.get("raw_ips_weight", row["ips_weight"])),
                    remaining_shelf_seconds=float(row.get("remaining_shelf_seconds", 0.0) or 0.0),
                    open_vial_remaining_hours=row.get("open_vial_remaining_hours"),
                )
            )

        return BlendedRecallResult(
            request_id=query.request_id,
            status="OK",
            candidates=tuple(candidates),
            quarantine_lots=tuple(quarantine_lots),
            ood_rejected=False,
            max_calibrated_prob=max_prob,
            max_raw_signal=max_raw_sig,
            policy_revision=self.active_snapshot.revision,
            config_hash=self.active_snapshot.config_hash,
            degraded_reason="",
        )
