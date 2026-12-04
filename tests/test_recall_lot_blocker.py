"""Unit tests for M5 recall_lot_blocker covering defective-lot blocking and TRAP-54 DAG/cache invalidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from auto_body_part_recall.recall_lot_blocker import (
    BlockerGraphCycleError,
    RecallLotBlockerService,
    verify_replacement_dag,
)
from auto_body_part_recall.storage_repo import RecallSqliteRepository
from auto_body_part_recall.warehouse_stock_sync import WarehouseStockSyncService

SEED_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestRecallLotBlocker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = RecallSqliteRepository(Path(self._tmp.name) / "blocker_test.db")
        self.stock = WarehouseStockSyncService(self.repo)
        parts_seed = json.loads((SEED_DIR / "parts_and_stock_seed.json").read_text(encoding="utf-8"))
        self.stock.seed_if_empty(parts_seed["warehouse_inventory"], parts_seed["interchange_links"])

        self.blocker = RecallLotBlockerService(self.repo, code_version="1.0.0", max_replacement_hops=4)
        bl_seed = json.loads((SEED_DIR / "recall_blacklist_seed.json").read_text(encoding="utf-8"))
        self.blocker.seed_if_empty(bl_seed)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_blocks_recalled_defective_lot_and_suggests_safe_replacement(self) -> None:
        """Defective lot LOT-2026Q2-FB88 is blocked while clean lot LOT-2026Q3-FB91 remains dispatchable."""
        lots = self.stock.list_lots_for_parts(["EVB-1010-FB-01", "EVB-1010-FB-01R"])
        outcome = self.blocker.screen_warehouse_lots(lots, config_hash="cfg-v1", stock_snapshot_version=1)
        blocked_lots = {(evt.oem_part_no, evt.lot_code) for evt in outcome.blocked_events}
        self.assertIn(("EVB-1010-FB-01", "LOT-2026Q2-FB88"), blocked_lots)
        self.assertEqual(outcome.replacement_suggestions.get("EVB-1010-FB-01"), "EVB-1010-FB-01R")
        safe_fb_lots = [lot.lot_code for lot in outcome.dispatchable_by_part.get("EVB-1010-FB-01", ())]
        self.assertEqual(safe_fb_lots, ["LOT-2026Q3-FB91"])

    def test_blocks_halted_warehouse_lot_separately_from_recall_blacklist(self) -> None:
        """Halted warehouse stock is blocked with WAREHOUSE_SHIPMENT_HALTED when strict_lot_blocking=False."""
        lots = self.stock.list_lots_for_parts(["EVB-3010-TG-01"])
        outcome = self.blocker.screen_warehouse_lots(
            lots,
            config_hash="cfg-v1",
            stock_snapshot_version=1,
            strict_lot_blocking=False,
            block_halted_warehouses=True,
        )
        self.assertEqual(len(outcome.blocked_events), 1)
        self.assertEqual(outcome.blocked_events[0].block_code, "WAREHOUSE_SHIPMENT_HALTED")
        self.assertEqual(len(outcome.dispatchable_by_part["EVB-3010-TG-01"]), 1)

    def test_trap54_cache_hits_when_upstream_unchanged_and_invalidates_on_config_or_stock_change(self) -> None:
        """TRAP-54: Identical digest hits cache; changing config_hash or stock_snapshot_version invalidates cache."""
        idx1 = self.blocker.load_or_compile_index(config_hash="cfg-a", stock_snapshot_version=1)
        idx2 = self.blocker.load_or_compile_index(config_hash="cfg-a", stock_snapshot_version=1)
        self.assertFalse(idx1.cache_hit)
        self.assertTrue(idx2.cache_hit)

        idx3 = self.blocker.load_or_compile_index(config_hash="cfg-b", stock_snapshot_version=1)
        idx4 = self.blocker.load_or_compile_index(config_hash="cfg-b", stock_snapshot_version=2)
        self.assertFalse(idx3.cache_hit)
        self.assertFalse(idx4.cache_hit)
        self.assertNotEqual(idx1.cache_key, idx3.cache_key)
        self.assertNotEqual(idx3.cache_key, idx4.cache_key)
        self.assertEqual(self.blocker.cache_stats().invalidations, 2)

    def test_trap54_publishing_new_recall_lot_immediately_invalidates_stale_cache(self) -> None:
        """TRAP-54: Publishing a newly recalled lot forces cache invalidation and blocks the newly recalled lot."""
        lots = self.stock.list_lots_for_parts(["EVB-1012-HL-L1"])
        before = self.blocker.screen_warehouse_lots(lots, config_hash="cfg-v1", stock_snapshot_version=1)
        self.assertEqual(len(before.blocked_events), 0)

        self.blocker.publish_blacklist_entries(
            [
                {
                    "bulletin_id": "BUL-2026-099",
                    "oem_part_no": "EVB-1012-HL-L1",
                    "lot_code": "LOT-2026Q3-HL12",
                    "defect_reason": "LED驱动板密封胶失效进水",
                    "severity": "MANDATORY_STOP_SHIP",
                    "replacement_part_no": "",
                }
            ]
        )
        after = self.blocker.screen_warehouse_lots(lots, config_hash="cfg-v1", stock_snapshot_version=1)
        self.assertFalse(after.cache_hit)
        self.assertNotEqual(before.cache_key, after.cache_key)
        self.assertEqual(len(after.blocked_events), 1)
        self.assertEqual(after.blocked_events[0].bulletin_id, "BUL-2026-099")

    def test_trap54_cyclic_replacement_chain_rejected_before_commit(self) -> None:
        """TRAP-54: Publishing a cyclic A->B->A replacement chain raises BlockerGraphCycleError."""
        with self.assertRaises(BlockerGraphCycleError) as ctx:
            self.blocker.publish_blacklist_entries(
                [
                    {
                        "bulletin_id": "BUL-CYC-X",
                        "oem_part_no": "EVB-1010-FB-01R",
                        "lot_code": "LOT-2026Q3-FBR2",
                        "defect_reason": "循环测试",
                        "replacement_part_no": "EVB-1010-FB-01",
                    }
                ]
            )
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_trap54_replacement_chain_exceeding_max_hops_raises_value_error(self) -> None:
        """TRAP-54: Overly deep replacement supersession chains exceeding max_hops raise ValueError."""
        deep_chain = {"P1": "P2", "P2": "P3", "P3": "P4", "P4": "P5", "P5": "P6"}
        with self.assertRaises(ValueError):
            verify_replacement_dag(deep_chain, max_hops=3)


if __name__ == "__main__":
    unittest.main()
