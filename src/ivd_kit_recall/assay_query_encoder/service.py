"""Public service interface for assay query encoding and lot catalog loading."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from ivd_kit_recall.assay_query_encoder.assay_parser import (
    build_catalog_alias_map,
    encode_assay_query,
    tokenize_assay_text,
)
from ivd_kit_recall.assay_query_encoder.contracts import (
    AssayQueryInput,
    EncodedAssayQuery,
    ReagentLotRecord,
)


class AssayQueryEncoderService:
    """Service orchestrating clinical IVD query encoding and reagent lot normalization."""

    def __init__(self) -> None:
        # Catalog-derived alias vocabulary; rebuilt on every catalog (re)index so
        # newly published aliases are recognised after a directory index update.
        self._catalog_alias_map: dict[str, str] = {}

    @property
    def catalog_alias_map(self) -> dict[str, str]:
        """Return the current catalog-derived alias -> canonical assay code map."""
        return dict(self._catalog_alias_map)

    def update_catalog_aliases(
        self, lots: list[ReagentLotRecord]
    ) -> dict[str, str]:
        """Rebuild the dynamic alias vocabulary from the indexed catalog lots."""
        self._catalog_alias_map = build_catalog_alias_map(lots)
        return self.catalog_alias_map

    def encode_request(
        self,
        payload: AssayQueryInput | dict[str, Any],
        alias_map: dict[str, str] | None = None,
    ) -> EncodedAssayQuery:
        """Encode either an AssayQueryInput instance or raw dictionary payload."""
        request = (
            payload
            if isinstance(payload, AssayQueryInput)
            else AssayQueryInput.from_dict(payload)
        )
        effective_aliases = (
            alias_map if alias_map is not None else self._catalog_alias_map
        )
        return encode_assay_query(request, extra_alias_map=effective_aliases)

    def encode_batch(
        self,
        payloads: list[AssayQueryInput | dict[str, Any]],
        alias_map: dict[str, str] | None = None,
    ) -> list[EncodedAssayQuery]:
        """Encode multiple assay query requests in order."""
        return [self.encode_request(item, alias_map=alias_map) for item in payloads]

    def tokenize_lot_document(self, lot: ReagentLotRecord) -> list[str]:
        """Build normalized searchable token stream for a reagent lot."""
        fields = [
            lot.assay_code,
            lot.assay_name,
            lot.sku_code,
            lot.methodology,
            f"{lot.tests_per_kit}T",
            " ".join(lot.biomarkers),
            " ".join(lot.aliases),
            " ".join(lot.sample_types),
            " ".join(lot.compatible_analyzers),
            lot.channel_mode,
        ]
        return tokenize_assay_text(" ".join(part for part in fields if part))

    def load_reagent_lots(self, json_path: str | Path) -> tuple[int, list[ReagentLotRecord]]:
        """Load reagent lot catalog JSON file and return (reference_ts, normalized lots)."""
        target = Path(json_path)
        with target.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        reference_ts = int(raw.get("reference_ts", 1796428800))
        raw_lots = raw.get("lots") or raw.get("dirty_lots") or []
        lots = [ReagentLotRecord.from_dict(item) for item in raw_lots if isinstance(item, dict)]
        return reference_ts, lots

    def load_assay_requests(self, json_path: str | Path) -> list[AssayQueryInput]:
        """Load clinical laboratory assay request payloads from JSON file."""
        target = Path(json_path)
        with target.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        raw_reqs = raw.get("requests") or raw.get("degraded_requests") or []
        return [AssayQueryInput.from_dict(item) for item in raw_reqs if isinstance(item, dict)]

    def summarize_catalog(self, lots: list[ReagentLotRecord]) -> dict[str, Any]:
        """Summarize methodologies, channel modes, and malformed field counts for a catalog."""
        method_counts = Counter(lot.methodology for lot in lots)
        channel_counts = Counter(lot.channel_mode for lot in lots)
        malformed_lots = [lot.lot_id for lot in lots if lot.malformed_fields]
        recalled_lots = [lot.lot_id for lot in lots if lot.recalled]
        return {
            "total_lots": len(lots),
            "methodology_breakdown": dict(method_counts),
            "channel_breakdown": dict(channel_counts),
            "malformed_lot_ids": malformed_lots,
            "recalled_lot_ids": recalled_lots,
        }

    def assess_query_completeness(self, query: EncodedAssayQuery) -> dict[str, Any]:
        """Return diagnostic flags showing which clinical constraints were extracted."""
        return {
            "request_id": query.request_id,
            "is_empty_query": query.is_empty_query,
            "has_assay_code": len(query.assay_codes) > 0,
            "has_analyzer": bool(query.analyzer),
            "has_test_count": query.desired_tests_per_kit is not None,
            "has_sample_type": query.sample_type != "unknown",
            "warning_count": len(query.parse_warnings),
            "warnings": list(query.parse_warnings),
        }
