"""Half-open cold-chain expiry guard and explicit multi-rule priority arbitration."""

from __future__ import annotations

import math

from ivd_kit_recall.assay_query_encoder.contracts import (
    EncodedAssayQuery,
    ReagentLotRecord,
)
from ivd_kit_recall.coldchain_expiry_gate.contracts import (
    ColdchainGateConfig,
    LotGateDecision,
)
from ivd_kit_recall.lot_ban_registry.contracts import BanPolicySnapshot


def check_half_open_expiry_window(
    now_ts: int,
    valid_from_ts: int,
    expiry_ts: int,
    near_expiry_seconds: int,
) -> tuple[list[str], int]:
    """Evaluate half-open shelf-life window [valid_from_ts, expiry_ts)."""
    rules: list[str] = []
    if valid_from_ts <= 0 or expiry_ts <= 0 or valid_from_ts >= expiry_ts:
        rules.append("INVALID_WINDOW")
        return rules, 0
    remaining = expiry_ts - now_ts
    # Half-open [start, end): now_ts == expiry_ts is strictly outside valid interval
    if now_ts < valid_from_ts or now_ts >= expiry_ts:
        rules.append("LOT_EXPIRED")
        return rules, remaining
    if near_expiry_seconds > 0 and remaining < near_expiry_seconds:
        rules.append("NEAR_EXPIRY_WARN")
    return rules, remaining


def check_coldchain_excursions(
    lot: ReagentLotRecord,
    max_excursion_minutes: int,
) -> bool:
    """Detect thermal excursion breach using lot temperature band and half-open duration."""
    if not math.isfinite(lot.temp_min_c) or not math.isfinite(lot.temp_max_c):
        return True
    if lot.temp_min_c >= lot.temp_max_c:
        return True
    for rec in lot.excursion_records:
        if not math.isfinite(rec.temp_c):
            return True
        out_of_band = rec.temp_c < lot.temp_min_c or rec.temp_c > lot.temp_max_c
        # Half-open safe excursion tolerance [0, max_excursion_minutes)
        if out_of_band and rec.duration_minutes >= max_excursion_minutes:
            return True
    return False


def arbitrate_rule_precedence(
    triggered: set[str],
    precedence: tuple[str, ...],
    hard_block_rules: frozenset[str],
) -> tuple[tuple[str, ...], str, bool]:
    """Arbitrate multiple simultaneous violations via explicit precedence table."""
    rank_map = {rule: idx for idx, rule in enumerate(precedence)}
    ordered = tuple(
        sorted(triggered, key=lambda code: (rank_map.get(code, len(rank_map)), code))
    )
    if not ordered:
        return (), "PASS", False
    primary = ordered[0]
    block_dispatch = any(rule in hard_block_rules for rule in ordered)
    return ordered, primary, block_dispatch


class ThermalExpiryGuard:
    """Deterministic cold-chain & shelf-life compliance evaluator synchronized with ban hash."""

    def __init__(self, config: ColdchainGateConfig | None = None) -> None:
        self.config = config or ColdchainGateConfig()
        self.active_snapshot = BanPolicySnapshot(
            revision=1,
            config_hash="0" * 64,
            banned_lots={},
            circuit_open=False,
            updated_at=0.0,
        )

    def sync_snapshot(self, snapshot: BanPolicySnapshot) -> None:
        """Update active ban snapshot and config_hash from lot_ban_registry."""
        self.active_snapshot = snapshot

    def evaluate_lot(
        self,
        lot: ReagentLotRecord,
        query: EncodedAssayQuery | None = None,
        reference_ts: int | None = None,
    ) -> LotGateDecision:
        """Evaluate all cold-chain, expiry, recall, open-vial, channel, and ban rules."""
        now_ts = (
            reference_ts
            if reference_ts is not None
            else (query.request_ts if query is not None else 1796428800)
        )
        triggered: set[str] = set()

        if self.active_snapshot.circuit_open:
            triggered.add("CIRCUIT_BREAKER_OPEN")
        if self.active_snapshot.is_lot_banned(lot.lot_id):
            triggered.add("REGISTRY_LOT_BANNED")
        if check_coldchain_excursions(lot, self.config.max_excursion_minutes):
            triggered.add("COLDCHAIN_BREAK")
        if lot.recalled:
            triggered.add("LOT_RECALLED")

        expiry_rules, remaining = check_half_open_expiry_window(
            now_ts=now_ts,
            valid_from_ts=lot.valid_from_ts,
            expiry_ts=lot.expiry_ts,
            near_expiry_seconds=self.config.near_expiry_seconds,
        )
        triggered.update(expiry_rules)

        if lot.open_vial_hours_limit > 0.0 and lot.open_vial_hours_used >= lot.open_vial_hours_limit:
            triggered.add("OPEN_VIAL_EXCEEDED")

        # Remaining open-vial stability budget after gate release; feeds ranking.
        if lot.open_vial_hours_limit > 0.0 and math.isfinite(lot.open_vial_hours_limit):
            open_vial_remaining = max(
                0.0, lot.open_vial_hours_limit - max(0.0, lot.open_vial_hours_used)
            )
        else:
            open_vial_remaining = None

        if query is not None and query.channel_mode in {"CLOSED", "OPEN"}:
            if lot.channel_mode != query.channel_mode:
                triggered.add("CHANNEL_MISMATCH")

        ordered, primary, block_dispatch = arbitrate_rule_precedence(
            triggered=triggered,
            precedence=self.config.rule_precedence,
            hard_block_rules=self.config.hard_block_rules,
        )
        near_warn = "NEAR_EXPIRY_WARN" in ordered
        allowed = not block_dispatch

        if allowed and near_warn:
            detail = f"Allowed with NEAR_EXPIRY_WARN ({remaining}s remaining)"
        elif allowed:
            detail = "Compliant with cold-chain and shelf-life policy"
        else:
            ban_note = self.active_snapshot.ban_reason(lot.lot_id)
            suffix = f" [registry={ban_note}]" if ban_note else ""
            detail = f"Blocked by {primary}; rules={','.join(ordered)}{suffix}"

        return LotGateDecision(
            lot_id=lot.lot_id,
            sku_code=lot.sku_code,
            allowed=allowed,
            block_dispatch=block_dispatch,
            primary_reason=primary,
            triggered_rules=ordered,
            near_expiry_warning=near_warn,
            remaining_shelf_seconds=remaining,
            policy_revision=self.active_snapshot.revision,
            config_hash=self.active_snapshot.config_hash,
            detail_message=detail,
            open_vial_remaining_hours=open_vial_remaining,
        )
