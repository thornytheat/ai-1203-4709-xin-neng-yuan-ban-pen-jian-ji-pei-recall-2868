"""Typed models for version-pinned claim dispatch audit receipts and archive manifests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class VersionPinSnapshot:
    """Exact upstream version and digest snapshot bound to every dispatch receipt."""

    stock_snapshot_version: int
    stock_snapshot_digest: str
    blacklist_version: int
    blacklist_digest: str
    blocker_cache_key: str
    blocker_cache_hit: bool
    config_hash: str
    cutoff_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stock_snapshot_version": self.stock_snapshot_version,
            "stock_snapshot_digest": self.stock_snapshot_digest,
            "blacklist_version": self.blacklist_version,
            "blacklist_digest": self.blacklist_digest,
            "blocker_cache_key": self.blocker_cache_key,
            "blocker_cache_hit": self.blocker_cache_hit,
            "config_hash": self.config_hash,
            "cutoff_utc": self.cutoff_utc,
        }


@dataclass(slots=True)
class DispatchAuditReceipt:
    """Complete persisted dispatch decision record including blocked lots and conflict logs."""

    receipt_id: str
    claim_id: str
    vin: str
    platform_code: str
    region_code: str
    urgency_tier: str
    dispatcher_id: str
    status_code: str
    version_pins: VersionPinSnapshot
    recommended_items: tuple[dict[str, Any], ...]
    blocked_events: tuple[dict[str, Any], ...]
    unfulfillable_parts: tuple[str, ...]
    conflict_records: tuple[dict[str, Any], ...]
    quarantined_lines: tuple[dict[str, Any], ...]
    recorded_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "claim_id": self.claim_id,
            "vin": self.vin,
            "platform_code": self.platform_code,
            "region_code": self.region_code,
            "urgency_tier": self.urgency_tier,
            "dispatcher_id": self.dispatcher_id,
            "status_code": self.status_code,
            "version_pins": self.version_pins.to_dict(),
            "recommended_count": len(self.recommended_items),
            "blocked_count": len(self.blocked_events),
            "conflict_count": len(self.conflict_records),
            "quarantined_count": len(self.quarantined_lines),
            "recommended_items": list(self.recommended_items),
            "blocked_events": list(self.blocked_events),
            "unfulfillable_parts": list(self.unfulfillable_parts),
            "conflict_records": list(self.conflict_records),
            "quarantined_lines": list(self.quarantined_lines),
            "recorded_utc": self.recorded_utc,
        }


@dataclass(slots=True)
class DispatchReceiptSummary:
    """Compact index row for listing persisted claim dispatch receipts."""

    receipt_id: str
    claim_id: str
    vin: str
    platform_code: str
    status_code: str
    stock_snapshot_version: int
    blacklist_version: int
    recommended_count: int
    blocked_count: int
    conflict_count: int
    recorded_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "claim_id": self.claim_id,
            "vin": self.vin,
            "platform_code": self.platform_code,
            "status_code": self.status_code,
            "stock_snapshot_version": self.stock_snapshot_version,
            "blacklist_version": self.blacklist_version,
            "recommended_count": self.recommended_count,
            "blocked_count": self.blocked_count,
            "conflict_count": self.conflict_count,
            "recorded_utc": self.recorded_utc,
        }


@dataclass(slots=True)
class AuditArchiveSummary:
    """Result metadata returned after atomic JSON export of the dispatch audit ledger."""

    export_path: str
    receipt_count: int
    sha256_digest: str
    exported_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "receipt_count": self.receipt_count,
            "sha256_digest": self.sha256_digest,
            "exported_utc": self.exported_utc,
        }
