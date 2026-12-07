"""Service interface for cold-chain expiry gating and policy version sync."""

from __future__ import annotations

from collections import Counter
from typing import Any

from ivd_kit_recall.assay_query_encoder.contracts import (
    EncodedAssayQuery,
    ReagentLotRecord,
)
from ivd_kit_recall.coldchain_expiry_gate.contracts import (
    ColdchainGateConfig,
    GateBatchSummary,
    LotGateDecision,
)
from ivd_kit_recall.coldchain_expiry_gate.thermal_expiry_guard import ThermalExpiryGuard
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot


class ColdchainExpiryGateService:
    """Evaluates reagent lots for cold-chain/expiry compliance under synced ban hash."""

    def __init__(self, config: ColdchainGateConfig | dict[str, Any] | None = None) -> None:
        if isinstance(config, dict):
            self.config = ColdchainGateConfig.from_dict(config)
        elif isinstance(config, ColdchainGateConfig):
            self.config = config
        else:
            self.config = ColdchainGateConfig()
        self._guard = ThermalExpiryGuard(self.config)

    @property
    def active_config_hash(self) -> str:
        """Return currently applied policy config_hash."""
        return self._guard.active_snapshot.config_hash

    @property
    def policy_revision(self) -> int:
        """Return currently applied policy revision."""
        return self._guard.active_snapshot.revision

    def apply_policy_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        """Receive and apply BanPolicySnapshot broadcast from lot_ban_registry."""
        self._guard.sync_snapshot(snapshot)

    def evaluate_lot(
        self,
        lot: ReagentLotRecord,
        query: EncodedAssayQuery | None = None,
        reference_ts: int | None = None,
    ) -> LotGateDecision:
        """Evaluate compliance rules for a single reagent lot."""
        return self._guard.evaluate_lot(lot, query=query, reference_ts=reference_ts)

    def filter_lots(
        self,
        lots: list[ReagentLotRecord],
        query: EncodedAssayQuery | None = None,
        reference_ts: int | None = None,
    ) -> tuple[dict[str, LotGateDecision], list[ReagentLotRecord], list[LotGateDecision]]:
        """Evaluate all lots and partition into (decision_map, eligible_lots, blocked_decisions)."""
        decisions: dict[str, LotGateDecision] = {}
        eligible: list[ReagentLotRecord] = []
        blocked: list[LotGateDecision] = []
        for lot in lots:
            decision = self.evaluate_lot(lot, query=query, reference_ts=reference_ts)
            decisions[lot.lot_id] = decision
            if decision.allowed:
                eligible.append(lot)
            else:
                blocked.append(decision)
        return decisions, eligible, blocked

    def summarize_decisions(self, decisions: list[LotGateDecision]) -> GateBatchSummary:
        """Compute aggregate counts and primary block reason breakdown."""
        blocked_reasons = Counter(d.primary_reason for d in decisions if d.block_dispatch)
        allowed_cnt = sum(1 for d in decisions if d.allowed)
        near_cnt = sum(1 for d in decisions if d.near_expiry_warning)
        return GateBatchSummary(
            total_evaluated=len(decisions),
            allowed_count=allowed_cnt,
            blocked_count=len(decisions) - allowed_cnt,
            near_expiry_count=near_cnt,
            policy_revision=self.policy_revision,
            config_hash=self.active_config_hash,
            blocked_by_reason=dict(blocked_reasons),
        )
