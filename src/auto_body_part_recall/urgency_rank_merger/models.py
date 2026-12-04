"""Typed contracts for multi-channel score calibration, IPS debiasing, and urgency ranking (TRAP-50)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class ChannelScoreDetail:
    """Per-channel calibrated rank, percentile, and RRF contribution for a recalled part."""

    channel: str
    raw_score: float
    channel_rank: int
    percentile_score: float
    rrf_score: float
    calibrated_contribution: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "raw_score": round(self.raw_score, 6),
            "channel_rank": self.channel_rank,
            "percentile_score": round(self.percentile_score, 6),
            "rrf_score": round(self.rrf_score, 6),
            "calibrated_contribution": round(self.calibrated_contribution, 6),
        }


@dataclass(slots=True)
class MergedDispatchItem:
    """Final dispatchable part recommendation paired with verified safe warehouse lot and SLA score."""

    oem_part_no: str
    part_name: str
    platform_code: str
    selected_warehouse_id: str
    selected_lot_code: str
    available_qty: int
    lead_time_hours: int
    hist_display_slot: int
    ips_weight: float
    base_fusion_score: float
    debiased_fusion_score: float
    urgency_bonus: float
    sla_bonus: float
    final_dispatch_score: float
    replaced_defective_part: str
    channel_breakdown: tuple[ChannelScoreDetail, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "oem_part_no": self.oem_part_no,
            "part_name": self.part_name,
            "platform_code": self.platform_code,
            "selected_warehouse_id": self.selected_warehouse_id,
            "selected_lot_code": self.selected_lot_code,
            "available_qty": self.available_qty,
            "lead_time_hours": self.lead_time_hours,
            "hist_display_slot": self.hist_display_slot,
            "ips_weight": round(self.ips_weight, 6),
            "base_fusion_score": round(self.base_fusion_score, 6),
            "debiased_fusion_score": round(self.debiased_fusion_score, 6),
            "urgency_bonus": round(self.urgency_bonus, 6),
            "sla_bonus": round(self.sla_bonus, 6),
            "final_dispatch_score": round(self.final_dispatch_score, 6),
            "replaced_defective_part": self.replaced_defective_part,
            "channel_breakdown": [detail.to_dict() for detail in self.channel_breakdown],
        }


@dataclass(slots=True)
class UrgencyMergeOutcome:
    """Structured result from multi-channel calibration and urgency-aware fulfillment ranking."""

    ranked_items: tuple[MergedDispatchItem, ...]
    unfulfillable_parts: tuple[str, ...]
    ips_enabled: bool
    rrf_k: int
    channel_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ranked_items": [item.to_dict() for item in self.ranked_items],
            "unfulfillable_parts": list(self.unfulfillable_parts),
            "ips_enabled": self.ips_enabled,
            "rrf_k": self.rrf_k,
            "channel_counts": dict(self.channel_counts),
        }
