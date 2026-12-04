"""SQLite WAL warehouse stock sync with TRAP-21 bidirectional audit and TRAP-26 optimistic lock."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Sequence

from ..storage_repo import RecallSqliteRepository
from .models import (
    AsymmetricLinkReport,
    InterchangeLinkRecord,
    LotAllocationUnavailableError,
    MissingReverseEdge,
    StaleStockRevisionError,
    StockStatus,
    WarehouseLotRecord,
)

STOCK_NAMESPACE = "warehouse_stock"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class WarehouseStockSyncService:
    """Manages regional inventory lots, bidirectional interchange links, and optimistic concurrency."""

    def __init__(self, repo: RecallSqliteRepository) -> None:
        self._repo = repo

    def current_snapshot_meta(self) -> tuple[int, str]:
        """Return current global stock snapshot version and deterministic digest."""
        return self._repo.get_namespace_version(STOCK_NAMESPACE)

    def _compute_stock_digest(self, cursor: Any) -> str:
        rows = cursor.execute(
            """
            SELECT warehouse_id, oem_part_no, lot_code, available_qty, stock_status, lead_time_hours, row_version
            FROM warehouse_stock
            ORDER BY warehouse_id, oem_part_no, lot_code
            """
        ).fetchall()
        serial = [dict(row) for row in rows]
        encoded = json.dumps(serial, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]

    def seed_if_empty(
        self,
        inventory_rows: Sequence[dict[str, Any]],
        interchange_rows: Sequence[dict[str, Any]],
    ) -> int:
        """Seed initial stock lots and bidirectional interchange edges when database is empty."""
        version_no, _ = self.current_snapshot_meta()
        if version_no > 0:
            return version_no

        now_iso = _utc_now_iso()
        with self._repo.transaction() as cursor:
            for row in inventory_rows:
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO warehouse_stock (
                        warehouse_id, oem_part_no, lot_code, region_code,
                        available_qty, stock_status, lead_time_hours, row_version, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        str(row["warehouse_id"]).strip().upper(),
                        str(row["oem_part_no"]).strip().upper(),
                        str(row["lot_code"]).strip().upper(),
                        str(row.get("region_code", "EAST_CN")).strip().upper(),
                        max(0, int(row.get("available_qty", 0))),
                        StockStatus(str(row.get("stock_status", "ACTIVE")).strip().upper()).value,
                        max(1, int(row.get("lead_time_hours", 12))),
                        now_iso,
                    ),
                )
            for link in interchange_rows:
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO interchange_links (source_part, target_part, link_type, created_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        str(link["source_part"]).strip().upper(),
                        str(link["target_part"]).strip().upper(),
                        str(link.get("link_type", "INTERCHANGE")).strip().upper(),
                        now_iso,
                    ),
                )
            digest = self._compute_stock_digest(cursor)
            self._repo.set_namespace_version(cursor, STOCK_NAMESPACE, 1, digest, now_iso)
        return 1

    def commit_stock_delta(
        self,
        expected_snapshot_version: int,
        updates: Sequence[dict[str, Any]],
    ) -> tuple[int, str, int]:
        """Atomically apply stock lot updates guarded by optimistic lock version (TRAP-26)."""
        now_iso = _utc_now_iso()
        with self._repo.transaction() as cursor:
            meta_row = cursor.execute(
                "SELECT version_no FROM meta_versions WHERE namespace = ?",
                (STOCK_NAMESPACE,),
            ).fetchone()
            actual_version = int(meta_row["version_no"]) if meta_row else 0
            if int(expected_snapshot_version) != actual_version:
                raise StaleStockRevisionError(
                    expected_version=int(expected_snapshot_version),
                    actual_version=actual_version,
                    scope="warehouse_stock_snapshot",
                )

            applied = 0
            for item in updates:
                wh_id = str(item["warehouse_id"]).strip().upper()
                oem_no = str(item["oem_part_no"]).strip().upper()
                lot_code = str(item["lot_code"]).strip().upper()
                region_code = str(item.get("region_code", "EAST_CN")).strip().upper()
                qty = max(0, int(item.get("available_qty", 0)))
                status = StockStatus(str(item.get("stock_status", "ACTIVE")).strip().upper())
                lead_hours = max(1, int(item.get("lead_time_hours", 12)))

                existing = cursor.execute(
                    """
                    SELECT row_version FROM warehouse_stock
                    WHERE warehouse_id = ? AND oem_part_no = ? AND lot_code = ?
                    """,
                    (wh_id, oem_no, lot_code),
                ).fetchone()

                if existing is not None:
                    current_row_ver = int(existing["row_version"])
                    if "expected_row_version" in item and int(item["expected_row_version"]) != current_row_ver:
                        raise StaleStockRevisionError(
                            expected_version=int(item["expected_row_version"]),
                            actual_version=current_row_ver,
                            scope=f"{wh_id}:{oem_no}:{lot_code}",
                        )
                    cursor.execute(
                        """
                        UPDATE warehouse_stock
                        SET region_code = ?, available_qty = ?, stock_status = ?,
                            lead_time_hours = ?, row_version = ?, updated_utc = ?
                        WHERE warehouse_id = ? AND oem_part_no = ? AND lot_code = ?
                        """,
                        (
                            region_code,
                            qty,
                            status.value,
                            lead_hours,
                            current_row_ver + 1,
                            now_iso,
                            wh_id,
                            oem_no,
                            lot_code,
                        ),
                    )
                else:
                    cursor.execute(
                        """
                        INSERT INTO warehouse_stock (
                            warehouse_id, oem_part_no, lot_code, region_code,
                            available_qty, stock_status, lead_time_hours, row_version, updated_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (wh_id, oem_no, lot_code, region_code, qty, status.value, lead_hours, now_iso),
                    )
                applied += 1

            next_version = actual_version + 1
            digest = self._compute_stock_digest(cursor)
            self._repo.set_namespace_version(cursor, STOCK_NAMESPACE, next_version, digest, now_iso)
            return next_version, digest, applied

    def read_stock_meta_on_cursor(self, cursor: Any) -> tuple[int, str]:
        """Read the current stock snapshot version/digest on an external transaction cursor."""
        row = cursor.execute(
            "SELECT version_no, digest_hex FROM meta_versions WHERE namespace = ?",
            (STOCK_NAMESPACE,),
        ).fetchone()
        if row is None:
            return 0, ""
        return int(row["version_no"]), str(row["digest_hex"])

    def deduct_allocation_on_cursor(
        self,
        cursor: Any,
        *,
        warehouse_id: str,
        oem_part_no: str,
        lot_code: str,
        qty: int,
        now_iso: str,
    ) -> tuple[int, int, int, str]:
        """Conditionally deduct allocated qty from a live lot inside the caller's write tx.

        Returns ``(qty_before, qty_after, row_version_after, status_after)``. The guarded
        UPDATE is the M8 "only real still-shippable remainder is issued" guarantee: it never
        drives ``available_qty`` negative and never deducts from a non-ACTIVE lot.
        """
        wh_id = str(warehouse_id).strip().upper()
        oem_no = str(oem_part_no).strip().upper()
        lot = str(lot_code).strip().upper()
        need = max(1, int(qty))

        row = cursor.execute(
            """
            SELECT available_qty, stock_status, row_version
            FROM warehouse_stock
            WHERE warehouse_id = ? AND oem_part_no = ? AND lot_code = ?
            """,
            (wh_id, oem_no, lot),
        ).fetchone()
        if row is None:
            raise LotAllocationUnavailableError(wh_id, oem_no, lot, need, 0, "MISSING_LOT")
        before_qty = int(row["available_qty"])
        current_status = str(row["stock_status"])
        current_row_ver = int(row["row_version"])

        updated = cursor.execute(
            """
            UPDATE warehouse_stock
            SET available_qty = available_qty - ?,
                stock_status = CASE
                    WHEN available_qty - ? <= 0 THEN 'DEPLETED'
                    ELSE stock_status
                END,
                row_version = row_version + 1,
                updated_utc = ?
            WHERE warehouse_id = ? AND oem_part_no = ? AND lot_code = ?
              AND stock_status = 'ACTIVE'
              AND available_qty >= ?
            """,
            (need, need, now_iso, wh_id, oem_no, lot, need),
        )
        if updated.rowcount != 1:
            raise LotAllocationUnavailableError(
                wh_id, oem_no, lot, need, before_qty, current_status
            )

        after_row = cursor.execute(
            """
            SELECT available_qty, stock_status, row_version
            FROM warehouse_stock
            WHERE warehouse_id = ? AND oem_part_no = ? AND lot_code = ?
            """,
            (wh_id, oem_no, lot),
        ).fetchone()
        return (
            before_qty,
            int(after_row["available_qty"]),
            int(after_row["row_version"]),
            str(after_row["stock_status"]),
        )

    def advance_snapshot_version_on_cursor(self, cursor: Any, now_iso: str) -> tuple[int, str]:
        """Bump the global stock snapshot version and recompute its digest after deductions."""
        current_ver, _ = self.read_stock_meta_on_cursor(cursor)
        next_version = current_ver + 1
        digest = self._compute_stock_digest(cursor)
        self._repo.set_namespace_version(cursor, STOCK_NAMESPACE, next_version, digest, now_iso)
        return next_version, digest

    def list_lots_for_parts(self, oem_parts: Sequence[str] | None = None) -> tuple[WarehouseLotRecord, ...]:
        """Load persisted inventory lots filtered optionally by OEM part numbers."""
        if oem_parts:
            cleaned = sorted({str(part).strip().upper() for part in oem_parts if str(part).strip()})
            if not cleaned:
                return ()
            placeholders = ",".join("?" for _ in cleaned)
            rows = self._repo.fetch_all(
                f"""
                SELECT warehouse_id, region_code, oem_part_no, lot_code,
                       available_qty, stock_status, lead_time_hours, row_version, updated_utc
                FROM warehouse_stock
                WHERE oem_part_no IN ({placeholders})
                ORDER BY oem_part_no, lead_time_hours, warehouse_id, lot_code
                """,
                tuple(cleaned),
            )
        else:
            rows = self._repo.fetch_all(
                """
                SELECT warehouse_id, region_code, oem_part_no, lot_code,
                       available_qty, stock_status, lead_time_hours, row_version, updated_utc
                FROM warehouse_stock
                ORDER BY oem_part_no, lead_time_hours, warehouse_id, lot_code
                """
            )
        return tuple(
            WarehouseLotRecord(
                warehouse_id=str(row["warehouse_id"]),
                region_code=str(row["region_code"]),
                oem_part_no=str(row["oem_part_no"]),
                lot_code=str(row["lot_code"]),
                available_qty=int(row["available_qty"]),
                stock_status=StockStatus(str(row["stock_status"])),
                lead_time_hours=int(row["lead_time_hours"]),
                row_version=int(row["row_version"]),
                updated_utc=str(row["updated_utc"]),
            )
            for row in rows
        )

    def register_interchange_link(
        self,
        source_part: str,
        target_part: str,
        link_type: str = "INTERCHANGE",
        bidirectional: bool = True,
    ) -> None:
        """Insert an interchange/kit edge, optionally one-sided to simulate/test TRAP-21 detection."""
        src = source_part.strip().upper()
        dst = target_part.strip().upper()
        kind = link_type.strip().upper()
        if not src or not dst or src == dst:
            raise ValueError("Interchange link requires two distinct non-empty OEM part numbers")
        now_iso = _utc_now_iso()
        with self._repo.transaction() as cursor:
            cursor.execute(
                """
                INSERT OR IGNORE INTO interchange_links (source_part, target_part, link_type, created_utc)
                VALUES (?, ?, ?, ?)
                """,
                (src, dst, kind, now_iso),
            )
            if bidirectional:
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO interchange_links (source_part, target_part, link_type, created_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (dst, src, kind, now_iso),
                )

    def list_interchange_links(self) -> tuple[InterchangeLinkRecord, ...]:
        rows = self._repo.fetch_all(
            """
            SELECT source_part, target_part, link_type, created_utc
            FROM interchange_links
            ORDER BY link_type, source_part, target_part
            """
        )
        return tuple(
            InterchangeLinkRecord(
                source_part=str(row["source_part"]),
                target_part=str(row["target_part"]),
                link_type=str(row["link_type"]),
                created_utc=str(row["created_utc"]),
            )
            for row in rows
        )

    def audit_bidirectional_links(self) -> AsymmetricLinkReport:
        """Verify every A->B interchange/kit edge has a matching B->A reverse edge (TRAP-21)."""
        links = self.list_interchange_links()
        edge_set = {(link.source_part, link.target_part, link.link_type) for link in links}
        missing: list[MissingReverseEdge] = []
        for link in links:
            reverse_tuple = (link.target_part, link.source_part, link.link_type)
            if reverse_tuple not in edge_set:
                missing.append(
                    MissingReverseEdge(
                        present_source=link.source_part,
                        present_target=link.target_part,
                        missing_source=link.target_part,
                        missing_target=link.source_part,
                        link_type=link.link_type,
                    )
                )
        return AsymmetricLinkReport(
            is_consistent=len(missing) == 0,
            total_edges=len(links),
            missing_reverse_edges=tuple(missing),
        )

    def repair_missing_reverse_links(self) -> int:
        """Backfill symmetric reverse edges reported by TRAP-21 audit."""
        report = self.audit_bidirectional_links()
        if report.is_consistent:
            return 0
        now_iso = _utc_now_iso()
        with self._repo.transaction() as cursor:
            for edge in report.missing_reverse_edges:
                cursor.execute(
                    """
                    INSERT OR IGNORE INTO interchange_links (source_part, target_part, link_type, created_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (edge.missing_source, edge.missing_target, edge.link_type, now_iso),
                )
        return len(report.missing_reverse_edges)
