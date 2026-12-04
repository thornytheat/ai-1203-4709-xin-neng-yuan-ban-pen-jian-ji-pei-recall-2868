"""Typed structures for historical collision co-occurrence recall (TRAP-42 & TRAP-53)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class HistoricalClaimSample:
    """Settled historical collision claim used strictly within [cutoff - window, cutoff)."""

    hist_claim_id: str
    platform_code: str
    settled_utc: str
    parts: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hist_claim_id": self.hist_claim_id,
            "platform_code": self.platform_code,
            "settled_utc": self.settled_utc,
            "parts": list(self.parts),
        }


@dataclass(slots=True)
class CooccurQuerySpec:
    """Single claim query fed individually or inside a padded mixed-length batch (TRAP-53)."""

    claim_id: str
    platform_code: str
    seed_parts: tuple[str, ...]
    cutoff_utc: str
    top_k: int = 10


@dataclass(slots=True)
class CooccurCandidate:
    """Co-occurring part recalled from pre-cutoff collision claims."""

    oem_part_no: str
    channel: str
    raw_score: float
    support_count: int
    trigger_parts: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "oem_part_no": self.oem_part_no,
            "channel": self.channel,
            "raw_score": round(self.raw_score, 6),
            "support_count": self.support_count,
            "trigger_parts": list(self.trigger_parts),
        }


@dataclass(slots=True)
class CooccurMatrixSnapshot:
    """Immutable historical co-occurrence statistics strictly bound to cutoff_utc (TRAP-42)."""

    cutoff_utc: str
    lookback_days: int
    included_claim_count: int
    excluded_future_count: int
    excluded_expired_count: int
    part_doc_freq: dict[str, int]
    pair_cooccur_freq: dict[tuple[str, str], int]
    platform_part_freq: dict[tuple[str, str], int]
    part_idf: dict[str, float]

    def summary_dict(self) -> dict[str, Any]:
        return {
            "cutoff_utc": self.cutoff_utc,
            "lookback_days": self.lookback_days,
            "included_claim_count": self.included_claim_count,
            "excluded_future_count": self.excluded_future_count,
            "excluded_expired_count": self.excluded_expired_count,
            "tracked_parts": len(self.part_doc_freq),
            "tracked_pairs": len(self.pair_cooccur_freq),
        }
