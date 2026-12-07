"""Data contracts for assay query encoding and reagent lot representation."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

VALID_SAMPLE_TYPES = frozenset(
    {"serum", "plasma", "whole_blood", "swab", "sputum", "urine", "csf", "unknown"}
)
VALID_CHANNEL_MODES = frozenset({"CLOSED", "OPEN", "ANY"})
VALID_METHODOLOGIES = frozenset({"CLIA", "PCR", "BIO", "COAG", "UNKNOWN"})

# 取用场景（usage scenario）：融合排序据此在“短效先用（FEFO 减报废）”与
# “急诊稳定优先（减少换批/质控频次）”之间取舍。
SCENARIO_ROUTINE = "ROUTINE"  # 常规/门诊/日常请领：效期 FEFO，短效批次优先消耗
SCENARIO_EMERGENCY = "EMERGENCY"  # 急诊：长效期、开瓶余量充足、规格适配优先，减少换批质控
SCENARIO_NEUTRAL = "NEUTRAL"  # 未给出场景线索：中性新鲜度质量排序，不做场景偏向
VALID_USAGE_SCENARIOS = frozenset(
    {SCENARIO_ROUTINE, SCENARIO_EMERGENCY, SCENARIO_NEUTRAL}
)

_EMERGENCY_SCENE_TOKENS = (
    "急诊",
    "抢救",
    "应急",
    "emergency",
    "urgent",
)
_ROUTINE_SCENE_TOKENS = (
    "常规",
    "门诊",
    "日常",
    "普通",
    "routine",
    "outpatient",
    "ordinary",
    "fefo",
    "first_expiry",
)
_NEUTRAL_SCENE_TOKENS = ("neutral", "auto", "default", "unspecified", "none", "未知", "默认")


def _contains_any(text: str, tokens: tuple[str, ...]) -> bool:
    return any(token in text for token in tokens)


def normalize_usage_scenario(value: Any) -> str:
    """Normalize an explicit scenario label (English code or Chinese alias) to canonical code."""
    if value is None:
        return ""
    text = str(value).strip().lower()
    if not text:
        return ""
    compact = text.replace("-", "_").replace(" ", "_")
    if _contains_any(text, ("急诊", "抢救", "应急")) or _contains_any(compact, ("emergency", "urgent", "stat")):
        return SCENARIO_EMERGENCY
    if _contains_any(text, ("常规", "门诊", "日常", "普通")) or _contains_any(
        compact, ("routine", "outpatient", "ordinary", "fefo", "first_expiry")
    ):
        return SCENARIO_ROUTINE
    if _contains_any(compact, _NEUTRAL_SCENE_TOKENS):
        return SCENARIO_NEUTRAL
    # Unrecognized explicit labels are treated as neutral rather than guessed.
    return SCENARIO_NEUTRAL


def resolve_usage_scenario(
    explicit: Any = None,
    department: str = "",
    raw_query: str = "",
) -> str:
    """Resolve the dispatch usage scenario from explicit field, department, and query text.

    Priority: a concrete explicit scenario code (ROUTINE/EMERGENCY) wins; an
    explicit ``auto``/``neutral`` label or an absent field falls through to
    department/query keyword cues; no cue yields ``NEUTRAL``.
    """
    explicit_code = normalize_usage_scenario(explicit)
    if explicit_code in {SCENARIO_ROUTINE, SCENARIO_EMERGENCY}:
        return explicit_code

    context = f"{department or ''} {raw_query or ''}".lower()
    if _contains_any(context, _EMERGENCY_SCENE_TOKENS):
        return SCENARIO_EMERGENCY
    if _contains_any(context, _ROUTINE_SCENE_TOKENS):
        return SCENARIO_ROUTINE
    return SCENARIO_NEUTRAL


def _safe_float(value: Any, default: float) -> float:
    """Convert raw numeric field to finite float, falling back on NaN/Inf/invalid."""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _safe_int(value: Any, default: int) -> int:
    """Convert raw numeric field to integer with fallback."""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return default
    return parsed


@dataclass(frozen=True)
class AssayQueryInput:
    """Raw laboratory request payload submitted for IVD reagent kit recall."""

    request_id: str
    raw_query: str
    analyzer: str = ""
    channel_mode: str = "ANY"
    sample_type: str = "unknown"
    desired_tests_per_kit: int | None = None
    request_ts: int = 1796428800
    top_k: int = 5
    department: str = "临床检验科"
    usage_scenario: str = ""

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AssayQueryInput":
        """Build AssayQueryInput safely from JSON/HTTP request dictionary."""
        req_id = str(payload.get("request_id") or "REQ-ADHOC").strip()
        raw_q = str(payload.get("raw_query") or payload.get("query") or "").strip()
        analyzer = str(payload.get("analyzer") or "").strip()
        channel = str(payload.get("channel_mode") or "ANY").strip().upper()
        if channel not in VALID_CHANNEL_MODES:
            channel = "ANY"
        sample = str(payload.get("sample_type") or "unknown").strip().lower()
        if sample not in VALID_SAMPLE_TYPES:
            sample = "unknown"
        raw_tests = payload.get("desired_tests_per_kit")
        tests = _safe_int(raw_tests, 0) if raw_tests is not None else None
        if tests is not None and tests <= 0:
            tests = None
        req_ts = _safe_int(payload.get("request_ts"), 1796428800)
        top_k = max(1, min(50, _safe_int(payload.get("top_k"), 5)))
        dept = str(payload.get("department") or "临床检验科").strip()
        scenario_raw = (
            payload.get("usage_scenario")
            or payload.get("scenario")
            or payload.get("use_scenario")
            or payload.get("usage_scene")
            or payload.get("use_scene")
            or payload.get("scene")
            or payload.get("request_scene")
            or payload.get("dispatch_scene")
            or payload.get("request_scenario")
            or payload.get("business_scene")
            or payload.get("rank_scenario")
            or payload.get("取用场景")
            or payload.get("使用场景")
            or payload.get("场景")
            or ""
        )
        scenario = str(scenario_raw or "").strip()
        return cls(
            request_id=req_id,
            raw_query=raw_q,
            analyzer=analyzer,
            channel_mode=channel,
            sample_type=sample,
            desired_tests_per_kit=tests,
            request_ts=req_ts,
            top_k=top_k,
            department=dept,
            usage_scenario=scenario,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize input request to plain dictionary."""
        return {
            "request_id": self.request_id,
            "raw_query": self.raw_query,
            "analyzer": self.analyzer,
            "channel_mode": self.channel_mode,
            "sample_type": self.sample_type,
            "desired_tests_per_kit": self.desired_tests_per_kit,
            "request_ts": self.request_ts,
            "top_k": self.top_k,
            "department": self.department,
            "usage_scenario": self.usage_scenario,
        }


@dataclass(frozen=True)
class EncodedAssayQuery:
    """Normalized representation of an IVD reagent retrieval request."""

    request_id: str
    normalized_query: str
    tokens: tuple[str, ...]
    assay_codes: tuple[str, ...]
    biomarker_terms: tuple[str, ...]
    methodology: str
    desired_tests_per_kit: int | None
    sample_type: str
    analyzer: str
    channel_mode: str
    request_ts: int
    top_k: int
    is_empty_query: bool
    parse_warnings: tuple[str, ...] = ()
    usage_scenario: str = SCENARIO_NEUTRAL

    def to_dict(self) -> dict[str, Any]:
        """Serialize encoded query to JSON-compatible dictionary."""
        return {
            "request_id": self.request_id,
            "normalized_query": self.normalized_query,
            "tokens": list(self.tokens),
            "assay_codes": list(self.assay_codes),
            "biomarker_terms": list(self.biomarker_terms),
            "methodology": self.methodology,
            "desired_tests_per_kit": self.desired_tests_per_kit,
            "sample_type": self.sample_type,
            "analyzer": self.analyzer,
            "channel_mode": self.channel_mode,
            "request_ts": self.request_ts,
            "top_k": self.top_k,
            "is_empty_query": self.is_empty_query,
            "parse_warnings": list(self.parse_warnings),
            "usage_scenario": self.usage_scenario,
        }


@dataclass(frozen=True)
class ExcursionRecord:
    """Single cold-chain temperature excursion event recorded for a reagent lot."""

    temp_c: float
    duration_minutes: int
    recorded_ts: int


@dataclass(frozen=True)
class ReagentLotRecord:
    """Normalized catalog and cold-chain ledger entry for one IVD reagent lot."""

    lot_id: str
    sku_code: str
    assay_code: str
    assay_name: str
    methodology: str
    biomarkers: tuple[str, ...]
    tests_per_kit: int
    sample_types: tuple[str, ...]
    compatible_analyzers: tuple[str, ...]
    channel_mode: str
    storage_mode: str
    temp_min_c: float
    temp_max_c: float
    valid_from_ts: int
    expiry_ts: int
    open_vial_hours_used: float
    open_vial_hours_limit: float
    excursion_records: tuple[ExcursionRecord, ...] = ()
    recalled: bool = False
    exposure_propensity: float = 0.5
    stock_kits: int = 0
    aliases: tuple[str, ...] = ()
    malformed_fields: tuple[str, ...] = field(default=())

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ReagentLotRecord":
        """Parse and sanitize raw lot dictionary, tracking malformed numeric fields."""
        malformed: list[str] = []
        lot_id = str(payload.get("lot_id") or "UNKNOWN-LOT").strip()
        sku_code = str(payload.get("sku_code") or "UNKNOWN-SKU").strip()
        assay_code = str(payload.get("assay_code") or "").strip().upper()
        assay_name = str(payload.get("assay_name") or "").strip()
        methodology = str(payload.get("methodology") or "UNKNOWN").strip().upper()
        if methodology not in VALID_METHODOLOGIES:
            methodology = "UNKNOWN"

        biomarkers = tuple(
            str(item).strip() for item in (payload.get("biomarkers") or []) if str(item).strip()
        )
        raw_tests = payload.get("tests_per_kit")
        tests_per_kit = _safe_int(raw_tests, 0)
        if tests_per_kit <= 0:
            malformed.append("tests_per_kit")
            tests_per_kit = 100

        sample_types = tuple(
            str(item).strip().lower()
            for item in (payload.get("sample_types") or [])
            if str(item).strip()
        )
        analyzers = tuple(
            str(item).strip()
            for item in (payload.get("compatible_analyzers") or [])
            if str(item).strip()
        )
        channel_mode = str(payload.get("channel_mode") or "CLOSED").strip().upper()
        if channel_mode not in {"CLOSED", "OPEN"}:
            channel_mode = "CLOSED"

        storage_mode = str(payload.get("storage_mode") or "REFRIGERATED_2_8C").strip().upper()
        raw_tmin = payload.get("temp_min_c")
        raw_tmax = payload.get("temp_max_c")
        temp_min_c = _safe_float(raw_tmin, float("nan"))
        temp_max_c = _safe_float(raw_tmax, float("nan"))
        if not math.isfinite(temp_min_c):
            malformed.append("temp_min_c")
            temp_min_c = 2.0
        if not math.isfinite(temp_max_c):
            malformed.append("temp_max_c")
            temp_max_c = 8.0

        valid_from_ts = _safe_int(payload.get("valid_from_ts"), 0)
        expiry_ts = _safe_int(payload.get("expiry_ts"), 0)
        open_used = max(0.0, _safe_float(payload.get("open_vial_hours_used"), 0.0))
        open_limit = max(0.0, _safe_float(payload.get("open_vial_hours_limit"), 0.0))

        excursions: list[ExcursionRecord] = []
        for entry in payload.get("excursion_records") or []:
            if not isinstance(entry, dict):
                continue
            temp_val = _safe_float(entry.get("temp_c"), float("nan"))
            dur_val = _safe_int(entry.get("duration_minutes"), 0)
            rec_ts = _safe_int(entry.get("recorded_ts"), 0)
            if not math.isfinite(temp_val):
                malformed.append("excursion_temp_c")
                temp_val = temp_max_c + 10.0
            excursions.append(
                ExcursionRecord(
                    temp_c=temp_val,
                    duration_minutes=max(0, dur_val),
                    recorded_ts=rec_ts,
                )
            )

        raw_prop = _safe_float(payload.get("exposure_propensity"), float("nan"))
        if not math.isfinite(raw_prop) or raw_prop <= 0.0:
            malformed.append("exposure_propensity")
            propensity = 0.5
        else:
            propensity = min(1.0, raw_prop)

        stock_kits = max(0, _safe_int(payload.get("stock_kits"), 0))

        raw_aliases = payload.get("aliases")
        if isinstance(raw_aliases, str):
            raw_aliases = [raw_aliases]
        alias_items = list(raw_aliases) if isinstance(raw_aliases, list) else []
        if payload.get("alias"):
            alias_items.append(payload.get("alias"))
        aliases = tuple(
            str(item).strip()
            for item in alias_items
            if item is not None and str(item).strip()
        )
        return cls(
            lot_id=lot_id,
            sku_code=sku_code,
            assay_code=assay_code,
            assay_name=assay_name,
            methodology=methodology,
            biomarkers=biomarkers,
            tests_per_kit=tests_per_kit,
            sample_types=sample_types,
            compatible_analyzers=analyzers,
            channel_mode=channel_mode,
            storage_mode=storage_mode,
            temp_min_c=temp_min_c,
            temp_max_c=temp_max_c,
            valid_from_ts=valid_from_ts,
            expiry_ts=expiry_ts,
            open_vial_hours_used=open_used,
            open_vial_hours_limit=open_limit,
            excursion_records=tuple(excursions),
            recalled=bool(payload.get("recalled", False)),
            exposure_propensity=propensity,
            stock_kits=stock_kits,
            aliases=aliases,
            malformed_fields=tuple(malformed),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize reagent lot record to dictionary."""
        return {
            "lot_id": self.lot_id,
            "sku_code": self.sku_code,
            "assay_code": self.assay_code,
            "assay_name": self.assay_name,
            "methodology": self.methodology,
            "biomarkers": list(self.biomarkers),
            "tests_per_kit": self.tests_per_kit,
            "sample_types": list(self.sample_types),
            "compatible_analyzers": list(self.compatible_analyzers),
            "channel_mode": self.channel_mode,
            "storage_mode": self.storage_mode,
            "temp_min_c": self.temp_min_c,
            "temp_max_c": self.temp_max_c,
            "valid_from_ts": self.valid_from_ts,
            "expiry_ts": self.expiry_ts,
            "open_vial_hours_used": self.open_vial_hours_used,
            "open_vial_hours_limit": self.open_vial_hours_limit,
            "excursion_records": [
                {
                    "temp_c": ex.temp_c,
                    "duration_minutes": ex.duration_minutes,
                    "recorded_ts": ex.recorded_ts,
                }
                for ex in self.excursion_records
            ],
            "recalled": self.recalled,
            "exposure_propensity": self.exposure_propensity,
            "stock_kits": self.stock_kits,
            "aliases": list(self.aliases),
            "malformed_fields": list(self.malformed_fields),
        }
