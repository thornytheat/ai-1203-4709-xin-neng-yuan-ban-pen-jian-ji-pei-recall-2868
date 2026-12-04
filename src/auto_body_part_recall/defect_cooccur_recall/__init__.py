"""M3: Time-windowed collision co-occurrence recall with TRAP-42 leakage & TRAP-53 batch invariance."""

from .facade import DefectCooccurRecallEngine
from .models import (
    CooccurCandidate,
    CooccurMatrixSnapshot,
    CooccurQuerySpec,
    HistoricalClaimSample,
)

__all__ = [
    "CooccurCandidate",
    "CooccurMatrixSnapshot",
    "CooccurQuerySpec",
    "DefectCooccurRecallEngine",
    "HistoricalClaimSample",
]
