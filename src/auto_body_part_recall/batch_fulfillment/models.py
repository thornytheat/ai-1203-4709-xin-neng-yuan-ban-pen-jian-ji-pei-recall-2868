"""M8 contracts for deadline-kit-aware batch allocation and immutable fulfillment receipts.

The batch fulfillment layer sits on top of M1-M7: it consumes the existing M6 recall
ranking, re-verifies live shippable stock inside one SQLite write transaction, deducts
real remaining quantity with conditional updates, and persists an immutable配货回执
(fulfillment receipt) bound to the issuance-time allocation and stock summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class FulfillmentStatus(StrEnum):
    """Batch-level issuance outcome after live stock verification and deduction."""

    ISSUED = "ISSUED"  # Every demanded line fully allocated (exact or verified substitute)
    PARTIALLY_ISSUED = "PARTIALLY_ISSUED"  # At least one allocation, some demands short/unmet
    NOT_ISSUED = "NOT_ISSUED"  # No demand could be allocated against live shippable stock


class OrderFulfillmentStatus(StrEnum):
    """Per-claim order outcome inside a batch receipt."""

    ISSUED = "ISSUED"  # All lines of the order/kit fully allocated -> 齐套
    PARTIAL = "PARTIAL"  # Some lines allocated or some quantities short
    UNFULFILLED = "UNFULFILLED"  # No line could be allocated
    REJECTED = "REJECTED"  # Structural/parse rejection (e.g. no valid damage lines)


class DemandStatus(StrEnum):
    """Single damage-line demand allocation outcome."""

    FULFILLED = "FULFILLED"
    PARTIAL = "PARTIAL"
    UNFULFILLED = "UNFULFILLED"


class AllocationKind(StrEnum):
    """How an allocated lot was reached through the existing recall ranking."""

    EXACT_RANKED_LOT = "EXACT_RANKED_LOT"  # Demanded OEM, M6-selected preferred lot
    EXACT_FALLBACK_LOT = "EXACT_FALLBACK_LOT"  # Demanded OEM, preferred lot unavailable at issue
    RECALL_REPLACEMENT = "RECALL_REPLACEMENT"  # M5 blacklist/recall replacement ranked candidate
    INTERCHANGE_FALLBACK = "INTERCHANGE_FALLBACK"  # M4 bidirectional INTERCHANGE edge fallback


class ArbitrationTier(StrEnum):
    """Priority tier assigned to a demand in the documented dispatch sequence."""

    SCARCE_KIT_PROTECTED = "SCARCE_KIT_PROTECTED"  # Won a contested unique batch for a kit
    KIT_COMPLETION = "KIT_COMPLETION"  # Multi-line kit member, deadline-driven
    INDEPENDENT_EARLY_START = "INDEPENDENT_EARLY_START"  # Standalone part, work-start driven
    DEADLINE_ORDERED = "DEADLINE_ORDERED"


class IdempotencyKeyConflictError(RuntimeError):
    """Same idempotency key reused with a different business request payload."""

    def __init__(self, idempotency_key: str, existing_hash: str, incoming_hash: str) -> None:
        self.idempotency_key = idempotency_key
        self.existing_hash = existing_hash
        self.incoming_hash = incoming_hash
        super().__init__(
            f"Idempotency key {idempotency_key!r} reused with different payload "
            f"(existing_hash={existing_hash}, incoming_hash={incoming_hash})"
        )


class FulfillmentRequestError(ValueError):
    """Malformed batch fulfillment request (maps to HTTP 400)."""


@dataclass(slots=True)
class LotOptionSpec:
    """Ordered candidate lots for one demanded part, derived from M6 ranking + M4/M5 screening."""

    oem_part_no: str
    kind: AllocationKind
    rank_position: int | None
    recall_score: float | None
    anchor_lot_key: str | None
    lots: tuple[Any, ...]  # tuple[WarehouseLotRecord] in preference order at plan time

    def lot_keys(self) -> tuple[str, ...]:
        return tuple(lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code) for lot in self.lots)


def lot_key(warehouse_id: str, oem_part_no: str, lot_code: str) -> str:
    """Stable physical-lot identity used for contention grouping and deduction."""

    return f"{str(warehouse_id).strip().upper()}|{str(oem_part_no).strip().upper()}|{str(lot_code).strip().upper()}"


@dataclass(slots=True)
class Demand:
    """One normalized damage-line demand with scheduling deadlines and ranked allocation options."""

    demand_key: str
    claim_id: str
    order_index: int
    line_id: str
    demanded_oem: str
    qty: int
    independent_start: bool
    kit_id: str
    kit_size: int
    urgency_tier: str
    region_code: str
    work_start_deadline_utc: str | None
    delivery_deadline_utc: str | None
    work_start_dt: Any  # datetime | None
    delivery_dt: Any  # datetime | None
    options: tuple[LotOptionSpec, ...] = ()
    best_rank_position: int | None = None
    best_recall_score: float | None = None
    protected_lot_key: str | None = None
    arbitration_tier: str = ArbitrationTier.DEADLINE_ORDERED.value
    priority_reason: str = ""
    arbitration_sequence: int = 0


@dataclass(slots=True)
class AllocationRecord:
    """Audit-grade single-lot allocation line embedded in a fulfillment receipt."""

    allocation_id: str
    fulfillment_receipt_id: str
    claim_id: str
    order_index: int
    line_id: str
    demand_key: str
    demanded_oem_part_no: str
    allocated_oem_part_no: str
    substitution: bool
    allocation_kind: str
    recall_rank_position: int | None
    recall_final_score: float | None
    arbitration_sequence: int
    arbitration_tier: str
    warehouse_id: str
    lot_code: str
    region_code: str
    qty_allocated: int
    lead_time_hours: int
    issued_utc: str
    eta_utc: str
    stock_status_at_issue: str
    stock_qty_before_deduction: int
    stock_qty_after_deduction: int
    lot_qty_at_verification: int
    lot_row_version_before: int
    lot_row_version_after: int
    decision_code: str
    decision_basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allocation_id": self.allocation_id,
            "fulfillment_receipt_id": self.fulfillment_receipt_id,
            "claim_id": self.claim_id,
            "order_index": self.order_index,
            "line_id": self.line_id,
            "demand_key": self.demand_key,
            "demanded_oem_part_no": self.demanded_oem_part_no,
            "allocated_oem_part_no": self.allocated_oem_part_no,
            "substitution": self.substitution,
            "allocation_kind": self.allocation_kind,
            "recall_rank_position": self.recall_rank_position,
            "recall_final_score": self.recall_final_score,
            "arbitration_sequence": self.arbitration_sequence,
            "arbitration_tier": self.arbitration_tier,
            "warehouse_id": self.warehouse_id,
            "lot_code": self.lot_code,
            "region_code": self.region_code,
            "qty_allocated": self.qty_allocated,
            "lead_time_hours": self.lead_time_hours,
            "issued_utc": self.issued_utc,
            "eta_utc": self.eta_utc,
            "stock_status_at_issue": self.stock_status_at_issue,
            "stock_qty_before_deduction": self.stock_qty_before_deduction,
            "stock_qty_after_deduction": self.stock_qty_after_deduction,
            "lot_qty_at_verification": self.lot_qty_at_verification,
            "lot_row_version_before": self.lot_row_version_before,
            "lot_row_version_after": self.lot_row_version_after,
            "decision_code": self.decision_code,
            "decision_basis": self.decision_basis,
        }


@dataclass(slots=True)
class ContentionRecord:
    """Evidence and resolution basis for a contested scarce/unique batch."""

    contention_id: str
    lot_key: str
    warehouse_id: str
    oem_part_no: str
    lot_code: str
    live_remaining_qty: int
    total_demand_qty: int
    competing_demands: tuple[dict[str, Any], ...]
    winner_demand_keys: tuple[str, ...]
    winner_claim_ids: tuple[str, ...]
    loser_demand_keys: tuple[str, ...]
    resolution_code: str
    resolution_basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "contention_id": self.contention_id,
            "lot_key": self.lot_key,
            "warehouse_id": self.warehouse_id,
            "oem_part_no": self.oem_part_no,
            "lot_code": self.lot_code,
            "live_remaining_qty": self.live_remaining_qty,
            "total_demand_qty": self.total_demand_qty,
            "competing_demands": list(self.competing_demands),
            "winner_demand_keys": list(self.winner_demand_keys),
            "winner_claim_ids": list(self.winner_claim_ids),
            "loser_demand_keys": list(self.loser_demand_keys),
            "resolution_code": self.resolution_code,
            "resolution_basis": self.resolution_basis,
        }


@dataclass(slots=True)
class ArbitrationTraceEntry:
    """One row of the documented first-shipment sequence and its deadline basis."""

    sequence: int
    demand_key: str
    claim_id: str
    order_index: int
    line_id: str
    demanded_oem_part_no: str
    independent_start: bool
    kit_id: str
    kit_size: int
    urgency_tier: str
    work_start_deadline_utc: str | None
    delivery_deadline_utc: str | None
    arbitration_tier: str
    recall_rank_position: int | None
    recall_final_score: float | None
    priority_reason: str
    outcome_status: str = DemandStatus.UNFULFILLED.value
    allocated_qty: int = 0
    unmet_qty: int = 0
    outcome_reason_code: str = ""
    outcome_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "demand_key": self.demand_key,
            "claim_id": self.claim_id,
            "order_index": self.order_index,
            "line_id": self.line_id,
            "demanded_oem_part_no": self.demanded_oem_part_no,
            "independent_start": self.independent_start,
            "kit_id": self.kit_id,
            "kit_size": self.kit_size,
            "urgency_tier": self.urgency_tier,
            "work_start_deadline_utc": self.work_start_deadline_utc,
            "delivery_deadline_utc": self.delivery_deadline_utc,
            "arbitration_tier": self.arbitration_tier,
            "recall_rank_position": self.recall_rank_position,
            "recall_final_score": self.recall_final_score,
            "priority_reason": self.priority_reason,
            "outcome_status": self.outcome_status,
            "allocated_qty": self.allocated_qty,
            "unmet_qty": self.unmet_qty,
            "outcome_reason_code": self.outcome_reason_code,
            "outcome_detail": self.outcome_detail,
        }


@dataclass(slots=True)
class OrderFulfillmentReceipt:
    """Per-claim配货结果 inside the immutable batch receipt."""

    claim_id: str
    order_index: int
    vin: str
    region_code: str
    urgency_tier: str
    recall_receipt_id: str
    kit_id: str
    kit_line_count: int
    kit_complete: bool
    status_code: str
    work_start_deadline_utc: str | None
    delivery_deadline_utc: str | None
    demanded_line_count: int
    allocated_line_count: int
    allocated_qty_total: int
    demands: tuple[dict[str, Any], ...]
    blocked_events: tuple[dict[str, Any], ...]
    decision_basis: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "order_index": self.order_index,
            "vin": self.vin,
            "region_code": self.region_code,
            "urgency_tier": self.urgency_tier,
            "recall_receipt_id": self.recall_receipt_id,
            "kit_id": self.kit_id,
            "kit_line_count": self.kit_line_count,
            "kit_complete": self.kit_complete,
            "status_code": self.status_code,
            "work_start_deadline_utc": self.work_start_deadline_utc,
            "delivery_deadline_utc": self.delivery_deadline_utc,
            "demanded_line_count": self.demanded_line_count,
            "allocated_line_count": self.allocated_line_count,
            "allocated_qty_total": self.allocated_qty_total,
            "demands": list(self.demands),
            "blocked_events": list(self.blocked_events),
            "decision_basis": list(self.decision_basis),
        }


@dataclass(slots=True)
class LotStockSummary:
    """Issuance-time stock summary for one physical lot (immutable snapshot)."""

    lot_key: str
    warehouse_id: str
    oem_part_no: str
    lot_code: str
    region_code: str
    stock_status_at_issue: str
    qty_at_verification: int
    qty_before_batch_deduction: int
    qty_after_batch_deduction: int
    batch_allocated_qty: int
    row_version_before: int
    row_version_after: int
    lead_time_hours: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_key": self.lot_key,
            "warehouse_id": self.warehouse_id,
            "oem_part_no": self.oem_part_no,
            "lot_code": self.lot_code,
            "region_code": self.region_code,
            "stock_status_at_issue": self.stock_status_at_issue,
            "qty_at_verification": self.qty_at_verification,
            "qty_before_batch_deduction": self.qty_before_batch_deduction,
            "qty_after_batch_deduction": self.qty_after_batch_deduction,
            "batch_allocated_qty": self.batch_allocated_qty,
            "row_version_before": self.row_version_before,
            "row_version_after": self.row_version_after,
            "lead_time_hours": self.lead_time_hours,
        }


@dataclass(slots=True)
class BatchFulfillmentReceipt:
    """Immutable batch配货回执: allocations, arbitration basis, contentions, and stock snapshot."""

    fulfillment_receipt_id: str
    idempotency_key: str
    request_hash: str
    policy_version: str
    arbitration_policy: str
    status_code: str
    issued_utc: str
    as_of_utc: str
    recorded_utc: str
    order_count: int
    demand_count: int
    allocation_count: int
    allocated_qty_total: int
    fully_fulfilled_demand_count: int
    unfulfilled_demand_count: int
    stock_snapshot_version_before: int
    stock_snapshot_version_after: int
    stock_snapshot_digest_before: str
    stock_snapshot_digest_after: str
    blacklist_version: int
    blacklist_digest: str
    config_hash: str
    orders: tuple[OrderFulfillmentReceipt, ...]
    allocations: tuple[AllocationRecord, ...]
    contentions: tuple[ContentionRecord, ...]
    arbitration_trace: tuple[ArbitrationTraceEntry, ...]
    lot_stock_summary: tuple[LotStockSummary, ...]
    decision_basis: tuple[str, ...]
    replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "fulfillment_receipt_id": self.fulfillment_receipt_id,
            "receipt_kind": "BATCH_FULFILLMENT",
            "idempotency_key": self.idempotency_key,
            "request_hash": self.request_hash,
            "policy_version": self.policy_version,
            "arbitration_policy": self.arbitration_policy,
            "status_code": self.status_code,
            "issued_utc": self.issued_utc,
            "as_of_utc": self.as_of_utc,
            "recorded_utc": self.recorded_utc,
            "order_count": self.order_count,
            "demand_count": self.demand_count,
            "allocation_count": self.allocation_count,
            "allocated_qty_total": self.allocated_qty_total,
            "fully_fulfilled_demand_count": self.fully_fulfilled_demand_count,
            "unfulfilled_demand_count": self.unfulfilled_demand_count,
            "version_pins": {
                "stock_snapshot_version_before": self.stock_snapshot_version_before,
                "stock_snapshot_version_after": self.stock_snapshot_version_after,
                "stock_snapshot_digest_before": self.stock_snapshot_digest_before,
                "stock_snapshot_digest_after": self.stock_snapshot_digest_after,
                "blacklist_version": self.blacklist_version,
                "blacklist_digest": self.blacklist_digest,
                "config_hash": self.config_hash,
            },
            "orders": [order.to_dict() for order in self.orders],
            "allocations": [item.to_dict() for item in self.allocations],
            "contentions": [item.to_dict() for item in self.contentions],
            "arbitration_trace": [entry.to_dict() for entry in self.arbitration_trace],
            "lot_stock_summary": [item.to_dict() for item in self.lot_stock_summary],
            "decision_basis": list(self.decision_basis),
            "idempotent_replay": self.replay,
        }


@dataclass(slots=True)
class FulfillmentReceiptSummary:
    """Compact index row for listing persisted batch fulfillment receipts."""

    fulfillment_receipt_id: str
    idempotency_key: str
    status_code: str
    order_count: int
    allocation_count: int
    allocated_qty_total: int
    stock_snapshot_version_after: int
    issued_utc: str
    recorded_utc: str
    claim_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fulfillment_receipt_id": self.fulfillment_receipt_id,
            "idempotency_key": self.idempotency_key,
            "status_code": self.status_code,
            "order_count": self.order_count,
            "allocation_count": self.allocation_count,
            "allocated_qty_total": self.allocated_qty_total,
            "stock_snapshot_version_after": self.stock_snapshot_version_after,
            "issued_utc": self.issued_utc,
            "recorded_utc": self.recorded_utc,
            "claim_ids": list(self.claim_ids),
        }
