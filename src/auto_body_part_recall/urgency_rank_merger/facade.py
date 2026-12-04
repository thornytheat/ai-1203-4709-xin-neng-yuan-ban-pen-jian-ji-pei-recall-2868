"""Scale-invariant RRF/percentile channel fusion with IPS position de-biasing (TRAP-50)."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..defect_cooccur_recall.models import CooccurCandidate
from ..oem_lexical_recall.models import CatalogPartDoc, LexicalRecallHit
from ..recall_lot_blocker.models import LotScreeningOutcome
from ..warehouse_stock_sync.models import WarehouseLotRecord
from .models import ChannelScoreDetail, MergedDispatchItem, UrgencyMergeOutcome


def compute_ips_weight(hist_display_slot: int, slot_decay: float = 0.55, max_weight: float = 3.5) -> float:
    """Compute clipped inverse propensity weight 1 / p(slot) where p(slot) = slot ** (-slot_decay) (TRAP-50)."""
    safe_slot = max(1, int(hist_display_slot))
    decay = max(0.0, float(slot_decay))
    propensity = safe_slot ** (-decay)
    raw_ips = 1.0 / max(propensity, 1e-6)
    return min(float(max_weight), max(1.0, raw_ips))


def _calibrate_channel_entries(
    channel_name: str,
    raw_items: Sequence[tuple[str, float]],
    rrf_k: int,
    percentile_alpha: float,
    channel_weight: float,
) -> dict[str, ChannelScoreDetail]:
    """Convert arbitrary-scale positive/real scores into scale-invariant RRF + percentile scores (TRAP-50)."""
    if not raw_items:
        return {}
    ordered = sorted(raw_items, key=lambda pair: (-float(pair[1]), pair[0]))
    total_count = len(ordered)
    details: dict[str, ChannelScoreDetail] = {}
    for rank_pos, (oem_code, raw_val) in enumerate(ordered, start=1):
        if total_count == 1:
            pct_score = 1.0
        else:
            pct_score = (total_count - rank_pos) / float(total_count - 1)
        rrf_val = 1.0 / float(rrf_k + rank_pos)
        normalized_rrf = rrf_val * float(rrf_k + 1)
        blended = (percentile_alpha * pct_score) + ((1.0 - percentile_alpha) * normalized_rrf)
        details[oem_code] = ChannelScoreDetail(
            channel=channel_name,
            raw_score=float(raw_val),
            channel_rank=rank_pos,
            percentile_score=pct_score,
            rrf_score=rrf_val,
            calibrated_contribution=channel_weight * blended,
        )
    return details


class UrgencyRankMerger:
    """Fuses 3 heterogeneous recall channels with scale invariance, IPS de-biasing, and warehouse SLA."""

    def __init__(self, weights_cfg: Mapping[str, Any], enable_ips_debias: bool = True) -> None:
        self._rrf_k = max(1, int(weights_cfg.get("rrf_k", 32)))
        raw_weights = weights_cfg.get("channel_weights", {})
        self._channel_weights: dict[str, float] = {
            "oem_lexical": float(raw_weights.get("oem_lexical", 0.44)),
            "platform_fitment": float(raw_weights.get("platform_fitment", 0.28)),
            "defect_cooccur": float(raw_weights.get("defect_cooccur", 0.28)),
        }
        self._percentile_alpha = min(1.0, max(0.0, float(weights_cfg.get("percentile_blend_alpha", 0.35))))
        self._ips_decay = float(weights_cfg.get("ips_slot_decay", 0.55))
        self._ips_max_weight = float(weights_cfg.get("ips_max_weight", 3.5))
        self._urgency_tier_bonus = {
            str(tier).upper(): float(bonus)
            for tier, bonus in weights_cfg.get("urgency_tier_bonus", {}).items()
        }
        self._sla_bonus_cap = float(weights_cfg.get("regional_sla_bonus_cap", 0.12))
        self._enable_ips = bool(enable_ips_debias)

    def _select_best_lot(
        self,
        lots: Sequence[WarehouseLotRecord],
        hub_priority: Sequence[str],
    ) -> WarehouseLotRecord:
        """Choose fastest dispatchable safe lot preferring regional primary hubs."""
        hub_rank = {hub: idx for idx, hub in enumerate(hub_priority)}

        def sort_key(lot: WarehouseLotRecord) -> tuple[int, int, int, str, str]:
            priority_idx = hub_rank.get(lot.warehouse_id, len(hub_rank) + 1)
            return (priority_idx, lot.lead_time_hours, -lot.available_qty, lot.warehouse_id, lot.lot_code)

        return sorted(lots, key=sort_key)[0]

    def merge_and_rank(
        self,
        lexical_hits: Sequence[LexicalRecallHit],
        fitment_hits: Sequence[LexicalRecallHit],
        cooccur_hits: Sequence[CooccurCandidate],
        screening: LotScreeningOutcome,
        catalog_lookup: Mapping[str, CatalogPartDoc],
        hub_priority: Sequence[str],
        urgency_tier: str = "STANDARD_72H",
        top_k: int = 10,
        allow_replacement_fallback: bool = True,
    ) -> UrgencyMergeOutcome:
        """Fuse three heterogeneous channels without raw-score dominance and apply IPS + SLA ranking (TRAP-50)."""
        lex_pairs = [(hit.oem_part_no, hit.raw_score) for hit in lexical_hits]
        fit_pairs = [(hit.oem_part_no, hit.raw_score) for hit in fitment_hits]
        co_pairs = [(hit.oem_part_no, hit.raw_score) for hit in cooccur_hits]

        lex_cal = _calibrate_channel_entries(
            "oem_lexical",
            lex_pairs,
            self._rrf_k,
            self._percentile_alpha,
            self._channel_weights["oem_lexical"],
        )
        fit_cal = _calibrate_channel_entries(
            "platform_fitment",
            fit_pairs,
            self._rrf_k,
            self._percentile_alpha,
            self._channel_weights["platform_fitment"],
        )
        co_cal = _calibrate_channel_entries(
            "defect_cooccur",
            co_pairs,
            self._rrf_k,
            self._percentile_alpha,
            self._channel_weights["defect_cooccur"],
        )

        candidate_pool: set[str] = set(lex_cal) | set(fit_cal) | set(co_cal)
        replacement_origin: dict[str, str] = {}
        if allow_replacement_fallback:
            for defective_part, replacement_part in screening.replacement_suggestions.items():
                if defective_part in candidate_pool and replacement_part:
                    candidate_pool.add(replacement_part)
                    replacement_origin[replacement_part] = defective_part

        tier_bonus = self._urgency_tier_bonus.get(urgency_tier.upper(), 0.05)
        ranked_items: list[MergedDispatchItem] = []
        unfulfillable: list[str] = []

        for oem_part_no in sorted(candidate_pool):
            safe_lots = screening.dispatchable_by_part.get(oem_part_no, ())
            if not safe_lots:
                unfulfillable.append(oem_part_no)
                continue

            breakdown: list[ChannelScoreDetail] = []
            for cal_map in (lex_cal, fit_cal, co_cal):
                detail = cal_map.get(oem_part_no)
                if detail is not None:
                    breakdown.append(detail)

            base_fusion = sum(item.calibrated_contribution for item in breakdown)
            replaced_from = replacement_origin.get(oem_part_no, "")
            if not breakdown and replaced_from:
                inherited = sum(
                    cal_map[replaced_from].calibrated_contribution
                    for cal_map in (lex_cal, fit_cal, co_cal)
                    if replaced_from in cal_map
                )
                base_fusion = 0.92 * inherited

            doc = catalog_lookup.get(oem_part_no)
            hist_slot = doc.hist_display_slot if doc is not None else 1
            part_name = doc.part_name if doc is not None else oem_part_no
            platform_code = doc.platform_code if doc is not None else "EV-GENERIC"

            ips_weight = (
                compute_ips_weight(hist_slot, self._ips_decay, self._ips_max_weight)
                if self._enable_ips
                else 1.0
            )
            debiased_fusion = base_fusion * (1.0 + 0.18 * (ips_weight - 1.0))

            best_lot = self._select_best_lot(safe_lots, hub_priority)
            sla_ratio = max(0.0, 1.0 - (best_lot.lead_time_hours / 48.0))
            sla_bonus = self._sla_bonus_cap * sla_ratio
            final_score = debiased_fusion + tier_bonus + sla_bonus

            ranked_items.append(
                MergedDispatchItem(
                    oem_part_no=oem_part_no,
                    part_name=part_name,
                    platform_code=platform_code,
                    selected_warehouse_id=best_lot.warehouse_id,
                    selected_lot_code=best_lot.lot_code,
                    available_qty=best_lot.available_qty,
                    lead_time_hours=best_lot.lead_time_hours,
                    hist_display_slot=hist_slot,
                    ips_weight=ips_weight,
                    base_fusion_score=base_fusion,
                    debiased_fusion_score=debiased_fusion,
                    urgency_bonus=tier_bonus,
                    sla_bonus=sla_bonus,
                    final_dispatch_score=final_score,
                    replaced_defective_part=replaced_from,
                    channel_breakdown=tuple(breakdown),
                )
            )

        ranked_items.sort(
            key=lambda item: (
                -round(item.final_dispatch_score, 9),
                item.lead_time_hours,
                item.oem_part_no,
            )
        )
        return UrgencyMergeOutcome(
            ranked_items=tuple(ranked_items[: max(1, int(top_k))]),
            unfulfillable_parts=tuple(sorted(unfulfillable)),
            ips_enabled=self._enable_ips,
            rrf_k=self._rrf_k,
            channel_counts={
                "oem_lexical": len(lex_cal),
                "platform_fitment": len(fit_cal),
                "defect_cooccur": len(co_cal),
            },
        )
