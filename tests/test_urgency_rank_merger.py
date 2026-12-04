"""Unit tests for M6 urgency_rank_merger covering TRAP-50 scale invariance and IPS exposure debiasing."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from auto_body_part_recall.defect_cooccur_recall.models import CooccurCandidate
from auto_body_part_recall.oem_lexical_recall.models import CatalogPartDoc, LexicalRecallHit
from auto_body_part_recall.recall_lot_blocker.models import LotScreeningOutcome
from auto_body_part_recall.urgency_rank_merger import UrgencyRankMerger, compute_ips_weight
from auto_body_part_recall.warehouse_stock_sync.models import StockStatus, WarehouseLotRecord

WEIGHTS_PATH = Path(__file__).resolve().parents[1] / "configs" / "urgency_weights.json"


def _doc(oem: str, slot: int, platform: str = "EV-P1-SEDAN") -> CatalogPartDoc:
    return CatalogPartDoc(
        oem_part_no=oem,
        part_name=f"Part {oem}",
        aliases=(),
        platform_code=platform,
        panel_zone="FRONT_CENTER",
        paint_group="PEARL_WHITE",
        unit_price_cny=1000.0,
        hist_display_slot=slot,
        fitment_years=(2025, 2026),
        indexed_tokens=(),
    )


def _lot(oem: str, wh: str = "WH-SH-01", lead: int = 8) -> WarehouseLotRecord:
    return WarehouseLotRecord(
        warehouse_id=wh,
        region_code="EAST_CN",
        oem_part_no=oem,
        lot_code=f"LOT-{oem}",
        available_qty=10,
        stock_status=StockStatus.ACTIVE,
        lead_time_hours=lead,
        row_version=1,
        updated_utc="2026-12-01T00:00:00Z",
    )


class TestUrgencyRankMerger(unittest.TestCase):
    def setUp(self) -> None:
        self.weights = json.loads(WEIGHTS_PATH.read_text(encoding="utf-8"))
        self.merger = UrgencyRankMerger(self.weights, enable_ips_debias=True)
        self.catalog = {
            "PART-HEAD": _doc("PART-HEAD", slot=1),
            "PART-MID": _doc("PART-MID", slot=3),
            "PART-TAIL": _doc("PART-TAIL", slot=12),
            "PART-REPL": _doc("PART-REPL", slot=9),
        }
        self.screening = LotScreeningOutcome(
            cache_key="k1",
            cache_hit=False,
            blacklist_version=1,
            blacklist_digest="d1",
            dispatchable_by_part={
                "PART-HEAD": (_lot("PART-HEAD", lead=8),),
                "PART-MID": (_lot("PART-MID", lead=8),),
                "PART-TAIL": (_lot("PART-TAIL", lead=8),),
                "PART-REPL": (_lot("PART-REPL", lead=7),),
            },
            blocked_events=(),
            replacement_suggestions={"PART-BLOCKED": "PART-REPL"},
        )

    def test_trap50_positive_scale_multiplication_on_one_channel_preserves_exact_ranking_and_scores(self) -> None:
        """TRAP-50: Multiplying BM25 raw scores by 500x never alters merged ranking or calibrated scores."""
        lex_base = [
            LexicalRecallHit("PART-HEAD", "oem_lexical", 12.0, ("a",), True, True, 1),
            LexicalRecallHit("PART-MID", "oem_lexical", 8.0, ("b",), False, True, 3),
            LexicalRecallHit("PART-TAIL", "oem_lexical", 7.0, ("c",), False, True, 12),
        ]
        lex_scaled = [
            LexicalRecallHit(hit.oem_part_no, hit.channel, hit.raw_score * 500.0, hit.matched_terms, hit.exact_oem_hit, hit.platform_matched, hit.hist_display_slot)
            for hit in lex_base
        ]
        fit_hits = [
            LexicalRecallHit("PART-TAIL", "platform_fitment", 0.95, ("p",), False, True, 12),
            LexicalRecallHit("PART-HEAD", "platform_fitment", 0.80, ("p",), False, True, 1),
        ]
        co_hits = [
            CooccurCandidate("PART-TAIL", "defect_cooccur", 0.72, 4, ("PART-HEAD",)),
            CooccurCandidate("PART-MID", "defect_cooccur", 0.45, 2, ("PART-HEAD",)),
        ]
        out_base = self.merger.merge_and_rank(lex_base, fit_hits, co_hits, self.screening, self.catalog, ("WH-SH-01",))
        out_scaled = self.merger.merge_and_rank(lex_scaled, fit_hits, co_hits, self.screening, self.catalog, ("WH-SH-01",))

        self.assertEqual([i.oem_part_no for i in out_base.ranked_items], [i.oem_part_no for i in out_scaled.ranked_items])
        for item_a, item_b in zip(out_base.ranked_items, out_scaled.ranked_items):
            self.assertAlmostEqual(item_a.final_dispatch_score, item_b.final_dispatch_score, places=9)

    def test_trap50_ips_debiasing_lifts_underexposed_high_quality_tail_part(self) -> None:
        """TRAP-50: Enabling IPS inverse propensity weighting lifts tail slot=12 part over head slot=1 tie."""
        lex_hits = [
            LexicalRecallHit("PART-HEAD", "oem_lexical", 10.0, ("a",), False, True, 1),
            LexicalRecallHit("PART-TAIL", "oem_lexical", 9.8, ("b",), False, True, 12),
        ]
        fit_hits = [
            LexicalRecallHit("PART-TAIL", "platform_fitment", 0.95, ("p",), False, True, 12),
            LexicalRecallHit("PART-HEAD", "platform_fitment", 0.90, ("p",), False, True, 1),
        ]
        no_ips_merger = UrgencyRankMerger(self.weights, enable_ips_debias=False)
        with_ips_merger = UrgencyRankMerger(self.weights, enable_ips_debias=True)

        res_no_ips = no_ips_merger.merge_and_rank(lex_hits, fit_hits, (), self.screening, self.catalog, ("WH-SH-01",))
        res_ips = with_ips_merger.merge_and_rank(lex_hits, fit_hits, (), self.screening, self.catalog, ("WH-SH-01",))

        self.assertEqual(res_no_ips.ranked_items[0].oem_part_no, "PART-HEAD")
        self.assertEqual(res_ips.ranked_items[0].oem_part_no, "PART-TAIL")
        self.assertGreater(res_ips.ranked_items[0].ips_weight, 1.5)

    def test_verified_replacement_part_automatically_promoted_when_defective_part_unfulfillable(self) -> None:
        """Blocked defective part with zero safe stock promotes its verified replacement part."""
        lex_hits = [LexicalRecallHit("PART-BLOCKED", "oem_lexical", 15.0, ("exact",), True, True, 1)]
        out = self.merger.merge_and_rank(lex_hits, (), (), self.screening, self.catalog, ("WH-SH-01",))
        self.assertIn("PART-BLOCKED", out.unfulfillable_parts)
        self.assertEqual(len(out.ranked_items), 1)
        self.assertEqual(out.ranked_items[0].oem_part_no, "PART-REPL")
        self.assertEqual(out.ranked_items[0].replaced_defective_part, "PART-BLOCKED")

    def test_regional_primary_hub_and_shorter_lead_time_preferred(self) -> None:
        """Lot selector picks regional primary hub over slower backup warehouse."""
        multi_lot_screen = LotScreeningOutcome(
            cache_key="k2",
            cache_hit=False,
            blacklist_version=1,
            blacklist_digest="d1",
            dispatchable_by_part={
                "PART-HEAD": (
                    _lot("PART-HEAD", wh="WH-NJ-03", lead=4),
                    _lot("PART-HEAD", wh="WH-SH-01", lead=6),
                )
            },
            blocked_events=(),
            replacement_suggestions={},
        )
        lex_hits = [LexicalRecallHit("PART-HEAD", "oem_lexical", 10.0, ("a",), True, True, 1)]
        out = self.merger.merge_and_rank(lex_hits, (), (), multi_lot_screen, self.catalog, ("WH-SH-01", "WH-NJ-03"))
        self.assertEqual(out.ranked_items[0].selected_warehouse_id, "WH-SH-01")

    def test_urgency_tier_bonus_increases_score_for_immobilized_claims(self) -> None:
        """CRITICAL_IMMOBILIZED urgency tier receives strictly higher urgency bonus than STANDARD_72H."""
        lex_hits = [LexicalRecallHit("PART-HEAD", "oem_lexical", 10.0, ("a",), True, True, 1)]
        crit = self.merger.merge_and_rank(lex_hits, (), (), self.screening, self.catalog, ("WH-SH-01",), urgency_tier="CRITICAL_IMMOBILIZED")
        std = self.merger.merge_and_rank(lex_hits, (), (), self.screening, self.catalog, ("WH-SH-01",), urgency_tier="STANDARD_72H")
        self.assertGreater(crit.ranked_items[0].final_dispatch_score, std.ranked_items[0].final_dispatch_score)

    def test_ips_weight_is_monotonic_and_clipped_at_upper_bound(self) -> None:
        """compute_ips_weight increases with slot position and respects max_weight cap."""
        w1 = compute_ips_weight(1, slot_decay=0.55, max_weight=3.5)
        w5 = compute_ips_weight(5, slot_decay=0.55, max_weight=3.5)
        w99 = compute_ips_weight(99, slot_decay=0.55, max_weight=3.5)
        self.assertEqual(w1, 1.0)
        self.assertGreater(w5, w1)
        self.assertEqual(w99, 3.5)


if __name__ == "__main__":
    unittest.main()
