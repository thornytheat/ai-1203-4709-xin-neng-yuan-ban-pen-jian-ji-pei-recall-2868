"""M8 batch fulfillment tests: deadline-kit arbitration, live-remainder verification,
idempotent retry without double deduction, immutable post-halt receipts, and concurrency.

These tests exercise the public engine/CLI/HTTP surfaces and the transaction seam used to
simulate a warehouse halt/reduction landing between recall planning and issuance.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from auto_body_part_recall.api_gateway import start_http_server
from auto_body_part_recall.batch_fulfillment import IdempotencyKeyConflictError
from auto_body_part_recall.batch_fulfillment.models import ArbitrationTier
from auto_body_part_recall.main_cli import run_cli
from auto_body_part_recall.recall_engine import AutoBodyPartRecallEngine

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEED_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"
SCENARIO_KEY = "BF-SCENARIO-20261204-CONTENTION-01"
FIXED_NOW = "2026-12-04T00:30:00Z"


def _http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"} if raw is not None else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=raw, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _single_order(claim_id: str, oem: str, *, qty: int = 1, independent: bool = True, urgency: str = "EXPRESS_48H") -> dict[str, Any]:
    return {
        "claim_id": claim_id,
        "vin": "LNBSCU3H9RT104821",
        "platform_code": "EV-P1-SEDAN",
        "region_code": "EAST_CN",
        "urgency_tier": urgency,
        "cutoff_utc": "2026-12-01T00:00:00Z",
        "dispatcher_id": "DSP-TEST",
        "work_start_deadline_utc": "2026-12-04T10:00:00Z",
        "delivery_deadline_utc": "2026-12-06T18:00:00Z",
        "damage_lines": [
            {
                "line_id": "LN-01",
                "oem_part_no": oem,
                "part_text": oem,
                "panel_side": "FRONT_LEFT",
                "paint_code": "UNPAINTED",
                "damage_level": "REPLACE",
                "qty": qty,
                "inspector_rank": 3,
                "independent_start": independent,
                "updated_utc": "2026-12-03T20:00:00Z",
            }
        ],
    }


class BatchFulfillmentScenarioTest(unittest.TestCase):
    """The headline narrative: unique batch arbitration between an independent part and a kit."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self._tmp.name) / "runtime"
        self.db_path = self.runtime_dir / "m8.db"
        self.engine = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR,
            seed_dir=SEED_DIR,
            runtime_dir=self.runtime_dir,
            db_path=self.db_path,
        )
        self.scenario = json.loads((SEED_DIR / "batch_fulfill_orders.json").read_text(encoding="utf-8"))
        self.setup = json.loads((SEED_DIR / "batch_fulfill_stock_setup.json").read_text(encoding="utf-8"))
        setup_ver, _ = self.engine.stock_service.current_snapshot_meta()
        self.setup_result = self.engine.sync_warehouse_stock(expected_snapshot_version=setup_ver, updates=self.setup)
        self.receipt = self.engine.fulfill_batch_orders(self.scenario)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_scenario_arbitrates_unique_batch_to_tight_delivery_kit_with_basis(self) -> None:
        """BETA's complete kit gets the last HL unit; independent ALPHA loses with an explained reason."""
        receipt = self.receipt
        self.assertEqual(receipt["status_code"], "PARTIALLY_ISSUED")
        self.assertEqual(receipt["order_count"], 3)
        self.assertEqual(receipt["allocation_count"], 2)
        self.assertEqual(receipt["allocated_qty_total"], 2)

        orders_by_claim = {order["claim_id"]: order for order in receipt["orders"]}
        alpha = orders_by_claim["CLM-BF-ALPHA-01"]
        beta = orders_by_claim["CLM-BF-BETA-02"]
        gamma = orders_by_claim["CLM-BF-GAMMA-03"]

        self.assertEqual(alpha["status_code"], "UNFULFILLED")
        self.assertEqual(alpha["kit_complete"], False)
        alpha_demand = alpha["demands"][0]
        self.assertEqual(alpha_demand["oem_part_no"], "EVB-1012-HL-L1")
        self.assertEqual(alpha_demand["status_code"], "UNFULFILLED")
        self.assertEqual(alpha_demand["reason_code"], "SCARCE_BATCH_ALLOCATED_TO_HIGHER_PRIORITY")

        self.assertEqual(beta["status_code"], "ISSUED")
        self.assertEqual(beta["kit_complete"], True)
        self.assertEqual(len(beta["demands"]), 2)
        self.assertTrue(beta["recall_receipt_id"].startswith("AUD-"))

        gamma_demand = gamma["demands"][0]
        self.assertEqual(gamma["status_code"], "UNFULFILLED")
        self.assertEqual(gamma_demand["reason_code"], "NO_SHIPPABLE_STOCK_AFTER_LIVE_VERIFY")
        self.assertIn("WAREHOUSE_SHIPMENT_HALTED", gamma_demand["detail"])

        # The unique HL batch (real remainder 1) was deducted exactly once to BETA.
        hl_allocs = [a for a in receipt["allocations"] if a["lot_code"] == "LOT-2026Q3-HL12"]
        self.assertEqual(len(hl_allocs), 1)
        hl_alloc = hl_allocs[0]
        self.assertEqual(hl_alloc["claim_id"], "CLM-BF-BETA-02")
        self.assertEqual(hl_alloc["allocated_oem_part_no"], "EVB-1012-HL-L1")
        self.assertEqual(hl_alloc["qty_allocated"], 1)
        self.assertEqual(hl_alloc["stock_qty_before_deduction"], 1)
        self.assertEqual(hl_alloc["stock_qty_after_deduction"], 0)
        self.assertEqual(hl_alloc["allocation_kind"], "EXACT_RANKED_LOT")
        self.assertIsNotNone(hl_alloc["recall_rank_position"])
        self.assertIn("M6", hl_alloc["decision_basis"])

        fn_alloc = next(a for a in receipt["allocations"] if a["allocated_oem_part_no"] == "EVB-1020-FN-L1")
        self.assertEqual(fn_alloc["stock_qty_before_deduction"], 11)
        self.assertEqual(fn_alloc["stock_qty_after_deduction"], 10)
        self.assertEqual(fn_alloc["eta_utc"], "2026-12-04T07:30:00Z")

        # Contention record carries winner/loser and the deadline-based resolution basis.
        self.assertEqual(len(receipt["contentions"]), 1)
        contention = receipt["contentions"][0]
        self.assertEqual(contention["lot_code"], "LOT-2026Q3-HL12")
        self.assertEqual(contention["live_remaining_qty"], 1)
        self.assertEqual(contention["total_demand_qty"], 2)
        self.assertEqual(contention["winner_claim_ids"], ["CLM-BF-BETA-02"])
        self.assertIn("CLM-BF-ALPHA-01:LN-01:EVB-1012-HL-L1", contention["loser_demand_keys"])
        self.assertEqual(contention["resolution_code"], "KIT_ON_TIME_COMPLETION_DELIVERY_DEADLINE_PRIORITY")
        self.assertIn("2026-12-05T14:00:00Z", contention["resolution_basis"])
        self.assertIn("开工", contention["resolution_basis"])
        self.assertIn("交车", contention["resolution_basis"])

        # Arbitration trace is ordered with the protected kit demand first and states tiers/reasons.
        trace = receipt["arbitration_trace"]
        self.assertEqual(trace[0]["claim_id"], "CLM-BF-BETA-02")
        self.assertEqual(trace[0]["demanded_oem_part_no"], "EVB-1012-HL-L1")
        self.assertEqual(trace[0]["arbitration_tier"], ArbitrationTier.SCARCE_KIT_PROTECTED.value)
        self.assertEqual(trace[0]["outcome_status"], "FULFILLED")
        alpha_trace = next(t for t in trace if t["claim_id"] == "CLM-BF-ALPHA-01")
        self.assertEqual(alpha_trace["outcome_status"], "UNFULFILLED")
        self.assertTrue(alpha_trace["independent_start"])

        # Batch-level basis explicitly explains the rule and the verification principle.
        basis_text = "\n".join(receipt["decision_basis"])
        self.assertIn("开工时限", basis_text)
        self.assertIn("交车时限", basis_text)
        self.assertIn("BEGIN IMMEDIATE", basis_text)
        self.assertIn("实余", basis_text)

        # Immutable stock summary captured the issuance moment (HL=1->0, HD halted at qty 5).
        summary_by_lot = {item["lot_code"]: item for item in receipt["lot_stock_summary"]}
        hl_summary = summary_by_lot["LOT-2026Q3-HL12"]
        self.assertEqual(hl_summary["qty_at_verification"], 1)
        self.assertEqual(hl_summary["batch_allocated_qty"], 1)
        self.assertEqual(hl_summary["qty_after_batch_deduction"], 0)
        hd_summary = summary_by_lot["LOT-2026Q3-HD03"]
        self.assertEqual(hd_summary["stock_status_at_issue"], "HALTED")
        self.assertEqual(hd_summary["batch_allocated_qty"], 0)

        # Live stock reflects the deduction.
        hl_row = self.engine._lot_row("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12")
        self.assertEqual(int(hl_row["available_qty"]), 0)
        self.assertEqual(hl_row["stock_status"], "DEPLETED")
        self.assertEqual(receipt["version_pins"]["stock_snapshot_version_before"], 2)
        self.assertEqual(receipt["version_pins"]["stock_snapshot_version_after"], 3)

    def test_retry_same_key_returns_original_receipt_and_does_not_deduct_again(self) -> None:
        """Gateway timeout replay: identical FR id, replay flag, stock untouched on retry."""
        first_id = self.receipt["fulfillment_receipt_id"]
        hl_before = self.engine._lot_available_qty("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12")

        retry = self.engine.fulfill_batch_orders(self.scenario)
        self.assertEqual(retry["fulfillment_receipt_id"], first_id)
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(
            self.engine._lot_available_qty("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12"),
            hl_before,
        )

        # Exactly one persisted receipt carries the scenario key; allocation rows live inside its payload.
        rows = self.engine.repo.fetch_all(
            "SELECT COUNT(*) AS cnt FROM fulfillment_receipts WHERE idempotency_key = ?",
            (SCENARIO_KEY,),
        )
        self.assertEqual(int(rows[0]["cnt"]), 1)
        listed = self.engine.list_fulfillment_receipts(claim_id="CLM-BF-BETA-02")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["fulfillment_receipt_id"], first_id)

        fetched = self.engine.get_fulfillment_receipt(idempotency_key=SCENARIO_KEY)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["fulfillment_receipt_id"], first_id)
        self.assertIsNone(self.engine.get_fulfillment_receipt(receipt_id="FR-DOES-NOT-EXIST"))

    def test_same_key_different_payload_is_conflict(self) -> None:
        changed = json.loads(json.dumps(self.scenario))
        changed["orders"][0]["damage_lines"][0]["qty"] = 3
        with self.assertRaises(IdempotencyKeyConflictError):
            self.engine.fulfill_batch_orders(changed)

    def test_original_receipt_unchanged_after_batch_later_halted_and_engine_restart(self) -> None:
        """A later warehouse halt of the issued batch never rewrites the original receipt snapshot."""
        fr_id = self.receipt["fulfillment_receipt_id"]
        halt_ver = self.receipt["version_pins"]["stock_snapshot_version_after"]
        self.engine.sync_warehouse_stock(
            expected_snapshot_version=halt_ver,
            updates=[
                {
                    "warehouse_id": "WH-SH-01",
                    "oem_part_no": "EVB-1012-HL-L1",
                    "lot_code": "LOT-2026Q3-HL12",
                    "region_code": "EAST_CN",
                    "available_qty": 0,
                    "stock_status": "HALTED",
                    "lead_time_hours": 6,
                }
            ],
        )
        live = self.engine._lot_row("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12")
        self.assertEqual(live["stock_status"], "HALTED")

        # Reopen the engine against the same WAL database (restart recovery).
        restarted = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR,
            seed_dir=SEED_DIR,
            runtime_dir=self.runtime_dir,
            db_path=self.db_path,
        )
        original = restarted.get_fulfillment_receipt(receipt_id=fr_id)
        self.assertIsNotNone(original)
        self.assertEqual(original["fulfillment_receipt_id"], fr_id)
        hl_alloc = next(a for a in original["allocations"] if a["lot_code"] == "LOT-2026Q3-HL12")
        self.assertEqual(hl_alloc["claim_id"], "CLM-BF-BETA-02")
        self.assertEqual(hl_alloc["qty_allocated"], 1)
        self.assertEqual(hl_alloc["stock_qty_before_deduction"], 1)
        self.assertEqual(hl_alloc["stock_qty_after_deduction"], 0)
        hl_summary = next(s for s in original["lot_stock_summary"] if s["lot_code"] == "LOT-2026Q3-HL12")
        self.assertEqual(hl_summary["stock_status_at_issue"], "ACTIVE")
        self.assertEqual(hl_summary["qty_at_verification"], 1)
        self.assertEqual(hl_summary["batch_allocated_qty"], 1)

        # A fresh batch after the halt cannot ship the halted lot.
        later = restarted.fulfill_batch_orders(
            {"idempotency_key": "BF-AFTER-HALT-1", "issued_utc": FIXED_NOW, "orders": [self.scenario["orders"][0]]}
        )
        self.assertEqual(later["status_code"], "NOT_ISSUED")
        self.assertEqual(later["allocation_count"], 0)
        self.assertEqual(later["orders"][0]["status_code"], "UNFULFILLED")


class LiveVerificationRaceTest(unittest.TestCase):
    """Deterministic seam tests: stock changes between recall planning and issuance are honored."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self._tmp.name) / "runtime"
        self.db_path = self.runtime_dir / "race.db"
        self.engine = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR, seed_dir=SEED_DIR, runtime_dir=self.runtime_dir, db_path=self.db_path
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reduced_real_remainder_is_what_gets_allocated(self) -> None:
        order = _single_order("CLM-RACE-REDUCE", "EVB-1012-HL-L1")
        plans = self.engine.build_dispatch_plans([order], top_k=50)
        # Concurrent warehouse report cuts the unique HL batch from 7 to 1 after planning.
        self.engine.sync_warehouse_stock(
            expected_snapshot_version=1,
            updates=[
                {
                    "warehouse_id": "WH-SH-01", "oem_part_no": "EVB-1012-HL-L1",
                    "lot_code": "LOT-2026Q3-HL12", "region_code": "EAST_CN",
                    "available_qty": 1, "stock_status": "ACTIVE", "lead_time_hours": 6,
                }
            ],
        )
        receipt = self.engine.fulfillment_service.fulfill_batch(
            {"orders": [order], "idempotency_key": "K-REDUCE", "issued_utc": FIXED_NOW},
            now_utc=FIXED_NOW,
            plans=plans,
        )
        self.assertEqual(receipt["status_code"], "ISSUED")
        alloc = receipt["allocations"][0]
        self.assertEqual(alloc["qty_allocated"], 1)
        self.assertEqual(alloc["lot_qty_at_verification"], 1)
        self.assertEqual(alloc["stock_qty_before_deduction"], 1)
        self.assertEqual(alloc["stock_qty_after_deduction"], 0)
        row = self.engine._lot_row("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12")
        self.assertEqual(int(row["available_qty"]), 0)

    def test_concurrent_halt_between_plan_and_issue_blocks_deduction(self) -> None:
        order = _single_order("CLM-RACE-HALT", "EVB-1022-HD-01")
        plans = self.engine.build_dispatch_plans([order], top_k=50)
        self.engine.sync_warehouse_stock(
            expected_snapshot_version=1,
            updates=[
                {
                    "warehouse_id": "WH-NJ-03", "oem_part_no": "EVB-1022-HD-01",
                    "lot_code": "LOT-2026Q3-HD03", "region_code": "EAST_CN",
                    "available_qty": 5, "stock_status": "HALTED", "lead_time_hours": 14,
                }
            ],
        )
        receipt = self.engine.fulfillment_service.fulfill_batch(
            {"orders": [order], "idempotency_key": "K-HALT", "issued_utc": FIXED_NOW},
            now_utc=FIXED_NOW,
            plans=plans,
        )
        self.assertEqual(receipt["status_code"], "NOT_ISSUED")
        self.assertEqual(receipt["allocations"], [])
        demand_trace = receipt["arbitration_trace"][0]
        self.assertEqual(demand_trace["outcome_reason_code"], "NO_SHIPPABLE_STOCK_AFTER_LIVE_VERIFY")
        self.assertIn("WAREHOUSE_SHIPMENT_HALTED", demand_trace["outcome_detail"])
        row = self.engine._lot_row("WH-NJ-03", "EVB-1022-HD-01", "LOT-2026Q3-HD03")
        self.assertEqual(row["stock_status"], "HALTED")
        self.assertEqual(int(row["available_qty"]), 5)  # nothing deducted from a halted lot


class ConcurrencyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self._tmp.name) / "runtime"
        self.db_path = self.runtime_dir / "conc.db"
        self.engine = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR, seed_dir=SEED_DIR, runtime_dir=self.runtime_dir, db_path=self.db_path
        )
        # Scarce unique-ish batch: reinforced radar bracket RBR9 with only 3 real units.
        self.engine.sync_warehouse_stock(
            expected_snapshot_version=1,
            updates=[
                {
                    "warehouse_id": "WH-HZ-02", "oem_part_no": "EVB-1015-RB-01R",
                    "lot_code": "LOT-2026Q3-RBR9", "region_code": "EAST_CN",
                    "available_qty": 3, "stock_status": "ACTIVE", "lead_time_hours": 9,
                }
            ],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_eight_concurrent_batches_never_oversell_scarce_lot(self) -> None:
        outcomes: list[dict[str, Any]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(8)

        def worker(index: int) -> None:
            try:
                barrier.wait(timeout=10)
                order = _single_order(f"CLM-CONC-{index:02d}", "EVB-1015-RB-01R")
                receipt = self.engine.fulfill_batch_orders(
                    {"orders": [order], "idempotency_key": f"CONC-KEY-{index}", "issued_utc": FIXED_NOW}
                )
                outcomes.append(receipt)
            except BaseException as exc:  # noqa: BLE001 - collect any thread failure
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 8)
        allocated = sum(a["qty_allocated"] for r in outcomes for a in r["allocations"] if a["lot_code"] == "LOT-2026Q3-RBR9")
        self.assertEqual(allocated, 3)  # only the 3 real units could ever leave
        issued = [r for r in outcomes if r["status_code"] == "ISSUED"]
        self.assertEqual(len(issued), 3)
        row = self.engine._lot_row("WH-HZ-02", "EVB-1015-RB-01R", "LOT-2026Q3-RBR9")
        self.assertEqual(int(row["available_qty"]), 0)
        self.assertEqual(row["stock_status"], "DEPLETED")
        receipt_ids = [r["fulfillment_receipt_id"] for r in outcomes]
        self.assertEqual(len(set(receipt_ids)), 8)

    def test_concurrent_same_key_retry_deducts_once(self) -> None:
        order = _single_order("CLM-CONC-RETRY", "EVB-2018-DR-FL")
        request = {"orders": [order], "idempotency_key": "CONC-SAME-KEY", "issued_utc": FIXED_NOW}
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def worker() -> None:
            try:
                barrier.wait(timeout=10)
                results.append(self.engine.fulfill_batch_orders(dict(request)))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["fulfillment_receipt_id"], results[1]["fulfillment_receipt_id"])
        rows = self.engine.repo.fetch_all(
            "SELECT COUNT(*) AS cnt FROM fulfillment_receipts WHERE idempotency_key = ?",
            ("CONC-SAME-KEY",),
        )
        self.assertEqual(int(rows[0]["cnt"]), 1)
        row = self.engine._lot_row("WH-GZ-01", "EVB-2018-DR-FL", "LOT-2026Q3-DR21")
        # Seed qty 6; exactly one unit deducted despite two concurrent gateway retries.
        self.assertEqual(int(row["available_qty"]), 5)


class ReplacementAndInterchangeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self._tmp.name) / "runtime"
        self.db_path = self.runtime_dir / "sub.db"
        self.engine = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR, seed_dir=SEED_DIR, runtime_dir=self.runtime_dir, db_path=self.db_path
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_blacklisted_only_lot_falls_back_to_recall_replacement(self) -> None:
        """Block the last exact FB-01 lot FB91 (FB88 already blacklisted) -> issue FB-01R ranked replacement."""
        self.engine.publish_recall_blacklist(
            [
                {
                    "bulletin_id": "BUL-2026-099",
                    "oem_part_no": "EVB-1010-FB-01",
                    "lot_code": "LOT-2026Q3-FB91",
                    "defect_reason": "在线核验新增：前杠批次雷达孔位偏差",
                    "replacement_part_no": "EVB-1010-FB-01R",
                }
            ]
        )
        order = _single_order("CLM-SUB-01", "EVB-1010-FB-01")
        receipt = self.engine.fulfill_batch_orders(
            {"orders": [order], "idempotency_key": "K-SUB", "issued_utc": FIXED_NOW}
        )
        self.assertEqual(receipt["status_code"], "ISSUED")
        alloc = receipt["allocations"][0]
        self.assertEqual(alloc["demanded_oem_part_no"], "EVB-1010-FB-01")
        self.assertEqual(alloc["allocated_oem_part_no"], "EVB-1010-FB-01R")
        self.assertTrue(alloc["substitution"])
        self.assertEqual(alloc["allocation_kind"], "RECALL_REPLACEMENT")
        self.assertEqual(alloc["warehouse_id"], "WH-SH-01")
        self.assertEqual(alloc["lot_code"], "LOT-2026Q3-FBR2")

    def test_halted_demand_uses_verified_bidirectional_interchange_partner(self) -> None:
        """With HD lot halted and a registered INTERCHANGE edge to stocked FB-01R, issue via M4 interchange."""
        self.engine.sync_warehouse_stock(
            expected_snapshot_version=1,
            updates=[
                {
                    "warehouse_id": "WH-NJ-03", "oem_part_no": "EVB-1022-HD-01",
                    "lot_code": "LOT-2026Q3-HD03", "region_code": "EAST_CN",
                    "available_qty": 5, "stock_status": "HALTED", "lead_time_hours": 14,
                }
            ],
        )
        self.engine.stock_service.register_interchange_link(
            source_part="EVB-1022-HD-01",
            target_part="EVB-1010-FB-01R",
            link_type="INTERCHANGE",
            bidirectional=True,
        )
        order = _single_order("CLM-IC-01", "EVB-1022-HD-01")
        receipt = self.engine.fulfill_batch_orders(
            {"orders": [order], "idempotency_key": "K-IC", "issued_utc": FIXED_NOW}
        )
        self.assertEqual(receipt["status_code"], "ISSUED")
        alloc = receipt["allocations"][0]
        self.assertEqual(alloc["allocated_oem_part_no"], "EVB-1010-FB-01R")
        self.assertEqual(alloc["allocation_kind"], "INTERCHANGE_FALLBACK")
        self.assertIn("INTERCHANGE", alloc["decision_basis"])


class FulfillmentHttpAndCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self._tmp.name) / "runtime"
        self.db_path = self.runtime_dir / "http_cli.db"
        self.engine = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR, seed_dir=SEED_DIR, runtime_dir=self.runtime_dir, db_path=self.db_path
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_fulfill_endpoints_retry_lookup_and_error_codes(self) -> None:
        server = start_http_server(self.engine, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            order = _single_order("CLM-HTTP-M8", "EVB-2018-DR-FL")
            body = {"orders": [order], "issued_utc": FIXED_NOW}
            st, first = _http_json(
                f"{base}/api/v1/fulfill/batch", method="POST", body=body, headers={"Idempotency-Key": "HTTP-M8-KEY"}
            )
            self.assertEqual(st, 200, msg=first)
            self.assertEqual(first["status_code"], "ISSUED")
            fr_id = first["fulfillment_receipt_id"]

            st2, retry = _http_json(
                f"{base}/api/v1/fulfill/batch", method="POST", body=body, headers={"Idempotency-Key": "HTTP-M8-KEY"}
            )
            self.assertEqual(st2, 200)
            self.assertEqual(retry["fulfillment_receipt_id"], fr_id)
            self.assertTrue(retry["idempotent_replay"])

            st3, found = _http_json(f"{base}/api/v1/fulfill/receipts?idempotency_key=HTTP-M8-KEY")
            self.assertEqual(st3, 200)
            self.assertEqual(found["fulfillment_receipt_id"], fr_id)

            st4, found4 = _http_json(f"{base}/api/v1/fulfill/receipts?receipt_id={fr_id}")
            self.assertEqual(st4, 200)
            self.assertEqual(found4["idempotency_key"], "HTTP-M8-KEY")

            st5, missing = _http_json(f"{base}/api/v1/fulfill/receipts?receipt_id=FR-NOPE")
            self.assertEqual(st5, 404)
            self.assertEqual(missing["error"], "FULFILLMENT_RECEIPT_NOT_FOUND")

            changed = json.loads(json.dumps(body))
            changed["orders"][0]["damage_lines"][0]["qty"] = 4
            st6, conflict = _http_json(
                f"{base}/api/v1/fulfill/batch", method="POST", body=changed, headers={"Idempotency-Key": "HTTP-M8-KEY"}
            )
            self.assertEqual(st6, 409)
            self.assertEqual(conflict["error"], "IDEMPOTENCY_KEY_CONFLICT")

            st7, bad = _http_json(f"{base}/api/v1/fulfill/batch", method="POST", body={"orders": []})
            self.assertEqual(st7, 400)
            self.assertEqual(bad["error"], "INVALID_REQUEST")

            st_routes, routes = _http_json(f"{base}/routes")
            self.assertEqual(st_routes, 200)
            paths = {route["path"] for route in routes["routes"]}
            self.assertIn("/api/v1/fulfill/batch", paths)
            self.assertIn("/api/v1/fulfill/receipts", paths)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_fulfill_batch_retry_and_fulfill_drill(self) -> None:
        common = [
            "--config-dir", str(CONFIG_DIR),
            "--seed-dir", str(SEED_DIR),
            "--runtime-dir", str(self.runtime_dir),
            "--db-path", str(self.db_path),
        ]
        buf_first = io.StringIO()
        with redirect_stdout(buf_first):
            code_first = run_cli(
                common
                + [
                    "fulfill-batch",
                    "--input-file", str(SEED_DIR / "batch_fulfill_orders.json"),
                    "--stock-setup-file", str(SEED_DIR / "batch_fulfill_stock_setup.json"),
                ]
            )
        self.assertEqual(code_first, 0)
        first = json.loads(buf_first.getvalue())
        self.assertEqual(first["status_code"], "PARTIALLY_ISSUED")
        self.assertEqual(first["contentions"][0]["winner_claim_ids"], ["CLM-BF-BETA-02"])
        fr_id = first["fulfillment_receipt_id"]

        buf_retry = io.StringIO()
        with redirect_stdout(buf_retry):
            code_retry = run_cli(
                common + ["fulfill-batch", "--input-file", str(SEED_DIR / "batch_fulfill_orders.json")]
            )
        self.assertEqual(code_retry, 0)
        retry = json.loads(buf_retry.getvalue())
        self.assertEqual(retry["fulfillment_receipt_id"], fr_id)
        self.assertTrue(retry["idempotent_replay"])

        buf_get = io.StringIO()
        with redirect_stdout(buf_get):
            code_get = run_cli(common + ["fulfill-receipt", "--receipt-id", fr_id])
        self.assertEqual(code_get, 0)
        fetched = json.loads(buf_get.getvalue())
        self.assertEqual(fetched["fulfillment_receipt_id"], fr_id)

        buf_drill = io.StringIO()
        with redirect_stdout(buf_drill):
            code_drill = run_cli(common + ["fulfill-drill"])
        self.assertEqual(code_drill, 0)
        drill = json.loads(buf_drill.getvalue())
        self.assertTrue(drill["gateway_retry"]["same_receipt_returned"])
        self.assertTrue(drill["gateway_retry"]["deduction_not_repeated"])
        self.assertTrue(drill["later_batch_halt"]["original_receipt_id_unchanged"])
        self.assertTrue(drill["later_batch_halt"]["original_hl_allocation_preserved"])
        self.assertTrue(drill["later_batch_halt"]["original_stock_summary_preserved"])
        self.assertEqual(drill["new_batch_after_halt"]["status_code"], "NOT_ISSUED")


if __name__ == "__main__":
    unittest.main()
