"""M2: OEM lexical BM25 + platform fitment recall with TRAP-43 empty-positive safe evaluation."""

from .facade import OemLexicalRecallEngine, evaluate_recall_bucket
from .models import (
    CatalogPartDoc,
    LexicalRecallHit,
    LexicalRecallOutcome,
    RecallBucketMetrics,
    RecallStatus,
)

__all__ = [
    "CatalogPartDoc",
    "LexicalRecallHit",
    "LexicalRecallOutcome",
    "OemLexicalRecallEngine",
    "RecallBucketMetrics",
    "RecallStatus",
    "evaluate_recall_bucket",
]
