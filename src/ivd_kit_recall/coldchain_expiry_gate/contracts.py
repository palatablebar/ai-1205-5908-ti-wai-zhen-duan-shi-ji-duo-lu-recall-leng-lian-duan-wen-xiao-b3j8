"""Contracts for cold-chain excursion gating, expiry windows, and rule arbitration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_RULE_PRECEDENCE: tuple[str, ...] = (
    "CIRCUIT_BREAKER_OPEN",
    "REGISTRY_LOT_BANNED",
    "COLDCHAIN_BREAK",
    "LOT_RECALLED",
    "LOT_EXPIRED",
    "INVALID_WINDOW",
    "OPEN_VIAL_EXCEEDED",
    "CHANNEL_MISMATCH",
    "NEAR_EXPIRY_WARN",
)

DEFAULT_HARD_BLOCK_RULES: frozenset[str] = frozenset(
    {
        "CIRCUIT_BREAKER_OPEN",
        "REGISTRY_LOT_BANNED",
        "COLDCHAIN_BREAK",
        "LOT_RECALLED",
        "LOT_EXPIRED",
        "INVALID_WINDOW",
        "OPEN_VIAL_EXCEEDED",
        "CHANNEL_MISMATCH",
    }
)


@dataclass(frozen=True)
class ColdchainGateConfig:
    """Thresholds and rule precedence configuration for cold-chain & expiry gating."""

    max_excursion_minutes: int = 120
    near_expiry_seconds: int = 2592000
    rule_precedence: tuple[str, ...] = DEFAULT_RULE_PRECEDENCE
    hard_block_rules: frozenset[str] = DEFAULT_HARD_BLOCK_RULES

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ColdchainGateConfig":
        """Build ColdchainGateConfig from defaults/policy JSON dictionaries."""
        base_prec = list(DEFAULT_RULE_PRECEDENCE)
        custom_prec = payload.get("rule_precedence")
        if isinstance(custom_prec, list) and custom_prec:
            merged: list[str] = ["CIRCUIT_BREAKER_OPEN", "REGISTRY_LOT_BANNED"]
            for rule in custom_prec:
                code = str(rule).strip().upper()
                if code and code not in merged:
                    merged.append(code)
            for rule in base_prec:
                if rule not in merged:
                    merged.append(rule)
            precedence = tuple(merged)
        else:
            precedence = DEFAULT_RULE_PRECEDENCE

        custom_hard = payload.get("hard_block_rules")
        if isinstance(custom_hard, list) and custom_hard:
            hard = frozenset(
                {"CIRCUIT_BREAKER_OPEN", "REGISTRY_LOT_BANNED"}
                | {str(item).strip().upper() for item in custom_hard if str(item).strip()}
            )
        else:
            hard = DEFAULT_HARD_BLOCK_RULES

        return cls(
            max_excursion_minutes=max(1, int(payload.get("max_excursion_minutes", 120))),
            near_expiry_seconds=max(0, int(payload.get("near_expiry_seconds", 2592000))),
            rule_precedence=precedence,
            hard_block_rules=hard,
        )


@dataclass(frozen=True)
class LotGateDecision:
    """Compliance evaluation outcome for one reagent lot under active policy hash."""

    lot_id: str
    sku_code: str
    allowed: bool
    block_dispatch: bool
    primary_reason: str
    triggered_rules: tuple[str, ...]
    near_expiry_warning: bool
    remaining_shelf_seconds: int
    policy_revision: int
    config_hash: str
    detail_message: str
    open_vial_remaining_hours: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize gate decision to dictionary."""
        return {
            "lot_id": self.lot_id,
            "sku_code": self.sku_code,
            "allowed": self.allowed,
            "block_dispatch": self.block_dispatch,
            "primary_reason": self.primary_reason,
            "triggered_rules": list(self.triggered_rules),
            "near_expiry_warning": self.near_expiry_warning,
            "remaining_shelf_seconds": self.remaining_shelf_seconds,
            "open_vial_remaining_hours": (
                round(self.open_vial_remaining_hours, 3)
                if self.open_vial_remaining_hours is not None
                else None
            ),
            "policy_revision": self.policy_revision,
            "config_hash": self.config_hash,
            "detail_message": self.detail_message,
        }


@dataclass(frozen=True)
class GateBatchSummary:
    """Aggregate gating breakdown across a batch of evaluated reagent lots."""

    total_evaluated: int
    allowed_count: int
    blocked_count: int
    near_expiry_count: int
    policy_revision: int
    config_hash: str
    blocked_by_reason: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        """Serialize batch summary to dictionary."""
        return {
            "total_evaluated": self.total_evaluated,
            "allowed_count": self.allowed_count,
            "blocked_count": self.blocked_count,
            "near_expiry_count": self.near_expiry_count,
            "policy_revision": self.policy_revision,
            "config_hash": self.config_hash,
            "blocked_by_reason": dict(sorted(self.blocked_by_reason.items())),
        }
