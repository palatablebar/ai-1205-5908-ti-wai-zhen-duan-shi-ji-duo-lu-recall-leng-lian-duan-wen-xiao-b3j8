"""Service wrapper for IPS rank blending, calibration, OOD rejection, and policy sync."""

from __future__ import annotations

from typing import Any

from ivd_kit_recall.analyzer_vec_recall.contracts import VectorRecallHit
from ivd_kit_recall.assay_query_encoder.contracts import EncodedAssayQuery
from ivd_kit_recall.biomarker_lex_recall.contracts import LexicalRecallHit
from ivd_kit_recall.coldchain_expiry_gate.contracts import LotGateDecision
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot
from ivd_kit_recall.reagent_ips_blender.contracts import (
    BlendedRecallResult,
    IpsBlenderConfig,
)
from ivd_kit_recall.reagent_ips_blender.ips_rank_blender import (
    ReagentIpsBlender,
    stable_log_sum_exp,
    stable_softmax,
)
from ivd_kit_recall.reagent_ips_blender.ranking_policy import LotRankingFeatures


class ReagentIpsBlenderService:
    """Coordinates IPS-debiased fusion and policy config_hash synchronization."""

    def __init__(self, config: IpsBlenderConfig | dict[str, Any] | None = None) -> None:
        self.config = self._coerce_config(config)
        self._blender = ReagentIpsBlender(self.config)

    @staticmethod
    def _coerce_config(config: IpsBlenderConfig | dict[str, Any] | None) -> IpsBlenderConfig:
        if isinstance(config, dict):
            return IpsBlenderConfig.from_dict(config)
        if isinstance(config, IpsBlenderConfig):
            return config
        return IpsBlenderConfig()

    def update_config(self, config: IpsBlenderConfig | dict[str, Any]) -> None:
        """Replace blender config while preserving currently synced policy snapshot."""
        snapshot = self._blender.active_snapshot
        self.config = self._coerce_config(config)
        self._blender = ReagentIpsBlender(self.config)
        self._blender.sync_snapshot(snapshot)

    @property
    def active_config_hash(self) -> str:
        """Return currently synced policy config_hash."""
        return self._blender.active_snapshot.config_hash

    @property
    def policy_revision(self) -> int:
        """Return currently synced policy revision."""
        return self._blender.active_snapshot.revision

    def apply_policy_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        """Receive updated policy revision and config_hash from lot_ban_registry."""
        self._blender.sync_snapshot(snapshot)

    def blend_candidates(
        self,
        query: EncodedAssayQuery,
        lex_hits: list[LexicalRecallHit],
        vec_hits: list[VectorRecallHit],
        gate_decisions: dict[str, LotGateDecision],
        top_k: int | None = None,
        ranking_features: dict[str, LotRankingFeatures] | None = None,
        scenario: str | None = None,
    ) -> BlendedRecallResult:
        """Blend lexical and vector candidates through cold-chain gate and IPS calibration."""
        return self._blender.blend(
            query=query,
            lex_hits=lex_hits,
            vec_hits=vec_hits,
            gate_decisions=gate_decisions,
            top_k=top_k,
            ranking_features=ranking_features,
            scenario=scenario,
        )

    def calibrate_logits(self, logits: list[float], temperature: float | None = None) -> dict[str, Any]:
        """Expose temperature-scaled softmax and LogSumExp diagnostics for evaluation."""
        temp = self.config.temperature if temperature is None else temperature
        lse = stable_log_sum_exp([val / temp for val in logits] if logits else [])
        probs = stable_softmax(logits, temperature=temp)
        return {
            "temperature": temp,
            "log_sum_exp": lse,
            "probabilities": probs,
            "max_probability": max(probs) if probs else 0.0,
        }

    def summarize_result(self, result: BlendedRecallResult) -> dict[str, Any]:
        """Produce compact telemetry summary for a blended recall result."""
        return {
            "request_id": result.request_id,
            "status": result.status,
            "candidate_count": len(result.candidates),
            "quarantine_count": len(result.quarantine_lots),
            "ood_rejected": result.ood_rejected,
            "policy_revision": result.policy_revision,
            "config_hash": result.config_hash,
            "top_lot_id": result.candidates[0].lot_id if result.candidates else None,
        }
