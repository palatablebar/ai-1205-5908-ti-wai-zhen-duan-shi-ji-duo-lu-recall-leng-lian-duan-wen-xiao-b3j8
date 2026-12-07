"""Clinical IVD assay parser: project codes, test counts (T), sample types, and tokens."""

from __future__ import annotations

import re
import unicodedata

from ivd_kit_recall.assay_query_encoder.contracts import (
    AssayQueryInput,
    EncodedAssayQuery,
    ReagentLotRecord,
    resolve_usage_scenario,
)

_TESTS_PATTERN = re.compile(r"(?<!\d)(\d{2,4})\s*[tT](?:ests?)?(?![a-zA-Z0-9])")
_ALNUM_PATTERN = re.compile(r"[a-zA-Z0-9]+(?:[-_/][a-zA-Z0-9]+)*")
_CJK_SPAN_PATTERN = re.compile(r"[\u4e00-\u9fff]{2,}")

ASSAY_ALIAS_MAP: dict[str, str] = {
    "hs-ctni": "HS-CTNI",
    "ctni": "HS-CTNI",
    "troponin": "HS-CTNI",
    "肌钙蛋白": "HS-CTNI",
    "高敏肌钙蛋白i": "HS-CTNI",
    "pct": "PCT-QUANT",
    "procalcitonin": "PCT-QUANT",
    "降钙素原": "PCT-QUANT",
    "tsh": "TSH-3G",
    "促甲状腺激素": "TSH-3G",
    "nt-probnp": "NT-PROBNP",
    "probnp": "NT-PROBNP",
    "脑利钠肽前体": "NT-PROBNP",
    "hbv": "HBV-DNA",
    "hbv-dna": "HBV-DNA",
    "乙肝病毒核酸": "HBV-DNA",
    "sars-cov-2": "SARS-COV2",
    "sars-cov2": "SARS-COV2",
    "新冠核酸": "SARS-COV2",
    "hpv16": "HPV-16-18",
    "hpv18": "HPV-16-18",
    "alt": "ALT-IFCC",
    "gpt": "ALT-IFCC",
    "丙氨酸氨基转移酶": "ALT-IFCC",
    "谷丙转氨酶": "ALT-IFCC",
    "crea": "CREA-ENZ",
    "creatinine": "CREA-ENZ",
    "肌酐": "CREA-ENZ",
    "d-dimer": "D-DIMER",
    "ddimer": "D-DIMER",
    "d-二聚体": "D-DIMER",
    "mtb": "MTB-RIF",
    "结核分枝杆菌": "MTB-RIF",
}

METHODOLOGY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "CLIA": ("clia", "化学发光", "电化学发光", "发光", "cobas", "cl-2000i", "architect"),
    "PCR": ("pcr", "qpcr", "核酸", "dna", "rna", "abi 7500", "slan", "cfx96"),
    "BIO": ("bio", "生化", "速率法", "氧化酶法", "au5800", "7600", "bs-2000"),
    "COAG": ("coag", "凝血", "免疫比浊", "sysmex", "cs-5100", "d-dimer"),
}
SAMPLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "serum": ("serum", "血清"),
    "plasma": ("plasma", "血浆"),
    "whole_blood": ("whole_blood", "whole blood", "全血"),
    "swab": ("swab", "拭子", "咽拭子", "宫颈拭子"),
    "sputum": ("sputum", "痰液", "痰"),
    "urine": ("urine", "尿液", "尿"),
    "csf": ("csf", "脑脊液"),
}


def build_catalog_alias_map(lots: list[ReagentLotRecord]) -> dict[str, str]:
    """Build a dynamic alias vocabulary from the indexed catalog.

    The curated ``ASSAY_ALIAS_MAP`` is the shipped legacy lexicon.  After a
    catalog index update, newly published aliases live on lot records
    (``biomarkers`` / explicit ``aliases`` / assay code); harvesting them here
    makes the encoder recognise new aliases instead of letting the stale
    static vocabulary reject them.  Keys are NFKC-normalised lower-case terms
    mapping to the canonical upper-case assay code.  First registration wins
    on conflicting aliases so catalog order stays deterministic.
    """
    alias_map: dict[str, str] = {}
    for lot in lots:
        canonical = (lot.assay_code or "").strip().upper()
        if not canonical:
            continue
        terms = [canonical, *lot.biomarkers, *lot.aliases]
        for term in terms:
            key = normalize_assay_text(str(term)).lower()
            if len(key) < 2:
                continue
            alias_map.setdefault(key, canonical)
    return alias_map


def merge_alias_maps(
    static_map: dict[str, str] | None = None,
    catalog_alias_map: dict[str, str] | None = None,
) -> dict[str, str]:
    """Merge the shipped lexicon with catalog-derived aliases; catalog wins."""
    merged: dict[str, str] = dict(static_map or ASSAY_ALIAS_MAP)
    for key, canonical in (catalog_alias_map or {}).items():
        norm_key = str(key or "").strip().lower()
        norm_code = str(canonical or "").strip().upper()
        if norm_key and norm_code:
            merged[norm_key] = norm_code
    return merged


def normalize_assay_text(text: str) -> str:
    """Normalize unicode width, strip control characters, and collapse whitespace."""
    normalized = unicodedata.normalize("NFKC", text or "")
    cleaned = "".join(ch if ch.isprintable() else " " for ch in normalized)
    return " ".join(cleaned.split())


def tokenize_assay_text(text: str) -> list[str]:
    """Extract alphanumeric assay tokens plus CJK phrases and 2-char CJK bigrams."""
    normalized = normalize_assay_text(text)
    if not normalized:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        key = tok.lower()
        if key and key not in seen:
            seen.add(key)
            tokens.append(key)

    for match in _ALNUM_PATTERN.findall(normalized):
        _add(match)
        if "-" in match or "/" in match or "_" in match:
            for part in re.split(r"[-_/]", match):
                if len(part) >= 2:
                    _add(part)

    for span in _CJK_SPAN_PATTERN.findall(normalized):
        _add(span)
        for idx in range(len(span) - 1):
            _add(span[idx : idx + 2])
    return tokens


def extract_tests_per_kit(text: str) -> int | None:
    """Extract packaging test count such as 48T, 100T, 400T from query text."""
    match = _TESTS_PATTERN.search(normalize_assay_text(text))
    if not match:
        return None
    count = int(match.group(1))
    return count if 10 <= count <= 2000 else None


def infer_sample_type(text: str, explicit_sample: str) -> str:
    """Resolve specimen sample type using explicit field first, then query keywords."""
    if explicit_sample and explicit_sample != "unknown":
        return explicit_sample
    lowered = normalize_assay_text(text).lower()
    for sample_name, keywords in SAMPLE_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            return sample_name
    return "unknown"


def infer_channel_mode(text: str, explicit_channel: str) -> str:
    """Resolve closed vs open channel preference from explicit field or query text."""
    if explicit_channel in {"CLOSED", "OPEN"}:
        return explicit_channel
    lowered = normalize_assay_text(text).lower()
    if "开放" in lowered or "open" in lowered:
        return "OPEN"
    if "封闭" in lowered or "专机" in lowered or "closed" in lowered:
        return "CLOSED"
    return "ANY"


def infer_methodology(tokens: list[str], analyzer: str, normalized_query: str) -> str:
    """Infer assay methodology (CLIA/PCR/BIO/COAG) from tokens and instrument model."""
    combined = f"{normalized_query} {analyzer}".lower()
    token_set = set(tokens)
    for method, keywords in METHODOLOGY_KEYWORDS.items():
        for kw in keywords:
            if kw in token_set or kw in combined:
                return method
    return "UNKNOWN"


def encode_assay_query(
    request: AssayQueryInput,
    extra_alias_map: dict[str, str] | None = None,
) -> EncodedAssayQuery:
    """Parse raw clinical laboratory query into structured retrieval representation.

    ``extra_alias_map`` carries catalog-index-derived aliases (refreshed on
    every re-index) merged on top of the shipped static alias lexicon so that
    newly published aliases are recognised immediately after a catalog update.
    """
    warnings: list[str] = []
    combined_raw = " ".join(part for part in (request.raw_query, request.analyzer) if part).strip()
    normalized = normalize_assay_text(request.raw_query)
    is_empty = len(normalized) == 0
    if is_empty:
        warnings.append("EMPTY_RAW_QUERY")

    tokens = tokenize_assay_text(combined_raw)
    query_tokens = tokenize_assay_text(normalized)

    effective_alias_map = merge_alias_maps(ASSAY_ALIAS_MAP, extra_alias_map)

    assay_codes: list[str] = []
    biomarker_terms: list[str] = []
    lowered_full = normalized.lower()
    for alias, canonical in effective_alias_map.items():
        alias_key = alias.lower()
        if alias_key in lowered_full or alias_key in query_tokens:
            if canonical not in assay_codes:
                assay_codes.append(canonical)
            if alias_key not in biomarker_terms:
                biomarker_terms.append(alias_key)

    desired_tests = request.desired_tests_per_kit or extract_tests_per_kit(normalized)
    sample_type = infer_sample_type(normalized, request.sample_type)
    channel_mode = infer_channel_mode(normalized, request.channel_mode)
    methodology = infer_methodology(tokens, request.analyzer, normalized)
    usage_scenario = resolve_usage_scenario(
        request.usage_scenario,
        department=request.department,
        raw_query=request.raw_query,
    )

    if sample_type == "unknown":
        warnings.append("SAMPLE_TYPE_UNSPECIFIED")
    if desired_tests is None:
        warnings.append("TEST_COUNT_UNSPECIFIED")

    return EncodedAssayQuery(
        request_id=request.request_id,
        normalized_query=normalized,
        tokens=tuple(tokens),
        assay_codes=tuple(assay_codes),
        biomarker_terms=tuple(biomarker_terms),
        methodology=methodology,
        desired_tests_per_kit=desired_tests,
        sample_type=sample_type,
        analyzer=request.analyzer.strip(),
        channel_mode=channel_mode,
        request_ts=request.request_ts,
        top_k=request.top_k,
        is_empty_query=is_empty,
        parse_warnings=tuple(warnings),
        usage_scenario=usage_scenario,
    )
