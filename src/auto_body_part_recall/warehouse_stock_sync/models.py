"""Typed contracts and exceptions for regional warehouse stock sync (TRAP-21 & TRAP-26)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class StockStatus(StrEnum):
    """Fulfillment availability states for a warehouse part lot."""

    ACTIVE = "ACTIVE"
    HALTED = "HALTED"
    ALLOCATED = "ALLOCATED"
    DEPLETED = "DEPLETED"


class StaleStockRevisionError(RuntimeError):
    """Raised when an inventory commit carries an outdated optimistic-lock version (TRAP-26)."""

    def __init__(self, expected_version: int, actual_version: int, scope: str) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.scope = scope
        super().__init__(
            f"Stale stock revision for {scope}: expected={expected_version}, actual={actual_version}"
        )


@dataclass(slots=True)
class WarehouseLotRecord:
    """Single warehouse lot inventory row persisted in SQLite WAL."""

    warehouse_id: str
    region_code: str
    oem_part_no: str
    lot_code: str
    available_qty: int
    stock_status: StockStatus
    lead_time_hours: int
    row_version: int
    updated_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "warehouse_id": self.warehouse_id,
            "region_code": self.region_code,
            "oem_part_no": self.oem_part_no,
            "lot_code": self.lot_code,
            "available_qty": self.available_qty,
            "stock_status": self.stock_status.value,
            "lead_time_hours": self.lead_time_hours,
            "row_version": self.row_version,
            "updated_utc": self.updated_utc,
        }


@dataclass(slots=True)
class InterchangeLinkRecord:
    """Directed OEM interchange or kit-companion edge persisted in SQLite."""

    source_part: str
    target_part: str
    link_type: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_part": self.source_part,
            "target_part": self.target_part,
            "link_type": self.link_type,
            "created_utc": self.created_utc,
        }


@dataclass(slots=True)
class MissingReverseEdge:
    """Single one-way reference edge caught by TRAP-21 bidirectional consistency audit."""

    present_source: str
    present_target: str
    missing_source: str
    missing_target: str
    link_type: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "present_edge": f"{self.present_source}->{self.present_target}",
            "missing_reverse_edge": f"{self.missing_source}->{self.missing_target}",
            "link_type": self.link_type,
        }


@dataclass(slots=True)
class AsymmetricLinkReport:
    """Summary of TRAP-21 bidirectional reference consistency check."""

    is_consistent: bool
    total_edges: int
    missing_reverse_edges: tuple[MissingReverseEdge, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_consistent": self.is_consistent,
            "total_edges": self.total_edges,
            "missing_count": len(self.missing_reverse_edges),
            "missing_reverse_edges": [edge.to_dict() for edge in self.missing_reverse_edges],
        }
