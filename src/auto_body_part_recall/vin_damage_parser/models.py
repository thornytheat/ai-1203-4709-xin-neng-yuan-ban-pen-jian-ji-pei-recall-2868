"""Typed models for VIN metadata, normalized damage lines, and TRAP-14 conflict records."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class DamageSeverity(StrEnum):
    """Ordered collision damage severity levels for EV body and paint work."""

    REPAIR_POLISH = "REPAIR_POLISH"
    REPAIR_PAINT = "REPAIR_PAINT"
    REPLACE = "REPLACE"
    STRUCTURAL_REPLACE = "STRUCTURAL_REPLACE"

    def rank(self) -> int:
        ordering = {
            DamageSeverity.REPAIR_POLISH: 1,
            DamageSeverity.REPAIR_PAINT: 2,
            DamageSeverity.REPLACE: 3,
            DamageSeverity.STRUCTURAL_REPLACE: 4,
        }
        return ordering[self]


@dataclass(slots=True)
class VinMetadata:
    """Parsed 17-character VIN attributes and platform affinity."""

    raw_vin: str
    normalized_vin: str
    wmi_code: str
    model_year: int
    platform_code: str
    is_valid: bool
    validation_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_vin": self.raw_vin,
            "normalized_vin": self.normalized_vin,
            "wmi_code": self.wmi_code,
            "model_year": self.model_year,
            "platform_code": self.platform_code,
            "is_valid": self.is_valid,
            "validation_note": self.validation_note,
        }


@dataclass(slots=True)
class DamageLineRecord:
    """Normalized single collision damage line keyed by (claim_id, oem_part_no, panel_side)."""

    line_id: str
    claim_id: str
    oem_part_no: str
    part_text: str
    panel_side: str
    paint_code: str
    damage_level: DamageSeverity
    qty: int
    inspector_rank: int
    updated_utc: str
    query_tokens: tuple[str, ...]

    def business_key(self) -> tuple[str, str, str]:
        return (self.claim_id, self.oem_part_no, self.panel_side)

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "claim_id": self.claim_id,
            "oem_part_no": self.oem_part_no,
            "part_text": self.part_text,
            "panel_side": self.panel_side,
            "paint_code": self.paint_code,
            "damage_level": self.damage_level.value,
            "qty": self.qty,
            "inspector_rank": self.inspector_rank,
            "updated_utc": self.updated_utc,
            "query_tokens": list(self.query_tokens),
        }


@dataclass(slots=True)
class KeyConflictEntry:
    """Structured TRAP-14 attribution record when duplicate business keys carry conflicting values."""

    business_key: tuple[str, str, str]
    retained_line_id: str
    rejected_line_id: str
    diff_fields: tuple[str, ...]
    winning_reason: str
    retained_snapshot: dict[str, Any]
    rejected_snapshot: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "business_key": list(self.business_key),
            "retained_line_id": self.retained_line_id,
            "rejected_line_id": self.rejected_line_id,
            "diff_fields": list(self.diff_fields),
            "winning_reason": self.winning_reason,
            "retained_snapshot": self.retained_snapshot,
            "rejected_snapshot": self.rejected_snapshot,
        }


@dataclass(slots=True)
class QuarantinedLine:
    """Malformed or out-of-range claim row isolated instead of aborting the batch."""

    line_id: str
    reason_code: str
    detail: str
    raw_payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "raw_payload": self.raw_payload,
        }


@dataclass(slots=True)
class ParsedClaimBundle:
    """Complete parse output for one collision claim order."""

    claim_id: str
    vin_meta: VinMetadata
    region_code: str
    urgency_tier: str
    cutoff_utc: str
    dispatcher_id: str
    valid_lines: tuple[DamageLineRecord, ...]
    conflicts: tuple[KeyConflictEntry, ...]
    quarantined: tuple[QuarantinedLine, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "vin_meta": self.vin_meta.to_dict(),
            "region_code": self.region_code,
            "urgency_tier": self.urgency_tier,
            "cutoff_utc": self.cutoff_utc,
            "dispatcher_id": self.dispatcher_id,
            "valid_lines": [line.to_dict() for line in self.valid_lines],
            "conflicts": [entry.to_dict() for entry in self.conflicts],
            "quarantined": [bad.to_dict() for bad in self.quarantined],
        }
