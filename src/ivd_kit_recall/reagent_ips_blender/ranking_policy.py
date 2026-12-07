"""Scenario-aware freshness/spec ranking policy and exposure-weight alignment guard.

The fused ranker previously multiplied the whole relevance fusion by a clipped
IPS weight (inverse propensity).  Because that multiplier is a debiasing
correction rather than a relevance signal, an extremely low-exposure
near-expiry small pack could be lifted above a spec-matching full-size pack
purely by the boost (ranking distortion).  This module:

1. normalises post-gate shelf-life and open-vial remaining duration into
   bounded health factors;
2. damps the IPS *lift above 1* according to spec fit and shelf freshness so
   low-exposure weighting still de-biases rare lots but cannot override
   expiry/spec alignment;
3. applies a bounded, scenario-dependent ranking adjustment:
   - ``ROUTINE``  : FEFO (short remaining shelf/open time first, reduce waste);
   - ``EMERGENCY``: stability/spec/stock first (avoid frequent lot switches and
     the associated QC workload);
   - ``NEUTRAL``  : a small quality tilt towards longer usable lifetime.

All functions are pure and deterministic so they can be unit-tested directly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ivd_kit_recall.assay_query_encoder.contracts import (
    SCENARIO_EMERGENCY,
    SCENARIO_NEUTRAL,
    SCENARIO_ROUTINE,
    ReagentLotRecord,
)

DEFAULT_SHELF_HORIZON_SECONDS = 120 * 24 * 3600  # 120 days saturation horizon
DEFAULT_OPEN_HORIZON_HOURS = 720.0  # 30 days of open-vial machine hours


def clamp01(value: float) -> float:
    """Clamp a finite numeric value into [0, 1]; non-finite becomes 0."""
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


def spec_alignment(lot_tests_per_kit: int | float | None, desired_tests_per_kit: int | None) -> float:
    """Return packaging-spec fit in [0, 1].

    Exact match -> 1.  Missing desired count or unknown lot size is neutral
    (1.0) so callers without spec data keep legacy behaviour.  Mismatch decays
    smoothly with relative deviation (Gaussian with ``scale=0.5`` by default),
    so a 50T pack against a 100T request scores ~0.37 while a 48T pack against
    48T scores 1.
    """
    if desired_tests_per_kit is None or desired_tests_per_kit <= 0:
        return 1.0
    if lot_tests_per_kit is None or lot_tests_per_kit <= 0:
        return 1.0
    desired = float(desired_tests_per_kit)
    relative_diff = abs(float(lot_tests_per_kit) - desired) / desired
    return math.exp(-((relative_diff / 0.5) ** 2))


def shelf_health(remaining_shelf_seconds: float | int | None, horizon_seconds: float) -> float:
    """Normalise remaining shelf life into [0, 1] against a saturation horizon."""
    if remaining_shelf_seconds is None:
        return 0.0
    remaining = float(remaining_shelf_seconds)
    if not math.isfinite(remaining) or remaining <= 0.0:
        return 0.0
    if horizon_seconds is None or horizon_seconds <= 0:
        return 1.0
    return clamp01(remaining / float(horizon_seconds))


def open_vial_health(
    open_remaining_hours: float | None,
    open_limit_hours: float | None = 0.0,
    horizon_hours: float = DEFAULT_OPEN_HORIZON_HOURS,
) -> float:
    """Normalise remaining open-vial usable duration into [0, 1].

    Combines the fraction of the labelled open-vial stability budget left with
    an absolute remaining-hours horizon so both short-stability and
    long-stability packs are compared fairly.  Missing data is neutral (0.5).
    """
    if open_remaining_hours is None:
        return 0.5
    remaining = float(open_remaining_hours)
    if not math.isfinite(remaining) or remaining <= 0.0:
        return 0.0
    absolute_part = clamp01(remaining / max(1e-9, float(horizon_hours))) if horizon_hours > 0 else 1.0
    if open_limit_hours and float(open_limit_hours) > 0:
        budget_part = clamp01(remaining / float(open_limit_hours))
    else:
        budget_part = absolute_part
    return 0.5 * budget_part + 0.5 * absolute_part


@dataclass(frozen=True)
class RankingPolicyConfig:
    """Tunable weights and horizons for scenario-aware ranking and IPS guard."""

    shelf_horizon_seconds: float = DEFAULT_SHELF_HORIZON_SECONDS
    open_horizon_hours: float = DEFAULT_OPEN_HORIZON_HOURS
    spec_fit_decay: float = 0.5
    # Minimum fraction of the raw IPS lift retained for badly aligned lots
    # (0 removes the boost almost entirely; 1 restores legacy unguarded IPS).
    ips_lift_floor: float = 0.15
    ips_spec_weight: float = 0.55
    ips_shelf_weight: float = 0.45
    neutral_quality_weight: float = 0.30
    fefo_bonus_max: float = 1.30
    emergency_stability_max: float = 0.70
    emergency_shelf_weight: float = 0.45
    emergency_open_weight: float = 0.25
    emergency_spec_weight: float = 0.30
    stock_bonus_max: float = 0.15
    stock_horizon_kits: float = 24.0

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "RankingPolicyConfig":
        """Build ranking policy config from the ``ips_blender.ranking`` JSON block."""
        data = payload if isinstance(payload, dict) else {}

        def _num(key: str, default: float, low: float | None = None, high: float | None = None) -> float:
            try:
                value = float(data.get(key, default))
            except (TypeError, ValueError):
                value = default
            if not math.isfinite(value):
                value = default
            if low is not None:
                value = max(low, value)
            if high is not None:
                value = min(high, value)
            return value

        return cls(
            shelf_horizon_seconds=_num("shelf_horizon_seconds", DEFAULT_SHELF_HORIZON_SECONDS, 1.0),
            open_horizon_hours=_num("open_horizon_hours", DEFAULT_OPEN_HORIZON_HOURS, 1.0),
            spec_fit_decay=_num("spec_fit_decay", 0.5, 0.05, 5.0),
            ips_lift_floor=_num("ips_lift_floor", 0.15, 0.0, 1.0),
            ips_spec_weight=_num("ips_spec_weight", 0.55, 0.0, 1.0),
            ips_shelf_weight=_num("ips_shelf_weight", 0.45, 0.0, 1.0),
            neutral_quality_weight=_num("neutral_quality_weight", 0.30, 0.0, 2.0),
            fefo_bonus_max=_num("fefo_bonus_max", 0.70, 0.0, 3.0),
            emergency_stability_max=_num("emergency_stability_max", 0.70, 0.0, 3.0),
            emergency_shelf_weight=_num("emergency_shelf_weight", 0.45, 0.0, 1.0),
            emergency_open_weight=_num("emergency_open_weight", 0.25, 0.0, 1.0),
            emergency_spec_weight=_num("emergency_spec_weight", 0.30, 0.0, 1.0),
            stock_bonus_max=_num("stock_bonus_max", 0.15, 0.0, 2.0),
            stock_horizon_kits=_num("stock_horizon_kits", 24.0, 1.0),
        )


@dataclass(frozen=True)
class LotRankingFeatures:
    """Post-gate ranking features for one eligible lot."""

    lot_id: str
    remaining_shelf_seconds: float = 0.0
    open_vial_remaining_hours: float | None = None
    open_vial_limit_hours: float = 0.0
    tests_per_kit: int = 0
    stock_kits: int = 0

    @classmethod
    def from_lot(cls, lot: ReagentLotRecord, request_ts: int) -> "LotRankingFeatures":
        """Build ranking features directly from a normalized catalog lot."""
        remaining = float(lot.expiry_ts - request_ts) if lot.expiry_ts > 0 else 0.0
        open_remaining: float | None
        if lot.open_vial_hours_limit > 0.0:
            open_remaining = max(
                0.0, lot.open_vial_hours_limit - max(0.0, lot.open_vial_hours_used)
            )
        else:
            open_remaining = None
        return cls(
            lot_id=lot.lot_id,
            remaining_shelf_seconds=remaining,
            open_vial_remaining_hours=open_remaining,
            open_vial_limit_hours=lot.open_vial_hours_limit,
            tests_per_kit=lot.tests_per_kit,
            stock_kits=lot.stock_kits,
        )

    @classmethod
    def from_gate_decision(cls, decision: Any) -> "LotRankingFeatures":
        """Build minimal features from a ``LotGateDecision`` (direct blender use)."""
        open_remaining = getattr(decision, "open_vial_remaining_hours", None)
        return cls(
            lot_id=str(decision.lot_id),
            remaining_shelf_seconds=float(getattr(decision, "remaining_shelf_seconds", 0) or 0.0),
            open_vial_remaining_hours=open_remaining,
            open_vial_limit_hours=0.0,
            tests_per_kit=0,
            stock_kits=0,
        )


def spec_fit_for(
    features: LotRankingFeatures,
    desired_tests_per_kit: int | None,
    config: RankingPolicyConfig | None = None,
) -> float:
    """Compute spec fit with the configured Gaussian decay scale."""
    cfg = config or RankingPolicyConfig()
    if desired_tests_per_kit is None or desired_tests_per_kit <= 0:
        return 1.0
    if features.tests_per_kit <= 0:
        return 1.0
    desired = float(desired_tests_per_kit)
    relative_diff = abs(float(features.tests_per_kit) - desired) / desired
    return math.exp(-((relative_diff / max(1e-6, cfg.spec_fit_decay)) ** 2))


def guarded_ips_weight(
    raw_ips_weight: float,
    spec_fit: float,
    shelf_health_value: float,
    config: RankingPolicyConfig | None = None,
) -> float:
    """Damp the IPS *lift above 1* using expiry and spec alignment.

    The raw clipped IPS weight (``compute_clipped_ips_weight``) is unchanged
    for unit-test compatibility; ranking uses this guarded effective weight so
    that a near-expiry / spec-mismatched low-exposure lot cannot rely on the
    inverse-propensity boost alone to overtake a well-aligned full-size pack.
    """
    cfg = config or RankingPolicyConfig()
    alignment = clamp01(
        cfg.ips_spec_weight * clamp01(spec_fit)
        + cfg.ips_shelf_weight * clamp01(shelf_health_value)
    )
    retention = clamp01(cfg.ips_lift_floor + (1.0 - cfg.ips_lift_floor) * alignment)
    return 1.0 + max(0.0, float(raw_ips_weight) - 1.0) * retention


def stock_fit(features: LotRankingFeatures, config: RankingPolicyConfig | None = None) -> float:
    """Normalise available stock against the configured horizon stock level."""
    cfg = config or RankingPolicyConfig()
    if features.stock_kits <= 0 or cfg.stock_horizon_kits <= 0:
        return 0.5 if features.stock_kits <= 0 else 1.0
    return clamp01(float(features.stock_kits) / cfg.stock_horizon_kits)


def scene_adjustment(
    scenario: str,
    shelf_health_value: float,
    open_health_value: float,
    spec_fit_value: float,
    stock_fit_value: float,
    config: RankingPolicyConfig | None = None,
) -> float:
    """Return the bounded additive logit adjustment for the dispatch scenario.

    The adjustment is deliberately bounded (sub-logit scale) so relevance and
    the debiased fusion remain dominant; the scenario policy resolves near-ties
    and applies the documented FEFO / emergency-stability trade-off.
    """
    cfg = config or RankingPolicyConfig()
    shelf = clamp01(shelf_health_value)
    open_h = clamp01(open_health_value)
    spec = clamp01(spec_fit_value)
    stock = clamp01(stock_fit_value)
    quality = 0.5 * shelf + 0.5 * open_h

    if scenario == SCENARIO_EMERGENCY:
        stability = (
            cfg.emergency_shelf_weight * shelf
            + cfg.emergency_open_weight * open_h
            + cfg.emergency_spec_weight * spec
        )
        return (
            cfg.emergency_stability_max * clamp01(stability)
            + cfg.stock_bonus_max * stock
        )

    if scenario == SCENARIO_ROUTINE:
        # FEFO/FIFO urgency: less remaining shelf or open-vial stability ->
        # consume first to minimise expiry waste.
        urgency = 1.0 - clamp01(0.6 * shelf + 0.4 * open_h)
        return cfg.fefo_bonus_max * clamp01(urgency)

    # NEUTRAL / unknown: gentle preference for longer usable lifetime.
    return cfg.neutral_quality_weight * clamp01(quality)


def rank_row_features(
    features: LotRankingFeatures,
    desired_tests_per_kit: int | None,
    decision_remaining_seconds: int | float | None,
    decision_open_remaining_hours: float | None,
    scenario: str,
    config: RankingPolicyConfig | None = None,
) -> dict[str, float]:
    """Compute all ranking factors for one candidate row in one call."""
    cfg = config or RankingPolicyConfig()
    remaining = features.remaining_shelf_seconds
    if remaining <= 0.0 and decision_remaining_seconds is not None:
        remaining = float(decision_remaining_seconds or 0.0)
    open_remaining = features.open_vial_remaining_hours
    if open_remaining is None:
        open_remaining = decision_open_remaining_hours

    h_shelf = shelf_health(remaining, cfg.shelf_horizon_seconds)
    h_open = open_vial_health(
        open_remaining, features.open_vial_limit_hours, cfg.open_horizon_hours
    )
    spec = spec_fit_for(features, desired_tests_per_kit, cfg)
    stock = stock_fit(features, cfg)
    freshness = 0.5 * h_shelf + 0.5 * h_open
    adjustment = scene_adjustment(
        scenario or SCENARIO_NEUTRAL, h_shelf, h_open, spec, stock, cfg
    )
    return {
        "shelf_health": h_shelf,
        "open_health": h_open,
        "freshness_score": freshness,
        "spec_fit": spec,
        "stock_fit": stock,
        "scene_adjustment": adjustment,
    }
