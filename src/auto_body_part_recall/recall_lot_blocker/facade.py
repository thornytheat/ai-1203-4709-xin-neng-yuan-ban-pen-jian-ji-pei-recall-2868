"""Defective-lot recall gate with TRAP-54 replacement DAG cycle guard and cache invalidation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ..storage_repo import RecallSqliteRepository
from ..warehouse_stock_sync.models import StockStatus, WarehouseLotRecord
from .models import (
    BlockedLotEvent,
    BlockerCacheStats,
    BlockerGraphCycleError,
    CompiledBlockerIndex,
    LotScreeningOutcome,
    RecallBlacklistEntry,
)

BLACKLIST_NAMESPACE = "recall_blacklist"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def verify_replacement_dag(replacement_edges: Mapping[str, str], max_hops: int = 4) -> None:
    """Detect cycles or excessive hops in recall replacement supersession chains (TRAP-54)."""
    for start_node in sorted(replacement_edges):
        visited_order: list[str] = [start_node]
        visited_set: set[str] = {start_node}
        cursor = replacement_edges.get(start_node, "")
        hops = 0
        while cursor:
            hops += 1
            if cursor in visited_set:
                cycle_start = visited_order.index(cursor)
                raise BlockerGraphCycleError(tuple(visited_order[cycle_start:] + [cursor]))
            if hops > max_hops:
                raise ValueError(f"Replacement chain exceeded max_hops={max_hops} starting at {start_node}")
            visited_order.append(cursor)
            visited_set.add(cursor)
            cursor = replacement_edges.get(cursor, "")


class RecallLotBlockerService:
    """Persists manufacturer defective-lot recalls and blocks unsafe lots with digest-bound caching."""

    def __init__(
        self,
        repo: RecallSqliteRepository,
        code_version: str = "1.0.0",
        max_replacement_hops: int = 4,
    ) -> None:
        self._repo = repo
        self._code_version = code_version
        self._max_replacement_hops = max(1, int(max_replacement_hops))
        self._cached_index: CompiledBlockerIndex | None = None
        self._rebuilds = 0
        self._hits = 0
        self._invalidations = 0

    def current_blacklist_meta(self) -> tuple[int, str]:
        return self._repo.get_namespace_version(BLACKLIST_NAMESPACE)

    def _compute_blacklist_digest(self, cursor: Any) -> str:
        rows = cursor.execute(
            """
            SELECT bulletin_id, oem_part_no, lot_code, defect_reason, severity, replacement_part_no
            FROM recall_blacklist
            ORDER BY oem_part_no, lot_code
            """
        ).fetchall()
        encoded = json.dumps([dict(row) for row in rows], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]

    def _extract_replacement_edges(self, entries: Sequence[dict[str, Any]]) -> dict[str, str]:
        edges: dict[str, str] = {}
        for row in entries:
            src = str(row.get("oem_part_no", "")).strip().upper()
            dst = str(row.get("replacement_part_no", "")).strip().upper()
            if src and dst:
                edges[src] = dst
        return edges

    def seed_if_empty(self, blacklist_payload: dict[str, Any]) -> int:
        """Seed recall blacklist rows when namespace has not yet been initialized."""
        version_no, _ = self.current_blacklist_meta()
        if version_no > 0:
            return version_no
        blocked_lots = blacklist_payload.get("blocked_lots", [])
        new_ver, _ = self.publish_blacklist_entries(
            entries=blocked_lots,
            issued_utc=str(blacklist_payload.get("issued_utc", "")) or _utc_now_iso(),
            replace_all=True,
        )
        return new_ver

    def publish_blacklist_entries(
        self,
        entries: Sequence[dict[str, Any]],
        issued_utc: str = "",
        replace_all: bool = False,
    ) -> tuple[int, str]:
        """Validate DAG acyclicity (TRAP-54) and persist updated recall blacklist entries."""
        existing_rows = [] if replace_all else self._repo.fetch_all(
            "SELECT oem_part_no, replacement_part_no FROM recall_blacklist"
        )
        combined_edges = self._extract_replacement_edges(existing_rows)
        combined_edges.update(self._extract_replacement_edges(entries))
        verify_replacement_dag(combined_edges, max_hops=self._max_replacement_hops)

        ts_utc = issued_utc.strip() or _utc_now_iso()
        with self._repo.transaction() as cursor:
            meta_row = cursor.execute(
                "SELECT version_no FROM meta_versions WHERE namespace = ?",
                (BLACKLIST_NAMESPACE,),
            ).fetchone()
            next_version = (int(meta_row["version_no"]) if meta_row else 0) + 1

            if replace_all:
                cursor.execute("DELETE FROM recall_blacklist")

            for item in entries:
                oem_no = str(item["oem_part_no"]).strip().upper()
                lot_code = str(item["lot_code"]).strip().upper()
                bulletin_id = str(item.get("bulletin_id", f"BUL-V{next_version}")).strip().upper()
                reason = str(item.get("defect_reason", "DEFECTIVE_LOT_RECALL")).strip()
                severity = str(item.get("severity", "MANDATORY_STOP_SHIP")).strip().upper()
                replacement = str(item.get("replacement_part_no", "")).strip().upper()
                cursor.execute(
                    """
                    INSERT INTO recall_blacklist (
                        bulletin_id, oem_part_no, lot_code, defect_reason,
                        severity, replacement_part_no, blacklist_version, issued_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(oem_part_no, lot_code) DO UPDATE SET
                        bulletin_id = excluded.bulletin_id,
                        defect_reason = excluded.defect_reason,
                        severity = excluded.severity,
                        replacement_part_no = excluded.replacement_part_no,
                        blacklist_version = excluded.blacklist_version,
                        issued_utc = excluded.issued_utc
                    """,
                    (bulletin_id, oem_no, lot_code, reason, severity, replacement, next_version, ts_utc),
                )

            digest = self._compute_blacklist_digest(cursor)
            self._repo.set_namespace_version(cursor, BLACKLIST_NAMESPACE, next_version, digest, ts_utc)
            return next_version, digest

    def derive_cache_key(
        self,
        config_hash: str,
        blacklist_version: int,
        blacklist_digest: str,
        stock_snapshot_version: int,
        strict_lot_blocking: bool,
    ) -> str:
        """Compute TRAP-54 composite invalidation key from code, config, blacklist, and stock snapshot."""
        raw = (
            f"code={self._code_version}|cfg={config_hash}|bl_v={blacklist_version}|"
            f"bl_d={blacklist_digest}|stock_v={stock_snapshot_version}|strict={int(strict_lot_blocking)}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def load_or_compile_index(
        self,
        config_hash: str,
        stock_snapshot_version: int,
        strict_lot_blocking: bool = True,
    ) -> CompiledBlockerIndex:
        """Return cached blocker table iff composite key matches; otherwise invalidate and rebuild (TRAP-54)."""
        bl_version, bl_digest = self.current_blacklist_meta()
        cache_key = self.derive_cache_key(
            config_hash=config_hash,
            blacklist_version=bl_version,
            blacklist_digest=bl_digest,
            stock_snapshot_version=stock_snapshot_version,
            strict_lot_blocking=strict_lot_blocking,
        )
        if self._cached_index is not None and self._cached_index.cache_key == cache_key:
            self._hits += 1
            return CompiledBlockerIndex(
                cache_key=self._cached_index.cache_key,
                blacklist_version=self._cached_index.blacklist_version,
                blacklist_digest=self._cached_index.blacklist_digest,
                stock_snapshot_version=self._cached_index.stock_snapshot_version,
                config_hash=self._cached_index.config_hash,
                blocked_by_part_lot=self._cached_index.blocked_by_part_lot,
                replacement_edges=self._cached_index.replacement_edges,
                cache_hit=True,
            )

        if self._cached_index is not None:
            self._invalidations += 1

        rows = self._repo.fetch_all(
            """
            SELECT bulletin_id, oem_part_no, lot_code, defect_reason,
                   severity, replacement_part_no, blacklist_version, issued_utc
            FROM recall_blacklist
            ORDER BY oem_part_no, lot_code
            """
        )
        blocked_map: dict[tuple[str, str], RecallBlacklistEntry] = {}
        replacement_edges: dict[str, str] = {}
        for row in rows:
            entry = RecallBlacklistEntry(
                bulletin_id=str(row["bulletin_id"]),
                oem_part_no=str(row["oem_part_no"]),
                lot_code=str(row["lot_code"]),
                defect_reason=str(row["defect_reason"]),
                severity=str(row["severity"]),
                replacement_part_no=str(row["replacement_part_no"]),
                blacklist_version=int(row["blacklist_version"]),
                issued_utc=str(row["issued_utc"]),
            )
            blocked_map[(entry.oem_part_no, entry.lot_code)] = entry
            if entry.replacement_part_no:
                replacement_edges[entry.oem_part_no] = entry.replacement_part_no

        verify_replacement_dag(replacement_edges, max_hops=self._max_replacement_hops)
        compiled = CompiledBlockerIndex(
            cache_key=cache_key,
            blacklist_version=bl_version,
            blacklist_digest=bl_digest,
            stock_snapshot_version=stock_snapshot_version,
            config_hash=config_hash,
            blocked_by_part_lot=blocked_map,
            replacement_edges=replacement_edges,
            cache_hit=False,
        )
        self._cached_index = compiled
        self._rebuilds += 1
        return compiled

    def screen_warehouse_lots(
        self,
        lots: Sequence[WarehouseLotRecord],
        config_hash: str,
        stock_snapshot_version: int,
        strict_lot_blocking: bool = True,
        block_halted_warehouses: bool = True,
    ) -> LotScreeningOutcome:
        """Filter recalled defective lots and halted warehouse stock before final urgency ranking."""
        index = self.load_or_compile_index(
            config_hash=config_hash,
            stock_snapshot_version=stock_snapshot_version,
            strict_lot_blocking=strict_lot_blocking,
        )
        safe_by_part: dict[str, list[WarehouseLotRecord]] = {}
        blocked_events: list[BlockedLotEvent] = []
        suggestions: dict[str, str] = {}

        for lot in lots:
            bl_entry = index.blocked_by_part_lot.get((lot.oem_part_no, lot.lot_code))
            if bl_entry is not None and strict_lot_blocking:
                blocked_events.append(
                    BlockedLotEvent(
                        oem_part_no=lot.oem_part_no,
                        warehouse_id=lot.warehouse_id,
                        lot_code=lot.lot_code,
                        block_code="RECALL_BLACKLIST_LOT",
                        bulletin_id=bl_entry.bulletin_id,
                        reason=bl_entry.defect_reason,
                        suggested_replacement_part=bl_entry.replacement_part_no,
                    )
                )
                if bl_entry.replacement_part_no:
                    suggestions[lot.oem_part_no] = bl_entry.replacement_part_no
                continue

            if block_halted_warehouses and lot.stock_status == StockStatus.HALTED:
                blocked_events.append(
                    BlockedLotEvent(
                        oem_part_no=lot.oem_part_no,
                        warehouse_id=lot.warehouse_id,
                        lot_code=lot.lot_code,
                        block_code="WAREHOUSE_SHIPMENT_HALTED",
                        bulletin_id="",
                        reason=f"Warehouse {lot.warehouse_id} halted outbound dispatch for {lot.lot_code}",
                        suggested_replacement_part=index.replacement_edges.get(lot.oem_part_no, ""),
                    )
                )
                continue

            if lot.available_qty <= 0 or lot.stock_status == StockStatus.DEPLETED:
                blocked_events.append(
                    BlockedLotEvent(
                        oem_part_no=lot.oem_part_no,
                        warehouse_id=lot.warehouse_id,
                        lot_code=lot.lot_code,
                        block_code="ZERO_AVAILABLE_STOCK",
                        bulletin_id="",
                        reason=f"Lot {lot.lot_code} at {lot.warehouse_id} has no dispatchable quantity",
                        suggested_replacement_part=index.replacement_edges.get(lot.oem_part_no, ""),
                    )
                )
                continue

            safe_by_part.setdefault(lot.oem_part_no, []).append(lot)

        return LotScreeningOutcome(
            cache_key=index.cache_key,
            cache_hit=index.cache_hit,
            blacklist_version=index.blacklist_version,
            blacklist_digest=index.blacklist_digest,
            dispatchable_by_part={
                part: tuple(sorted(part_lots, key=lambda item: (item.lead_time_hours, item.warehouse_id, item.lot_code)))
                for part, part_lots in sorted(safe_by_part.items())
            },
            blocked_events=tuple(blocked_events),
            replacement_suggestions=suggestions,
        )

    def cache_stats(self) -> BlockerCacheStats:
        return BlockerCacheStats(
            active_cache_key=self._cached_index.cache_key if self._cached_index else "",
            rebuilds=self._rebuilds,
            hits=self._hits,
            invalidations=self._invalidations,
        )
