"""Unit tests for M7 claim_fulfill_audit covering version pinning, WAL reload, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from auto_body_part_recall.claim_fulfill_audit import ClaimFulfillAuditService
from auto_body_part_recall.recall_lot_blocker.models import BlockedLotEvent, LotScreeningOutcome
from auto_body_part_recall.storage_repo import RecallSqliteRepository
from auto_body_part_recall.urgency_rank_merger.models import MergedDispatchItem, UrgencyMergeOutcome
from auto_body_part_recall.vin_damage_parser import VinDamageParser


class TestClaimFulfillAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "audit_test.db"
        self.repo = RecallSqliteRepository(self.db_path)
        self.audit = ClaimFulfillAuditService(self.repo)
        self.parser = VinDamageParser()
        self.bundle = self.parser.parse_claim(
            {
                "claim_id": "CLM-AUD-01",
                "vin": "LNBSCU3H9RT104821",
                "region_code": "EAST_CN",
                "urgency_tier": "CRITICAL_IMMOBILIZED",
                "cutoff_utc": "2026-12-01T00:00:00Z",
                "dispatcher_id": "DSP-01",
                "damage_lines": [
                    {"line_id": "LN-1", "oem_part_no": "EVB-1010-FB-01", "part_text": "前杠皮", "qty": 1}
                ],
            }
        )
        self.screening = LotScreeningOutcome(
            cache_key="ck-001",
            cache_hit=False,
            blacklist_version=2,
            blacklist_digest="bldig-002",
            dispatchable_by_part={},
            blocked_events=(
                BlockedLotEvent(
                    oem_part_no="EVB-1010-FB-01",
                    warehouse_id="WH-SH-01",
                    lot_code="LOT-2026Q2-FB88",
                    block_code="RECALL_BLACKLIST_LOT",
                    bulletin_id="BUL-2026-041",
                    reason="焊点虚焊",
                    suggested_replacement_part="EVB-1010-FB-01R",
                ),
            ),
            replacement_suggestions={"EVB-1010-FB-01": "EVB-1010-FB-01R"},
        )
        self.merge_outcome = UrgencyMergeOutcome(
            ranked_items=(
                MergedDispatchItem(
                    oem_part_no="EVB-1010-FB-01R",
                    part_name="前保险杠蒙皮总成（改良加强版）",
                    platform_code="EV-P1-SEDAN",
                    selected_warehouse_id="WH-SH-01",
                    selected_lot_code="LOT-2026Q3-FBR2",
                    available_qty=12,
                    lead_time_hours=8,
                    hist_display_slot=9,
                    ips_weight=3.34,
                    base_fusion_score=0.75,
                    debiased_fusion_score=1.06,
                    urgency_bonus=0.22,
                    sla_bonus=0.10,
                    final_dispatch_score=1.38,
                    replaced_defective_part="EVB-1010-FB-01",
                    channel_breakdown=(),
                ),
            ),
            unfulfillable_parts=(),
            ips_enabled=True,
            rrf_k=32,
            channel_counts={"oem_lexical": 1, "platform_fitment": 1, "defect_cooccur": 0},
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_dispatch_pins_stock_and_blacklist_versions(self) -> None:
        """Persisted receipt pins stock version, blacklist version/digest, config hash, and blocked lots."""
        receipt = self.audit.record_dispatch(
            bundle=self.bundle,
            status_code="OK",
            stock_snapshot_version=3,
            stock_snapshot_digest="stkdig-003",
            config_hash="cfghash-999",
            screening=self.screening,
            merge_outcome=self.merge_outcome,
        )
        self.assertEqual(receipt.version_pins.stock_snapshot_version, 3)
        self.assertEqual(receipt.version_pins.blacklist_version, 2)
        self.assertEqual(receipt.version_pins.blacklist_digest, "bldig-002")
        self.assertEqual(len(receipt.blocked_events), 1)

    def test_fresh_instance_reloads_receipt_from_sqlite_wal(self) -> None:
        """Restarted ClaimFulfillAuditService reloads exact persisted receipt by receipt_id."""
        written = self.audit.record_dispatch(
            self.bundle, "OK", 1, "stk-1", "cfg-1", self.screening, self.merge_outcome
        )
        fresh_service = ClaimFulfillAuditService(RecallSqliteRepository(self.db_path))
        loaded = fresh_service.get_receipt(written.receipt_id)
        assert loaded is not None
        self.assertEqual(loaded["claim_id"], "CLM-AUD-01")
        self.assertEqual(loaded["version_pins"]["blacklist_digest"], "bldig-002")

    def test_list_recent_receipts_filters_by_claim_id(self) -> None:
        """list_recent_receipts supports filtering by claim_id accurately."""
        self.audit.record_dispatch(self.bundle, "OK", 1, "stk-1", "cfg-1", self.screening, self.merge_outcome)
        other = self.parser.parse_claim({"claim_id": "CLM-AUD-02", "vin": "LSGKE52H4ST209314", "damage_lines": []})
        self.audit.record_dispatch(other, "EMPTY_QUERY", 1, "stk-1", "cfg-1", self.screening, self.merge_outcome)

        filtered = self.audit.list_recent_receipts(limit=10, claim_id="CLM-AUD-02")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].claim_id, "CLM-AUD-02")
        self.assertEqual(filtered[0].status_code, "EMPTY_QUERY")

    def test_missing_receipt_id_returns_none(self) -> None:
        """Looking up an unknown receipt_id cleanly returns None."""
        self.assertIsNone(self.audit.get_receipt("AUD-DOESNOTEXIST"))

    def test_export_audit_archive_atomic_write_and_sha256_verified(self) -> None:
        """export_audit_archive writes valid JSON atomically with matching SHA-256 checksum."""
        self.audit.record_dispatch(self.bundle, "OK", 1, "stk-1", "cfg-1", self.screening, self.merge_outcome)
        out_file = Path(self._tmp.name) / "exports" / "archive.json"
        summary = self.audit.export_audit_archive(out_file)
        self.assertEqual(summary.receipt_count, 1)
        actual_hash = hashlib.sha256(out_file.read_bytes()).hexdigest()
        self.assertEqual(summary.sha256_digest, actual_hash)
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["receipts"][0]["claim_id"], "CLM-AUD-01")

    def test_empty_ledger_archive_exports_zero_receipts_cleanly(self) -> None:
        """Exporting an empty audit ledger writes receipt_count=0 without error."""
        out_file = Path(self._tmp.name) / "exports" / "empty_archive.json"
        summary = self.audit.export_audit_archive(out_file)
        self.assertEqual(summary.receipt_count, 0)
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["receipts"], [])


if __name__ == "__main__":
    unittest.main()
