"""M6: Scale-invariant multi-channel RRF/percentile fusion with IPS exposure de-biasing (TRAP-50)."""

from .facade import UrgencyRankMerger, compute_ips_weight
from .models import (
    ChannelScoreDetail,
    MergedDispatchItem,
    UrgencyMergeOutcome,
)

__all__ = [
    "ChannelScoreDetail",
    "MergedDispatchItem",
    "UrgencyMergeOutcome",
    "UrgencyRankMerger",
    "compute_ips_weight",
]
