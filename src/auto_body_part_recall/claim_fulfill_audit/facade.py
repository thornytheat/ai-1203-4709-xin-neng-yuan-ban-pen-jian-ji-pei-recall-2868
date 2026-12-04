"""SQLite WAL audit ledger pinning inventory/blacklist versions with atomic archive export."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..recall_lot_blocker.models import LotScreeningOutcome
from ..storage_repo import RecallSqliteRepository, write_atomic_json
from ..urgency_rank_merger.models import UrgencyMergeOutcome
from ..vin_damage_parser.models import ParsedClaimBundle
from .models import (
    AuditArchiveSummary,
    DispatchAuditReceipt,
    DispatchReceiptSummary,
    VersionPinSnapshot,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ClaimFulfillAuditService:
    """Persists urgent part dispatch receipts with full upstream version traceability."""

    def __init__(self, repo: RecallSqliteRepository) -> None:
        self._repo = repo

    def record_dispatch(
        self,
        bundle: ParsedClaimBundle,
        status_code: str,
        stock_snapshot_version: int,
        stock_snapshot_digest: str,
        config_hash: str,
        screening: LotScreeningOutcome,
        merge_outcome: UrgencyMergeOutcome,
    ) -> DispatchAuditReceipt:
        """Create and persist a version-pinned audit receipt in SQLite WAL."""
        receipt_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        now_iso = _utc_now_iso()
        version_pins = VersionPinSnapshot(
            stock_snapshot_version=stock_snapshot_version,
            stock_snapshot_digest=stock_snapshot_digest,
            blacklist_version=screening.blacklist_version,
            blacklist_digest=screening.blacklist_digest,
            blocker_cache_key=screening.cache_key,
            blocker_cache_hit=screening.cache_hit,
            config_hash=config_hash,
            cutoff_utc=bundle.cutoff_utc,
        )
        receipt = DispatchAuditReceipt(
            receipt_id=receipt_id,
            claim_id=bundle.claim_id,
            vin=bundle.vin_meta.normalized_vin,
            platform_code=bundle.vin_meta.platform_code,
            region_code=bundle.region_code,
            urgency_tier=bundle.urgency_tier,
            dispatcher_id=bundle.dispatcher_id,
            status_code=status_code,
            version_pins=version_pins,
            recommended_items=tuple(item.to_dict() for item in merge_outcome.ranked_items),
            blocked_events=tuple(evt.to_dict() for evt in screening.blocked_events),
            unfulfillable_parts=merge_outcome.unfulfillable_parts,
            conflict_records=tuple(entry.to_dict() for entry in bundle.conflicts),
            quarantined_lines=tuple(row.to_dict() for row in bundle.quarantined),
            recorded_utc=now_iso,
        )
        payload_json = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
        with self._repo.transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO dispatch_audit_receipts (
                    receipt_id, claim_id, vin, platform_code, status_code,
                    stock_snapshot_version, blacklist_version, blacklist_digest,
                    config_hash, cutoff_utc, recommended_count, blocked_count,
                    conflict_count, payload_json, recorded_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.claim_id,
                    receipt.vin,
                    receipt.platform_code,
                    receipt.status_code,
                    version_pins.stock_snapshot_version,
                    version_pins.blacklist_version,
                    version_pins.blacklist_digest,
                    version_pins.config_hash,
                    version_pins.cutoff_utc,
                    len(receipt.recommended_items),
                    len(receipt.blocked_events),
                    len(receipt.conflict_records),
                    payload_json,
                    now_iso,
                ),
            )
        return receipt

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        """Reload a full persisted dispatch receipt payload by receipt_id."""
        row = self._repo.fetch_one(
            "SELECT payload_json FROM dispatch_audit_receipts WHERE receipt_id = ?",
            (receipt_id.strip().upper(),),
        )
        if row is None:
            return None
        return json.loads(str(row["payload_json"]))

    def list_recent_receipts(self, limit: int = 20, claim_id: str = "") -> tuple[DispatchReceiptSummary, ...]:
        """Query recent dispatch receipts from SQLite WAL with optional claim_id filter."""
        capped = max(1, min(200, int(limit)))
        if claim_id.strip():
            rows = self._repo.fetch_all(
                """
                SELECT receipt_id, claim_id, vin, platform_code, status_code,
                       stock_snapshot_version, blacklist_version,
                       recommended_count, blocked_count, conflict_count, recorded_utc
                FROM dispatch_audit_receipts
                WHERE claim_id = ?
                ORDER BY recorded_utc DESC, receipt_id DESC
                LIMIT ?
                """,
                (claim_id.strip(), capped),
            )
        else:
            rows = self._repo.fetch_all(
                """
                SELECT receipt_id, claim_id, vin, platform_code, status_code,
                       stock_snapshot_version, blacklist_version,
                       recommended_count, blocked_count, conflict_count, recorded_utc
                FROM dispatch_audit_receipts
                ORDER BY recorded_utc DESC, receipt_id DESC
                LIMIT ?
                """,
                (capped,),
            )
        return tuple(
            DispatchReceiptSummary(
                receipt_id=str(row["receipt_id"]),
                claim_id=str(row["claim_id"]),
                vin=str(row["vin"]),
                platform_code=str(row["platform_code"]),
                status_code=str(row["status_code"]),
                stock_snapshot_version=int(row["stock_snapshot_version"]),
                blacklist_version=int(row["blacklist_version"]),
                recommended_count=int(row["recommended_count"]),
                blocked_count=int(row["blocked_count"]),
                conflict_count=int(row["conflict_count"]),
                recorded_utc=str(row["recorded_utc"]),
            )
            for row in rows
        )

    def export_audit_archive(self, output_path: Path, limit: int = 100) -> AuditArchiveSummary:
        """Export persisted audit receipts atomically to JSON with SHA-256 verification digest."""
        rows = self._repo.fetch_all(
            """
            SELECT payload_json FROM dispatch_audit_receipts
            ORDER BY recorded_utc DESC, receipt_id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        )
        receipts = [json.loads(str(row["payload_json"])) for row in rows]
        exported_utc = _utc_now_iso()
        stock_ver, stock_dig = self._repo.get_namespace_version("warehouse_stock")
        bl_ver, bl_dig = self._repo.get_namespace_version("recall_blacklist")
        archive_doc = {
            "exported_utc": exported_utc,
            "stock_snapshot_version": stock_ver,
            "stock_snapshot_digest": stock_dig,
            "blacklist_version": bl_ver,
            "blacklist_digest": bl_dig,
            "receipt_count": len(receipts),
            "receipts": receipts,
        }
        written = write_atomic_json(output_path, archive_doc)
        digest_hex = hashlib.sha256(written.read_bytes()).hexdigest()
        return AuditArchiveSummary(
            export_path=str(written),
            receipt_count=len(receipts),
            sha256_digest=digest_hex,
            exported_utc=exported_utc,
        )
