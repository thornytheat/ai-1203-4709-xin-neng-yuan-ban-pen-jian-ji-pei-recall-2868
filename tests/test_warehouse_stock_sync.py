"""Unit tests for M4 warehouse_stock_sync covering WAL persistence, TRAP-21 links, and TRAP-26 locking."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from auto_body_part_recall.storage_repo import RecallSqliteRepository
from auto_body_part_recall.warehouse_stock_sync import (
    StaleStockRevisionError,
    StockStatus,
    WarehouseStockSyncService,
)

SEED_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "parts_and_stock_seed.json"


class TestWarehouseStockSync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "stock_test.db"
        self.repo = RecallSqliteRepository(self.db_path)
        self.service = WarehouseStockSyncService(self.repo)
        seed_doc = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        self.service.seed_if_empty(seed_doc["warehouse_inventory"], seed_doc["interchange_links"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sqlite_wal_mode_and_initial_seed_persisted(self) -> None:
        """SQLite repository operates in WAL mode and persists initial stock snapshot version 1."""
        self.assertEqual(self.repo.journal_mode(), "wal")
        ver, digest = self.service.current_snapshot_meta()
        self.assertEqual(ver, 1)
        self.assertEqual(len(digest), 24)
        self.assertGreaterEqual(len(self.service.list_lots_for_parts()), 10)

    def test_trap26_optimistic_lock_advances_version_and_rejects_stale_commit(self) -> None:
        """TRAP-26: Committing with matching version increments snapshot; stale version raises StaleStockRevisionError."""
        next_ver, _, applied = self.service.commit_stock_delta(
            expected_snapshot_version=1,
            updates=[
                {
                    "warehouse_id": "WH-SH-01",
                    "oem_part_no": "EVB-1012-HL-L1",
                    "lot_code": "LOT-2026Q3-HL12",
                    "region_code": "EAST_CN",
                    "available_qty": 19,
                    "stock_status": "ACTIVE",
                    "lead_time_hours": 5,
                }
            ],
        )
        self.assertEqual(next_ver, 2)
        self.assertEqual(applied, 1)

        with self.assertRaises(StaleStockRevisionError) as ctx:
            self.service.commit_stock_delta(
                expected_snapshot_version=1,
                updates=[
                    {
                        "warehouse_id": "WH-SH-01",
                        "oem_part_no": "EVB-1012-HL-L1",
                        "lot_code": "LOT-2026Q3-HL12",
                        "region_code": "EAST_CN",
                        "available_qty": 999,
                        "stock_status": "ACTIVE",
                        "lead_time_hours": 5,
                    }
                ],
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        lots = self.service.list_lots_for_parts(["EVB-1012-HL-L1"])
        self.assertEqual(lots[0].available_qty, 19)

    def test_trap26_row_level_expected_version_mismatch_aborts_transaction(self) -> None:
        """TRAP-26: Row-level expected_row_version mismatch rolls back the entire commit atomically."""
        with self.assertRaises(StaleStockRevisionError):
            self.service.commit_stock_delta(
                expected_snapshot_version=1,
                updates=[
                    {
                        "warehouse_id": "WH-SH-01",
                        "oem_part_no": "EVB-1012-HL-L1",
                        "lot_code": "LOT-2026Q3-HL12",
                        "region_code": "EAST_CN",
                        "available_qty": 3,
                        "stock_status": "HALTED",
                        "lead_time_hours": 6,
                        "expected_row_version": 9,
                    }
                ],
            )
        ver, _ = self.service.current_snapshot_meta()
        self.assertEqual(ver, 1)

    def test_trap21_asymmetric_one_way_interchange_link_detected_and_repaired(self) -> None:
        """TRAP-21: One-way A->B edge without B->A is flagged in missing_reverse_edges and repaired cleanly."""
        self.assertTrue(self.service.audit_bidirectional_links().is_consistent)
        self.service.register_interchange_link(
            "EVB-1020-FN-L1",
            "EVB-1022-HD-01",
            link_type="KIT_COMPANION",
            bidirectional=False,
        )
        report = self.service.audit_bidirectional_links()
        self.assertFalse(report.is_consistent)
        self.assertEqual(len(report.missing_reverse_edges), 1)
        missing = report.missing_reverse_edges[0]
        self.assertEqual((missing.missing_source, missing.missing_target), ("EVB-1022-HD-01", "EVB-1020-FN-L1"))

        repaired = self.service.repair_missing_reverse_links()
        self.assertEqual(repaired, 1)
        self.assertTrue(self.service.audit_bidirectional_links().is_consistent)

    def test_reload_from_disk_preserves_committed_halted_status(self) -> None:
        """Fresh repository/service instance reloads persisted HALTED status from SQLite WAL."""
        self.service.commit_stock_delta(
            expected_snapshot_version=1,
            updates=[
                {
                    "warehouse_id": "WH-SH-01",
                    "oem_part_no": "EVB-1020-FN-L1",
                    "lot_code": "LOT-2026Q3-FN05",
                    "region_code": "EAST_CN",
                    "available_qty": 11,
                    "stock_status": "HALTED",
                    "lead_time_hours": 7,
                }
            ],
        )
        reloaded = WarehouseStockSyncService(RecallSqliteRepository(self.db_path))
        lot = reloaded.list_lots_for_parts(["EVB-1020-FN-L1"])[0]
        self.assertEqual(lot.stock_status, StockStatus.HALTED)
        self.assertEqual(lot.row_version, 2)

    def test_self_loop_interchange_link_rejected(self) -> None:
        """Registering a self-referencing interchange edge raises ValueError."""
        with self.assertRaises(ValueError):
            self.service.register_interchange_link("EVB-1010-FB-01", "EVB-1010-FB-01")


if __name__ == "__main__":
    unittest.main()
