"""Dense instrument compatibility and channel-mode vector recall subpackage."""

from ivd_kit_recall.analyzer_vec_recall.contracts import (
    AnalyzerIndexStats,
    AnalyzerVecConfig,
    VectorRecallHit,
)
from ivd_kit_recall.analyzer_vec_recall.service import AnalyzerVecRecallService

__all__ = [
    "AnalyzerIndexStats",
    "AnalyzerVecConfig",
    "AnalyzerVecRecallService",
    "VectorRecallHit",
]
