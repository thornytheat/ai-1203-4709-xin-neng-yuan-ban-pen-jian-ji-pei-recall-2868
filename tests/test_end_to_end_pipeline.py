"""End-to-end tests covering full 7-module dispatch, HTTP API, CLI, and all 8 TRAP guarantees."""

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
from auto_body_part_recall.health_probe import verify_engine_readiness
from auto_body_part_recall.main_cli import run_cli
from auto_body_part_recall.recall_engine import AutoBodyPartRecallEngine

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SEED_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


def _http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if raw is not None else {}
    req = urllib.request.Request(url, data=raw, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self._tmp.name) / "runtime"
        self.db_path = self.runtime_dir / "e2e.db"
        self.engine = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR,
            seed_dir=SEED_DIR,
            runtime_dir=self.runtime_dir,
            db_path=self.db_path,
        )
        self.normal_claims = json.loads((SEED_DIR / "normal_claim_orders.json").read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_e2e_readiness_and_defective_lot_blocked_in_urgent_dispatch(self) -> None:
        """Full dispatch blocks defective bumper/radar lots while returning clean lots & verified replacements."""
        ready, issues = verify_engine_readiness(self.engine)
        self.assertTrue(ready, msg=str(issues))

        receipt = self.engine.dispatch_claim(self.normal_claims[0])
        self.assertEqual(receipt["status_code"], "OK")
        self.assertGreater(receipt["recommended_count"], 0)
        self.assertGreater(receipt["blocked_count"], 0)
        selected_lots = {(item["oem_part_no"], item["selected_lot_code"]) for item in receipt["recommended_items"]}
        self.assertNotIn(("EVB-1010-FB-01", "LOT-2026Q2-FB88"), selected_lots)
        self.assertNotIn(("EVB-1015-RB-01", "LOT-2026Q2-RB44"), selected_lots)

    def test_e2e_trap53_batch_dispatch_matches_single_dispatch_scores(self) -> None:
        """TRAP-53: End-to-end batch dispatch produces identical ranked OEMs and final scores as single dispatch."""
        batch_out = self.engine.dispatch_batch(self.normal_claims)
        self.assertEqual(len(batch_out), len(self.normal_claims))
        for claim, batch_receipt in zip(self.normal_claims, batch_out):
            single_receipt = self.engine.dispatch_claim(claim)
            self.assertEqual(
                [item["oem_part_no"] for item in single_receipt["recommended_items"]],
                [item["oem_part_no"] for item in batch_receipt["recommended_items"]],
            )
            for s_item, b_item in zip(single_receipt["recommended_items"], batch_receipt["recommended_items"]):
                self.assertAlmostEqual(s_item["final_dispatch_score"], b_item["final_dispatch_score"], places=6)

    def test_e2e_recall_blacklist_upgrade_invalidates_cache_and_persists_new_version_in_audit(self) -> None:
        """TRAP-54: Publishing blacklist v2 invalidates blocker cache and pins blacklist_version=2 on subsequent receipts."""
        r1 = self.engine.dispatch_claim(self.normal_claims[0])
        self.assertEqual(r1["version_pins"]["blacklist_version"], 1)

        pub = self.engine.publish_recall_blacklist(
            [
                {
                    "bulletin_id": "BUL-2026-088",
                    "oem_part_no": "EVB-1012-HL-L1",
                    "lot_code": "LOT-2026Q3-HL12",
                    "defect_reason": "远光模组散热异常",
                    "replacement_part_no": "",
                }
            ]
        )
        self.assertEqual(pub["blacklist_version"], 2)
        self.assertFalse(pub["blocker_cache"]["cache_hit"])

        r2 = self.engine.dispatch_claim(self.normal_claims[0])
        self.assertEqual(r2["version_pins"]["blacklist_version"], 2)
        blocked_oems = {evt["oem_part_no"] for evt in r2["blocked_events"]}
        self.assertIn("EVB-1012-HL-L1", blocked_oems)

    def test_e2e_http_api_routes_conflict_409_and_cycle_422(self) -> None:
        """HTTP gateway serves /healthz, /routes, /api/v1/dispatch, 409 stale stock (TRAP-26), and 422 cycle (TRAP-54)."""
        server = start_http_server(self.engine, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            st_h, health = _http_json(f"{base}/healthz")
            self.assertEqual(st_h, 200)
            self.assertEqual(health["journal_mode"], "wal")

            st_d, dispatched = _http_json(f"{base}/api/v1/dispatch", method="POST", body=self.normal_claims[1])
            self.assertEqual(st_d, 200)
            self.assertEqual(dispatched["status_code"], "OK")

            st_409, conflict_err = _http_json(
                f"{base}/api/v1/stock/sync",
                method="POST",
                body={"expected_snapshot_version": 0, "updates": []},
            )
            self.assertEqual(st_409, 409)
            self.assertEqual(conflict_err["error"], "STALE_STOCK_REVISION")

            dirty = json.loads((SEED_DIR / "dirty_claim_cases.json").read_text(encoding="utf-8"))
            st_422, cycle_err = _http_json(
                f"{base}/api/v1/recall-lots/publish",
                method="POST",
                body={"blocked_lots": dirty["cyclic_replacement_probe"]},
            )
            self.assertEqual(st_422, 422)
            self.assertEqual(cycle_err["error"], "REPLACEMENT_GRAPH_CYCLE")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_e2e_cli_dirty_drill_and_audit_trail_export(self) -> None:
        """CLI drill-dirty and audit-trail --export-archive succeed and persist WAL receipts."""
        buf_drill = io.StringIO()
        with redirect_stdout(buf_drill):
            code_drill = run_cli(
                [
                    "--config-dir", str(CONFIG_DIR),
                    "--seed-dir", str(SEED_DIR),
                    "--runtime-dir", str(self.runtime_dir),
                    "--db-path", str(self.db_path),
                    "drill-dirty",
                ]
            )
        self.assertEqual(code_drill, 0)
        drill_out = json.loads(buf_drill.getvalue())
        self.assertEqual(drill_out["conflict_attribution_drill"]["conflict_count"], 1)
        self.assertEqual(drill_out["empty_hit_drill"]["status_code"], "NO_CANDIDATE_HIT")
        self.assertTrue(drill_out["bidirectional_link_drill"]["detected_asymmetric"])
        self.assertTrue(drill_out["bidirectional_link_drill"]["consistent_after_repair"])
        self.assertTrue(drill_out["optimistic_lock_drill"]["stale_write_rejected"])
        self.assertTrue(drill_out["replacement_cycle_drill"]["cycle_rejected"])

        buf_audit = io.StringIO()
        with redirect_stdout(buf_audit):
            code_audit = run_cli(
                [
                    "--config-dir", str(CONFIG_DIR),
                    "--seed-dir", str(SEED_DIR),
                    "--runtime-dir", str(self.runtime_dir),
                    "--db-path", str(self.db_path),
                    "audit-trail",
                    "--export-archive",
                ]
            )
        self.assertEqual(code_audit, 0)
        audit_out = json.loads(buf_audit.getvalue())
        self.assertGreaterEqual(audit_out["archive"]["receipt_count"], 2)

    def test_e2e_restart_engine_reloads_audit_and_stock_state_from_wal(self) -> None:
        """Fresh AutoBodyPartRecallEngine instance sees previously committed stock and audit receipts."""
        self.engine.sync_warehouse_stock(
            expected_snapshot_version=1,
            updates=[
                {
                    "warehouse_id": "WH-GZ-01",
                    "oem_part_no": "EVB-2018-DR-FL",
                    "lot_code": "LOT-2026Q3-DR21",
                    "region_code": "SOUTH_CN",
                    "available_qty": 25,
                    "stock_status": "ACTIVE",
                    "lead_time_hours": 6,
                }
            ],
        )
        written = self.engine.dispatch_claim(self.normal_claims[1])

        restarted = AutoBodyPartRecallEngine.from_paths(
            config_dir=CONFIG_DIR,
            seed_dir=SEED_DIR,
            runtime_dir=self.runtime_dir,
            db_path=self.db_path,
        )
        ver, _ = restarted.stock_service.current_snapshot_meta()
        self.assertEqual(ver, 2)
        reloaded_receipt = restarted.audit_service.get_receipt(written["receipt_id"])
        assert reloaded_receipt is not None
        self.assertEqual(reloaded_receipt["version_pins"]["stock_snapshot_version"], 2)


if __name__ == "__main__":
    unittest.main()
