"""Data contracts for OEM lexical recall, platform fitment hits, and TRAP-43 evaluation metrics."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class RecallStatus(StrEnum):
    """Explicit outcome codes including zero-hit and empty-positive-set guards (TRAP-43)."""

    OK = "OK"
    NO_CANDIDATE_HIT = "NO_CANDIDATE_HIT"
    EMPTY_QUERY = "EMPTY_QUERY"
    EMPTY_POSITIVE_SET = "EMPTY_POSITIVE_SET"


@dataclass(slots=True)
class CatalogPartDoc:
    """Indexed EV body/paint OEM part catalog entry."""

    oem_part_no: str
    part_name: str
    aliases: tuple[str, ...]
    platform_code: str
    panel_zone: str
    paint_group: str
    unit_price_cny: float
    hist_display_slot: int
    fitment_years: tuple[int, ...]
    indexed_tokens: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "oem_part_no": self.oem_part_no,
            "part_name": self.part_name,
            "aliases": list(self.aliases),
            "platform_code": self.platform_code,
            "panel_zone": self.panel_zone,
            "paint_group": self.paint_group,
            "unit_price_cny": self.unit_price_cny,
            "hist_display_slot": self.hist_display_slot,
            "fitment_years": list(self.fitment_years),
        }


@dataclass(slots=True)
class LexicalRecallHit:
    """Single part recalled by OEM lexical BM25 or vehicle platform fitment."""

    oem_part_no: str
    channel: str
    raw_score: float
    matched_terms: tuple[str, ...]
    exact_oem_hit: bool
    platform_matched: bool
    hist_display_slot: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "oem_part_no": self.oem_part_no,
            "channel": self.channel,
            "raw_score": round(self.raw_score, 6),
            "matched_terms": list(self.matched_terms),
            "exact_oem_hit": self.exact_oem_hit,
            "platform_matched": self.platform_matched,
            "hist_display_slot": self.hist_display_slot,
        }


@dataclass(slots=True)
class LexicalRecallOutcome:
    """Structured recall response guaranteeing safe zero-hit telemetry (TRAP-43)."""

    status: RecallStatus
    lexical_hits: tuple[LexicalRecallHit, ...]
    fitment_hits: tuple[LexicalRecallHit, ...]
    query_token_count: int
    empty_query_flag: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "lexical_hits": [hit.to_dict() for hit in self.lexical_hits],
            "fitment_hits": [hit.to_dict() for hit in self.fitment_hits],
            "query_token_count": self.query_token_count,
            "empty_query_flag": self.empty_query_flag,
        }


@dataclass(slots=True)
class RecallBucketMetrics:
    """Imbalanced & empty-positive safe retrieval evaluation summary (TRAP-43)."""

    status: RecallStatus
    query_count: int
    empty_positive_queries: int
    no_hit_queries: int
    macro_f1: float
    micro_f1: float
    pr_auc: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "query_count": self.query_count,
            "empty_positive_queries": self.empty_positive_queries,
            "no_hit_queries": self.no_hit_queries,
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
            "pr_auc": round(self.pr_auc, 6),
        }
