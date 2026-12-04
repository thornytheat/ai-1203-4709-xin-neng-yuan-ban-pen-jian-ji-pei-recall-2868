"""Unit tests for M3 defect_cooccur_recall covering TRAP-42 leakage guard and TRAP-53 batch invariance."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from auto_body_part_recall.defect_cooccur_recall import (
    CooccurQuerySpec,
    DefectCooccurRecallEngine,
)
from auto_body_part_recall.vin_damage_parser import VinDamageParser

SEED_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "parts_and_stock_seed.json"


class TestDefectCooccurRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.seed_doc = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        self.engine = DefectCooccurRecallEngine(self.seed_doc["historical_claims"], lookback_days=180)
        self.parser = VinDamageParser()

    def test_trap42_future_claims_excluded_from_historical_snapshot(self) -> None:
        """TRAP-42: Historical records settled at or after cutoff_utc are excluded from co-occurrence counts."""
        snap = self.engine.fit_historical_snapshot("2026-12-01T00:00:00Z")
        self.assertEqual(snap.excluded_future_count, 1)
        self.assertNotIn(("EVB-1010-FB-01", "EVB-3014-TL-R1"), snap.pair_cooccur_freq)

    def test_trap42_mutating_future_records_does_not_alter_historical_features_or_scores(self) -> None:
        """TRAP-42: Injecting massive future claims after cutoff_utc produces bit-identical IDF and recall scores."""
        cutoff = "2026-12-01T00:00:00Z"
        query = CooccurQuerySpec(
            claim_id="CLM-LEAK-CHECK",
            platform_code="EV-P1-SEDAN",
            seed_parts=("EVB-1010-FB-01",),
            cutoff_utc=cutoff,
            top_k=10,
        )
        snap_before = self.engine.fit_historical_snapshot(cutoff)
        scores_before = self.engine.score_batch([query])[0]

        for future_idx in range(15):
            self.engine.add_historical_sample(
                {
                    "hist_claim_id": f"HCL-FUTURE-INJECT-{future_idx}",
                    "platform_code": "EV-P1-SEDAN",
                    "settled_utc": "2026-12-05T12:00:00Z",
                    "parts": ["EVB-1010-FB-01", "EVB-3014-TL-R1", "EVB-2025-MR-L1"],
                }
            )

        snap_after = self.engine.fit_historical_snapshot(cutoff)
        scores_after = self.engine.score_batch([query])[0]
        self.assertEqual(snap_before.part_idf, snap_after.part_idf)
        self.assertEqual(snap_before.pair_cooccur_freq, snap_after.pair_cooccur_freq)
        self.assertEqual(
            [(c.oem_part_no, c.raw_score) for c in scores_before],
            [(c.oem_part_no, c.raw_score) for c in scores_after],
        )

    def test_trap53_batch1_equals_mixed_length_batch8_inference(self) -> None:
        """TRAP-53: Single-item scoring matches mixed-length padded batch=8 scoring within <1e-6."""
        cutoff = "2026-12-01T00:00:00Z"
        batch_queries = [
            CooccurQuerySpec("Q1", "EV-P1-SEDAN", ("EVB-1010-FB-01",), cutoff, 10),
            CooccurQuerySpec("Q2", "EV-P1-SEDAN", ("EVB-1010-FB-01", "EVB-1012-HL-L1", "EVB-1020-FN-L1", "EVB-1022-HD-01"), cutoff, 10),
            CooccurQuerySpec("Q3", "EV-P2-SUV", ("EVB-2018-DR-FL",), cutoff, 10),
            CooccurQuerySpec("Q4", "EV-P3-MPV", ("EVB-3010-TG-01",), cutoff, 10),
            CooccurQuerySpec("Q5", "EV-P1-SEDAN", ("EVB-1015-RB-01", "EVB-1010-FB-01"), cutoff, 10),
            CooccurQuerySpec("Q6", "EV-P2-SUV", ("EVB-2025-MR-L1", "EVB-2010-FB-02", "EVB-2018-DR-FL"), cutoff, 10),
            CooccurQuerySpec("Q7", "EV-P1-SEDAN", ("EVB-1012-HL-L1",), cutoff, 10),
            CooccurQuerySpec("Q8", "EV-P1-SEDAN", ("EVB-9999-UNKNOWN",), cutoff, 10),
        ]
        batch_outputs = self.engine.score_batch(batch_queries)
        self.assertEqual(len(batch_outputs), 8)

        for query, batch_res in zip(batch_queries, batch_outputs):
            single_res = self.engine.score_batch([query])[0]
            self.assertEqual([item.oem_part_no for item in single_res], [item.oem_part_no for item in batch_res])
            for single_item, batch_item in zip(single_res, batch_res):
                self.assertLess(abs(single_item.raw_score - batch_item.raw_score), 1e-6)

    def test_expired_claims_beyond_lookback_window_are_excluded(self) -> None:
        """Claims older than cutoff_utc - lookback_days are excluded from co-occurrence counts."""
        short_window = DefectCooccurRecallEngine(self.seed_doc["historical_claims"], lookback_days=30)
        snap = short_window.fit_historical_snapshot("2026-12-01T00:00:00Z")
        self.assertGreater(snap.excluded_expired_count, 0)
        self.assertEqual(snap.included_claim_count, 2)

    def test_recall_for_claim_returns_cooccurring_radar_bracket_for_bumper(self) -> None:
        """Front bumper damage recalls historically co-occurring radar bracket and fender."""
        bundle = self.parser.parse_claim(
            {
                "claim_id": "CLM-CO-01",
                "vin": "LNBSCU3H9RT104821",
                "cutoff_utc": "2026-12-01T00:00:00Z",
                "damage_lines": [
                    {"line_id": "LN-01", "oem_part_no": "EVB-1010-FB-01", "part_text": "前杠皮", "qty": 1}
                ],
            }
        )
        candidates, snap = self.engine.recall_for_claim(bundle)
        recalled_ids = [item.oem_part_no for item in candidates]
        self.assertIn("EVB-1015-RB-01", recalled_ids)
        self.assertEqual(snap.excluded_future_count, 1)

    def test_empty_seed_parts_returns_empty_tuple_safely(self) -> None:
        """Empty seed list returns empty candidate tuple without division or index errors."""
        spec = CooccurQuerySpec("Q-EMPTY", "EV-P1-SEDAN", (), "2026-12-01T00:00:00Z", 5)
        self.assertEqual(self.engine.score_batch([spec]), [()])


if __name__ == "__main__":
    unittest.main()
