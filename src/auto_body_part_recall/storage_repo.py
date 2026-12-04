"""SQLite WAL repository managing stock inventory, interchange links, recall lots, and audit receipts."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterator

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta_versions (
        namespace TEXT PRIMARY KEY,
        version_no INTEGER NOT NULL,
        digest_hex TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS warehouse_stock (
        warehouse_id TEXT NOT NULL,
        oem_part_no TEXT NOT NULL,
        lot_code TEXT NOT NULL,
        region_code TEXT NOT NULL,
        available_qty INTEGER NOT NULL,
        stock_status TEXT NOT NULL,
        lead_time_hours INTEGER NOT NULL,
        row_version INTEGER NOT NULL DEFAULT 1,
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (warehouse_id, oem_part_no, lot_code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS interchange_links (
        source_part TEXT NOT NULL,
        target_part TEXT NOT NULL,
        link_type TEXT NOT NULL,
        created_utc TEXT NOT NULL,
        PRIMARY KEY (source_part, target_part, link_type)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recall_blacklist (
        bulletin_id TEXT NOT NULL,
        oem_part_no TEXT NOT NULL,
        lot_code TEXT NOT NULL,
        defect_reason TEXT NOT NULL,
        severity TEXT NOT NULL,
        replacement_part_no TEXT NOT NULL,
        blacklist_version INTEGER NOT NULL,
        issued_utc TEXT NOT NULL,
        PRIMARY KEY (oem_part_no, lot_code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dispatch_audit_receipts (
        receipt_id TEXT PRIMARY KEY,
        claim_id TEXT NOT NULL,
        vin TEXT NOT NULL,
        platform_code TEXT NOT NULL,
        status_code TEXT NOT NULL,
        stock_snapshot_version INTEGER NOT NULL,
        blacklist_version INTEGER NOT NULL,
        blacklist_digest TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        cutoff_utc TEXT NOT NULL,
        recommended_count INTEGER NOT NULL,
        blocked_count INTEGER NOT NULL,
        conflict_count INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        recorded_utc TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_audit_claim_id ON dispatch_audit_receipts (claim_id, recorded_utc DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS fulfillment_receipts (
        fulfillment_receipt_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        request_hash TEXT NOT NULL,
        policy_version TEXT NOT NULL,
        status_code TEXT NOT NULL,
        order_count INTEGER NOT NULL,
        demand_count INTEGER NOT NULL,
        allocation_count INTEGER NOT NULL,
        allocated_qty_total INTEGER NOT NULL,
        stock_version_before INTEGER NOT NULL,
        stock_version_after INTEGER NOT NULL,
        blacklist_version INTEGER NOT NULL,
        issued_utc TEXT NOT NULL,
        recorded_utc TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fulfillment_orders (
        fulfillment_receipt_id TEXT NOT NULL,
        claim_id TEXT NOT NULL,
        order_index INTEGER NOT NULL,
        order_status TEXT NOT NULL,
        kit_complete INTEGER NOT NULL,
        PRIMARY KEY (fulfillment_receipt_id, claim_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fulfillment_orders_claim
        ON fulfillment_orders (claim_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fulfillment_receipts_issued
        ON fulfillment_receipts (recorded_utc DESC, fulfillment_receipt_id DESC)
    """,
)


class RecallSqliteRepository:
    """Dedicated SQLite WAL persistence gateway with atomic file export helpers."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Cursor]:
        conn = self._open_conn()
        try:
            cursor = conn.cursor()
            yield cursor
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Cursor]:
        """Serialize cross-thread/process writers with an explicit ``BEGIN IMMEDIATE``.

        Used by batch fulfillment so idempotency check, live stock re-verification,
        conditional deduction, receipt persistence, and snapshot version bump commit atomically.
        """
        conn = self._open_conn()
        conn.isolation_level = None  # explicit transaction control below
        try:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            yield cursor
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.transaction() as cursor:
            for ddl in SCHEMA_STATEMENTS:
                cursor.execute(ddl)

    def journal_mode(self) -> str:
        with self.transaction() as cursor:
            row = cursor.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def get_namespace_version(self, namespace: str) -> tuple[int, str]:
        with self.transaction() as cursor:
            row = cursor.execute(
                "SELECT version_no, digest_hex FROM meta_versions WHERE namespace = ?",
                (namespace,),
            ).fetchone()
            if row is None:
                return 0, ""
            return int(row["version_no"]), str(row["digest_hex"])

    def set_namespace_version(
        self,
        cursor: sqlite3.Cursor,
        namespace: str,
        version_no: int,
        digest_hex: str,
        updated_utc: str,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO meta_versions (namespace, version_no, digest_hex, updated_utc)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(namespace) DO UPDATE SET
                version_no = excluded.version_no,
                digest_hex = excluded.digest_hex,
                updated_utc = excluded.updated_utc
            """,
            (namespace, int(version_no), digest_hex, updated_utc),
        )

    def fetch_all(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.transaction() as cursor:
            rows = cursor.execute(query, params).fetchall()
            return [dict(row) for row in rows]

    def fetch_one(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.transaction() as cursor:
            row = cursor.execute(query, params).fetchone()
            return dict(row) if row is not None else None

    def table_counts(self) -> dict[str, int]:
        tables = (
            "warehouse_stock",
            "interchange_links",
            "recall_blacklist",
            "dispatch_audit_receipts",
            "fulfillment_receipts",
            "fulfillment_orders",
        )
        counts: dict[str, int] = {}
        with self.transaction() as cursor:
            for table_name in tables:
                row = cursor.execute(f"SELECT COUNT(*) AS cnt FROM {table_name}").fetchone()
                counts[table_name] = int(row["cnt"]) if row else 0
        return counts


def write_atomic_json(target_path: Path, payload: dict[str, Any]) -> Path:
    """Write JSON payload via sibling temp file + fsync + os.replace to avoid partial writes."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + f".tmp.{os.getpid()}")
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    with tmp_path.open("w", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, target)
    return target
