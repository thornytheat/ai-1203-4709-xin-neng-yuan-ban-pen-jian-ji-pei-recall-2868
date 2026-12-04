"""Contracts for defective-lot recall blacklists, TRAP-54 cycle checks, and lot screening results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..warehouse_stock_sync.models import WarehouseLotRecord


class BlockerGraphCycleError(ValueError):
    """Raised when replacement part supersession links contain a cycle (TRAP-54)."""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        self.cycle_path = cycle_path
        super().__init__(f"Cyclic replacement graph detected: {' -> '.join(cycle_path)}")


@dataclass(slots=True)
class RecallBlacklistEntry:
    """Manufacturer recall notice banning a defective OEM part + manufacturing lot."""

    bulletin_id: str
    oem_part_no: str
    lot_code: str
    defect_reason: str
    severity: str
    replacement_part_no: str
    blacklist_version: int
    issued_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "bulletin_id": self.bulletin_id,
            "oem_part_no": self.oem_part_no,
            "lot_code": self.lot_code,
            "defect_reason": self.defect_reason,
            "severity": self.severity,
            "replacement_part_no": self.replacement_part_no,
            "blacklist_version": self.blacklist_version,
            "issued_utc": self.issued_utc,
        }


@dataclass(slots=True)
class CompiledBlockerIndex:
    """Cached blacklist lookup table bound to code_version + config_hash + upstream digests (TRAP-54)."""

    cache_key: str
    blacklist_version: int
    blacklist_digest: str
    stock_snapshot_version: int
    config_hash: str
    blocked_by_part_lot: dict[tuple[str, str], RecallBlacklistEntry]
    replacement_edges: dict[str, str]
    cache_hit: bool

    def summary_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "blacklist_version": self.blacklist_version,
            "blacklist_digest": self.blacklist_digest,
            "stock_snapshot_version": self.stock_snapshot_version,
            "config_hash": self.config_hash,
            "blocked_entry_count": len(self.blocked_by_part_lot),
            "cache_hit": self.cache_hit,
        }


@dataclass(slots=True)
class BlockedLotEvent:
    """Audit-grade explanation whenever a defective or halted warehouse lot is blocked."""

    oem_part_no: str
    warehouse_id: str
    lot_code: str
    block_code: str
    bulletin_id: str
    reason: str
    suggested_replacement_part: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "oem_part_no": self.oem_part_no,
            "warehouse_id": self.warehouse_id,
            "lot_code": self.lot_code,
            "block_code": self.block_code,
            "bulletin_id": self.bulletin_id,
            "reason": self.reason,
            "suggested_replacement_part": self.suggested_replacement_part,
        }


@dataclass(slots=True)
class BlockerCacheStats:
    """Telemetry counters verifying TRAP-54 cache invalidation behavior."""

    active_cache_key: str
    rebuilds: int
    hits: int
    invalidations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_cache_key": self.active_cache_key,
            "rebuilds": self.rebuilds,
            "hits": self.hits,
            "invalidations": self.invalidations,
        }


@dataclass(slots=True)
class LotScreeningOutcome:
    """Partitioned fulfillment lots (dispatchable vs blocked) plus suggested safe replacement parts."""

    cache_key: str
    cache_hit: bool
    blacklist_version: int
    blacklist_digest: str
    dispatchable_by_part: dict[str, tuple[WarehouseLotRecord, ...]]
    blocked_events: tuple[BlockedLotEvent, ...]
    replacement_suggestions: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "blacklist_version": self.blacklist_version,
            "blacklist_digest": self.blacklist_digest,
            "dispatchable_part_count": len(self.dispatchable_by_part),
            "blocked_count": len(self.blocked_events),
            "blocked_events": [evt.to_dict() for evt in self.blocked_events],
            "replacement_suggestions": dict(self.replacement_suggestions),
        }
