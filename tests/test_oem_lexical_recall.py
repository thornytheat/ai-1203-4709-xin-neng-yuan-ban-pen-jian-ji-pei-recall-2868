"""Unit tests for M2 oem_lexical_recall covering BM25/fitment recall and TRAP-43 empty-positive safety."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from auto_body_part_recall.oem_lexical_recall import (
    OemLexicalRecallEngine,
    RecallStatus,
    evaluate_recall_bucket,
)
from auto_body_part_recall.vin_damage_parser import VinDamageParser

SEED_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "parts_and_stock_seed.json"


class TestOemLexicalRecall(unittest.TestCase):
    def setUp(self) -> None:
        seed_doc = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        self.engine = OemLexicalRecallEngine(seed_doc["catalog_parts"])
        self.parser = VinDamageParser()

    def test_exact_oem_and_alias_recall_ranks_target_first(self) -> None:
        """Exact OEM part code plus Chinese alias returns target part at rank 1."""
        bundle = self.parser.parse_claim(
            {
                "claim_id": "CLM-LEX-01",
                "vin": "LNBSCU3H9RT104821",
                "damage_lines": [
                    {
                        "line_id": "LN-01",
                        "oem_part_no": "EVB-1010-FB-01",
                        "part_text": "前杠皮 珍珠白",
                        "panel_side": "FRONT_CENTER",
                        "paint_code": "PEARL_WHITE",
                        "qty": 1,
                    }
                ],
            }
        )
        outcome = self.engine.recall_for_claim(bundle)
        self.assertEqual(outcome.status, RecallStatus.OK)
        self.assertEqual(outcome.lexical_hits[0].oem_part_no, "EVB-1010-FB-01")
        self.assertTrue(outcome.lexical_hits[0].exact_oem_hit)

    def test_platform_fitment_channel_restricts_to_matching_ev_platform(self) -> None:
        """Platform fitment channel returns only parts belonging to the VIN's EV platform."""
        bundle = self.parser.parse_claim(
            {
                "claim_id": "CLM-FIT-01",
                "vin": "LSGKE52H4ST209314",
                "damage_lines": [
                    {
                        "line_id": "LN-01",
                        "oem_part_no": "EVB-2018-DR-FL",
                        "part_text": "左前门壳",
                        "panel_side": "SIDE_LEFT",
                        "qty": 1,
                    }
                ],
            }
        )
        outcome = self.engine.recall_for_claim(bundle)
        self.assertGreater(len(outcome.fitment_hits), 0)
        for hit in outcome.fitment_hits:
            doc = self.engine.get_part(hit.oem_part_no)
            assert doc is not None
            self.assertEqual(doc.platform_code, "EV-P2-SUV")

    def test_trap43_zero_hit_query_returns_no_candidate_hit_safely(self) -> None:
        """TRAP-43: Unrelated query with zero matching parts returns NO_CANDIDATE_HIT without exception."""
        bundle = self.parser.parse_claim(
            {
                "claim_id": "CLM-ZERO-01",
                "vin": "LNBSCU3H9RT104821",
                "damage_lines": [
                    {
                        "line_id": "LN-01",
                        "oem_part_no": "ZZZ-9999-NONE",
                        "part_text": "拖拉机铸铁犁铧总成",
                        "panel_side": "UNKNOWN_ZONE",
                        "qty": 1,
                    }
                ],
            }
        )
        outcome = self.engine.recall_for_claim(bundle)
        self.assertEqual(outcome.status, RecallStatus.NO_CANDIDATE_HIT)
        self.assertEqual(outcome.lexical_hits, ())
        self.assertEqual(outcome.fitment_hits, ())

    def test_trap43_empty_claim_returns_empty_query_status(self) -> None:
        """TRAP-43: Claim with no valid lines returns EMPTY_QUERY flag instead of dividing by zero."""
        bundle = self.parser.parse_claim({"claim_id": "CLM-EMPTY", "vin": "LNBSCU3H9RT104821", "damage_lines": []})
        outcome = self.engine.recall_for_claim(bundle)
        self.assertEqual(outcome.status, RecallStatus.EMPTY_QUERY)
        self.assertTrue(outcome.empty_query_flag)

    def test_trap43_evaluator_handles_all_negative_bucket_without_zero_division(self) -> None:
        """TRAP-43: Evaluating queries with empty positive ground truth returns EMPTY_POSITIVE_SET and finite metrics."""
        metrics = evaluate_recall_bucket(
            ranked_predictions=[[("EVB-1010-FB-01", 8.5)], []],
            ground_truth_sets=[[], []],
        )
        self.assertEqual(metrics.status, RecallStatus.EMPTY_POSITIVE_SET)
        self.assertEqual(metrics.empty_positive_queries, 2)
        self.assertEqual(metrics.no_hit_queries, 1)
        self.assertEqual(metrics.macro_f1, 0.0)
        self.assertEqual(metrics.pr_auc, 0.0)

    def test_trap43_evaluator_reports_pr_auc_and_macro_micro_f1_on_mixed_bucket(self) -> None:
        """TRAP-43: Mixed bucket containing valid positives and an empty-positive query computes valid PR-AUC and F1."""
        metrics = evaluate_recall_bucket(
            ranked_predictions=[
                [("EVB-1010-FB-01", 12.0), ("EVB-1012-HL-L1", 5.0)],
                [("EVB-2018-DR-FL", 9.0)],
                [],
            ],
            ground_truth_sets=[
                ["EVB-1010-FB-01"],
                ["EVB-2018-DR-FL"],
                [],
            ],
        )
        self.assertEqual(metrics.status, RecallStatus.OK)
        self.assertEqual(metrics.empty_positive_queries, 1)
        self.assertEqual(metrics.no_hit_queries, 1)
        self.assertGreater(metrics.pr_auc, 0.9)
        self.assertGreater(metrics.macro_f1, 0.7)


if __name__ == "__main__":
    unittest.main()
