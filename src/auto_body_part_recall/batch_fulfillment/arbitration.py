"""Deadline-and-kit-aware arbitration for batch urgent part issuance (M8).

The arbitrator does NOT re-run recall ranking. It consumes the M6
``UrgencyMergeOutcome.ranked_items`` ordering/scores and M4/M5 screened safe lots to
build per-demand candidate options, then resolves contested scarce/unique batches using
the work-start deadline (开工时限, for independently startable parts) and the vehicle
delivery deadline (交车时限, for complete-kit orders). Every decision carries a
machine-readable code and a Chinese explanation for the fulfillment receipt.
"""

from __future__ import annotations
from datetime import datetime, timezone, timedelta
from typing import Any, Mapping, Sequence

from ..warehouse_stock_sync.models import WarehouseLotRecord
from .models import (
    AllocationKind,
    ArbitrationTier,
    Demand,
    LotOptionSpec,
    lot_key,
)

POLICY_VERSION = "deadline-kit-aware-v1"
ARBITRATION_POLICY_NAME = "work_start_delivery_deadline_kit_protection_v1"

URGENCY_RANK: dict[str, int] = {
    "CRITICAL_IMMOBILIZED": 0,
    "EXPRESS_48H": 1,
    "STANDARD_72H": 2,
}

DEFAULT_WORK_START_HOURS: dict[str, int] = {
    "CRITICAL_IMMOBILIZED": 6,
    "EXPRESS_48H": 18,
    "STANDARD_72H": 42,
}
DEFAULT_DELIVERY_HOURS: dict[str, int] = {
    "CRITICAL_IMMOBILIZED": 36,
    "EXPRESS_48H": 48,
    "STANDARD_72H": 72,
}

DEFAULT_POLICY: dict[str, Any] = {
    "policy_version": POLICY_VERSION,
    "arbitration_policy": ARBITRATION_POLICY_NAME,
    "protect_kit_completion": True,
    "use_interchange_fallback": True,
    "default_work_start_hours": dict(DEFAULT_WORK_START_HOURS),
    "default_delivery_hours": dict(DEFAULT_DELIVERY_HOURS),
}

WORK_DEADLINE_ALIASES = (
    "work_start_deadline_utc",
    "work_start_utc",
    "work_start_deadline",
    "start_work_deadline_utc",
    "work_deadline_utc",
)
DELIVERY_DEADLINE_ALIASES = (
    "delivery_deadline_utc",
    "delivery_utc",
    "delivery_deadline",
    "vehicle_delivery_deadline_utc",
    "delivery_due_utc",
    "handover_deadline_utc",
)
INDEPENDENT_FLAG_ALIASES = (
    "independent_start",
    "work_independent",
    "can_start_alone",
    "independent_work",
    "start_alone",
)
KIT_ID_ALIASES = ("kit_id", "kit_group", "kit_no", "kit_code")


def merge_policy(overrides: Mapping[str, Any] | None, file_policy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Merge built-in defaults with optional config-file and request-level policy overrides."""
    policy = dict(DEFAULT_POLICY)
    if file_policy:
        for key, value in file_policy.items():
            if isinstance(value, dict) and isinstance(policy.get(key), dict):
                policy[key] = {**policy[key], **value}
            else:
                policy[key] = value
    if overrides:
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(policy.get(key), dict):
                policy[key] = {**policy[key], **value}
            else:
                policy[key] = value
    policy["policy_version"] = str(policy.get("policy_version") or POLICY_VERSION)
    policy["arbitration_policy"] = str(policy.get("arbitration_policy") or ARBITRATION_POLICY_NAME)
    policy["protect_kit_completion"] = bool(policy.get("protect_kit_completion", True))
    policy["use_interchange_fallback"] = bool(policy.get("use_interchange_fallback", True))
    return policy


def parse_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp (``Z`` suffix accepted); naive values assume UTC."""
    if value is None or value == "":
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_present(mapping: Mapping[str, Any], aliases: Sequence[str]) -> Any:
    for alias in aliases:
        if alias in mapping and mapping[alias] not in (None, ""):
            return mapping[alias]
    return None


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on", "independent")


def urgency_rank(urgency_tier: str) -> int:
    return URGENCY_RANK.get(str(urgency_tier or "").strip().upper(), 5)


def _default_deadline(
    urgency_tier: str,
    as_of_dt: datetime,
    hours_map: Mapping[str, int],
) -> datetime:
    hours = int(hours_map.get(str(urgency_tier or "").strip().upper(), hours_map.get("STANDARD_72H", 48)))
    return as_of_dt + timedelta(hours=max(1, hours))


def _lot_sort_key(lot: WarehouseLotRecord, hub_rank: Mapping[str, int]) -> tuple[Any, ...]:
    return (
        hub_rank.get(lot.warehouse_id, len(hub_rank) + 1),
        lot.lead_time_hours,
        -lot.available_qty,
        lot.warehouse_id,
        lot.lot_code,
    )


def order_hub_rank(hub_priority: Sequence[str]) -> dict[str, int]:
    return {hub: idx for idx, hub in enumerate(hub_priority)}


def build_option_specs(
    *,
    demanded_oem: str,
    plan: Any,
    hub_priority: Sequence[str],
    interchange_partners: Mapping[str, tuple[str, ...]],
    use_interchange_fallback: bool,
) -> tuple[LotOptionSpec, ...]:
    """Build ranked allocation options for one demand from the existing recall output.

    Preference order: exact demanded OEM lots (M6-selected lot anchored first) ->
    M5/recall replacement candidates in M6 rank order -> M4 INTERCHANGE partners.
    Only lots that passed M4/M5 screening at plan time are included.
    """
    screening = plan.screening
    merge = plan.merge_outcome
    hub_rank = order_hub_rank(hub_priority)
    ranked_by_oem = {item.oem_part_no: (idx, item) for idx, item in enumerate(merge.ranked_items)}
    specs: list[LotOptionSpec] = []
    seen_oems: set[str] = set()

    def _ordered_lots(oem_no: str, anchor_key: str | None) -> tuple[WarehouseLotRecord, ...]:
        lots = list(screening.dispatchable_by_part.get(oem_no, ()))
        if not lots:
            return ()
        ordered = sorted(lots, key=lambda lot: _lot_sort_key(lot, hub_rank))
        if anchor_key:
            anchored = [lot for lot in ordered if lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code) == anchor_key]
            rest = [lot for lot in ordered if lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code) != anchor_key]
            ordered = anchored + rest
        return tuple(ordered)

    # 1) Exact demanded part — the M6-ranked item for this OEM carries the preferred lot.
    exact_rank = ranked_by_oem.get(demanded_oem)
    exact_anchor: str | None = None
    exact_rank_pos: int | None = None
    exact_score: float | None = None
    if exact_rank is not None:
        pos, item = exact_rank
        exact_rank_pos = pos
        exact_score = float(item.final_dispatch_score)
        exact_anchor = lot_key(item.selected_warehouse_id, item.oem_part_no, item.selected_lot_code)
    exact_lots = _ordered_lots(demanded_oem, exact_anchor)
    if exact_lots:
        specs.append(
            LotOptionSpec(
                oem_part_no=demanded_oem,
                kind=AllocationKind.EXACT_RANKED_LOT,
                rank_position=exact_rank_pos,
                recall_score=exact_score,
                anchor_lot_key=exact_anchor,
                lots=exact_lots,
            )
        )
        seen_oems.add(demanded_oem)

    # 2) Recall/blocker replacement candidates, preserving M6 ranking order.
    for pos, item in enumerate(merge.ranked_items):
        if item.oem_part_no in seen_oems:
            continue
        if item.replaced_defective_part != demanded_oem:
            continue
        lots = _ordered_lots(item.oem_part_no, lot_key(item.selected_warehouse_id, item.oem_part_no, item.selected_lot_code))
        if not lots:
            continue
        specs.append(
            LotOptionSpec(
                oem_part_no=item.oem_part_no,
                kind=AllocationKind.RECALL_REPLACEMENT,
                rank_position=pos,
                recall_score=float(item.final_dispatch_score),
                anchor_lot_key=lot_key(item.selected_warehouse_id, item.oem_part_no, item.selected_lot_code),
                lots=lots,
            )
        )
        seen_oems.add(item.oem_part_no)

    # 3) Verified bidirectional INTERCHANGE partners from M4 (KIT_COMPANION excluded: companions are co-required).
    if use_interchange_fallback:
        for partner in interchange_partners.get(demanded_oem, ()):  # type: ignore[arg-type]
            if partner in seen_oems:
                continue
            rank = ranked_by_oem.get(partner)
            anchor = None
            pos = None
            score = None
            if rank is not None:
                pos, item = rank
                score = float(item.final_dispatch_score)
                anchor = lot_key(item.selected_warehouse_id, item.oem_part_no, item.selected_lot_code)
            lots = _ordered_lots(partner, anchor)
            if not lots:
                continue
            specs.append(
                LotOptionSpec(
                    oem_part_no=partner,
                    kind=AllocationKind.INTERCHANGE_FALLBACK,
                    rank_position=pos,
                    recall_score=score,
                    anchor_lot_key=anchor,
                    lots=lots,
                )
            )
            seen_oems.add(partner)

    return tuple(specs)


def build_demands(
    *,
    plans: Sequence[Any],
    raw_orders: Sequence[Mapping[str, Any]],
    as_of_dt: datetime,
    policy: Mapping[str, Any],
    interchange_partners: Mapping[str, tuple[str, ...]],
) -> list[Demand]:
    """Convert parsed valid damage lines into scheduling-aware demands with ranked options."""
    work_hours = policy.get("default_work_start_hours", DEFAULT_WORK_START_HOURS)
    delivery_hours = policy.get("default_delivery_hours", DEFAULT_DELIVERY_HOURS)
    use_interchange = bool(policy.get("use_interchange_fallback", True))
    demands: list[Demand] = []

    for order_index, (plan, raw_order) in enumerate(zip(plans, raw_orders)):
        bundle = plan.bundle
        raw_lines = raw_order.get("damage_lines", []) if isinstance(raw_order, Mapping) else []
        raw_line_by_id: dict[str, Mapping[str, Any]] = {}
        if isinstance(raw_lines, list):
            for raw_line in raw_lines:
                if isinstance(raw_line, Mapping):
                    raw_line_by_id[str(raw_line.get("line_id", "")).strip()] = raw_line

        order_work_raw = _first_present(raw_order if isinstance(raw_order, Mapping) else {}, WORK_DEADLINE_ALIASES)
        order_delivery_raw = _first_present(raw_order if isinstance(raw_order, Mapping) else {}, DELIVERY_DEADLINE_ALIASES)
        kit_id = str(_first_present(raw_order if isinstance(raw_order, Mapping) else {}, KIT_ID_ALIASES) or bundle.claim_id).strip()
        hub_priority = tuple(
            # Engine options are injected by the service via plan context; fallback to empty ordering.
            getattr(plan, "hub_priority", ()) or ()
        )

        valid_lines = tuple(bundle.valid_lines)
        kit_size = len(valid_lines)
        for line_seq, line in enumerate(valid_lines):
            raw_line = raw_line_by_id.get(line.line_id, {})
            work_raw = _first_present(raw_line, WORK_DEADLINE_ALIASES) or order_work_raw
            delivery_raw = _first_present(raw_line, DELIVERY_DEADLINE_ALIASES) or order_delivery_raw
            work_dt = parse_utc(work_raw) or _default_deadline(bundle.urgency_tier, as_of_dt, work_hours)
            delivery_dt = parse_utc(delivery_raw) or _default_deadline(bundle.urgency_tier, as_of_dt, delivery_hours)

            flag_raw = _first_present(raw_line, INDEPENDENT_FLAG_ALIASES)
            if flag_raw is None:
                flag_raw = _first_present(raw_order if isinstance(raw_order, Mapping) else {}, INDEPENDENT_FLAG_ALIASES)
            default_independent = kit_size <= 1
            independent = _as_bool(flag_raw, default=default_independent)

            options = build_option_specs(
                demanded_oem=line.oem_part_no,
                plan=plan,
                hub_priority=hub_priority,
                interchange_partners=interchange_partners,
                use_interchange_fallback=use_interchange,
            )
            rank_positions = [opt.rank_position for opt in options if opt.rank_position is not None]
            scores = [opt.recall_score for opt in options if opt.recall_score is not None]
            demand_key = f"{bundle.claim_id}:{line.line_id}:{line.oem_part_no}"
            demands.append(
                Demand(
                    demand_key=demand_key,
                    claim_id=bundle.claim_id,
                    order_index=order_index,
                    line_id=line.line_id,
                    demanded_oem=line.oem_part_no,
                    qty=max(1, int(line.qty)),
                    independent_start=independent,
                    kit_id=kit_id,
                    kit_size=kit_size,
                    urgency_tier=bundle.urgency_tier,
                    region_code=bundle.region_code,
                    work_start_deadline_utc=format_utc(work_dt),
                    delivery_deadline_utc=format_utc(delivery_dt),
                    work_start_dt=work_dt,
                    delivery_dt=delivery_dt,
                    options=options,
                    best_rank_position=min(rank_positions) if rank_positions else None,
                    best_recall_score=max(scores) if scores else None,
                )
            )
    return demands


def competitor_sort_key(demand: Demand, protect_kit: bool) -> tuple[Any, ...]:
    """Deterministic competitor ranking for one contested lot.

    Order: kit-completion protection (multi-line 定损单齐套) -> earlier delivery deadline
    (交车时限) -> earlier work-start deadline (开工时限) -> urgency tier -> existing M6
    recall rank -> stable business keys.
    """
    kit_protection = 0 if (protect_kit and demand.kit_size > 1) else 1
    return (
        kit_protection,
        demand.delivery_dt or datetime.max.replace(tzinfo=timezone.utc),
        demand.work_start_dt or datetime.max.replace(tzinfo=timezone.utc),
        urgency_rank(demand.urgency_tier),
        demand.best_rank_position if demand.best_rank_position is not None else 10_000,
        demand.claim_id,
        demand.line_id,
        demand.demanded_oem,
    )


def arbitration_sort_key(demand: Demand, protect_kit: bool) -> tuple[Any, ...]:
    """Global first-shipment sequence key: protected scarce-batch winners first, then the
    same deadline/kit/recall ordering used inside contention resolution."""
    protection_tier = 0 if demand.protected_lot_key else 1
    return (protection_tier,) + competitor_sort_key(demand, protect_kit)


def detect_and_resolve_contention(
    demands: Sequence[Demand],
    policy: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Group demands sharing a physical lot, mark scarce groups, and pick protected winners.

    Returns a map ``lot_key -> group`` with competitors and the resolved winner demand keys.
    Mutates demands' ``protected_lot_key`` / ``arbitration_tier`` / ``priority_reason``.
    """
    protect_kit = bool(policy.get("protect_kit_completion", True))
    groups: dict[str, dict[str, Any]] = {}

    for demand in demands:
        seen_lots: set[str] = set()
        for spec in demand.options:
            for lot in spec.lots:
                key = lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code)
                if key in seen_lots:
                    continue
                seen_lots.add(key)
                group = groups.setdefault(
                    key,
                    {
                        "lot_key": key,
                        "warehouse_id": lot.warehouse_id,
                        "oem_part_no": lot.oem_part_no,
                        "lot_code": lot.lot_code,
                        "plan_qty": int(lot.available_qty),
                        "lead_time_hours": int(lot.lead_time_hours),
                        "competitor_keys": [],
                        "competitor_demands": [],
                    },
                )
                if demand.demand_key not in group["competitor_keys"]:
                    group["competitor_keys"].append(demand.demand_key)
                    group["competitor_demands"].append(demand)

    for key, group in groups.items():
        competitors: list[Demand] = group["competitor_demands"]
        total_demand_qty = sum(d.qty for d in competitors)
        is_scarce = len(competitors) > 1 and total_demand_qty > int(group["plan_qty"])
        group["total_demand_qty"] = total_demand_qty
        group["is_scarce"] = is_scarce
        if not is_scarce:
            continue
        ordered = sorted(competitors, key=lambda d: competitor_sort_key(d, protect_kit))
        winner = ordered[0]
        group["winner_keys"] = tuple(d.demand_key for d in ordered)  # resolution order
        group["resolved_winner_key"] = winner.demand_key
        winner.protected_lot_key = key
        winner.arbitration_tier = ArbitrationTier.SCARCE_KIT_PROTECTED.value
        winner.priority_reason = (
            f"争议唯一批次 {group['oem_part_no']}@{group['warehouse_id']}/{group['lot_code']} "
            f"核验实余 {group['plan_qty']}，{len(competitors)} 张单合计需求 {total_demand_qty}；"
            f"按交车时限({winner.delivery_deadline_utc})与齐套保护裁定本批优先供 "
            f"{winner.claim_id}/{winner.line_id}（开工 {winner.work_start_deadline_utc}，"
            f"急配 {winner.urgency_tier}，召回位次 {winner.best_rank_position}）"
        )
        for loser in ordered[1:]:
            if loser.arbitration_tier == ArbitrationTier.DEADLINE_ORDERED.value:
                loser.arbitration_tier = (
                    ArbitrationTier.KIT_COMPLETION.value if loser.kit_size > 1 else ArbitrationTier.INDEPENDENT_EARLY_START.value
                )
                loser.priority_reason = (
                    f"同批次竞争中排序次于 {winner.claim_id}/{winner.line_id}："
                    f"交车 {loser.delivery_deadline_utc}、开工 {loser.work_start_deadline_utc}、"
                    f"{'多件齐套件' if loser.kit_size > 1 else '可单独开工件'}"
                )

    for demand in demands:
        if demand.protected_lot_key:
            continue
        if demand.kit_size > 1:
            demand.arbitration_tier = ArbitrationTier.KIT_COMPLETION.value
            demand.priority_reason = (
                f"多件定损单 {demand.claim_id} 齐套需求（{demand.kit_size} 行），"
                f"按交车时限 {demand.delivery_deadline_utc} 与开工时限 {demand.work_start_deadline_utc} 排序，"
                f"沿用 M6 召回位次 {demand.best_rank_position}"
            )
        elif demand.independent_start:
            demand.arbitration_tier = ArbitrationTier.INDEPENDENT_EARLY_START.value
            demand.priority_reason = (
                f"可单独开工件 {demand.claim_id}/{demand.line_id}，按开工时限 "
                f"{demand.work_start_deadline_utc} 越早到越好（交车 {demand.delivery_deadline_utc}），"
                f"沿用 M6 召回位次 {demand.best_rank_position}"
            )
        else:
            demand.arbitration_tier = ArbitrationTier.DEADLINE_ORDERED.value
            demand.priority_reason = (
                f"按开工 {demand.work_start_deadline_utc}/交车 {demand.delivery_deadline_utc} 时限与"
                f" M6 召回位次 {demand.best_rank_position} 排序"
            )

    return groups


def build_interchange_partners(links: Sequence[Any], *, include_types: Sequence[str] = ("INTERCHANGE",)) -> dict[str, tuple[str, ...]]:
    """Index directed M4 interchange edges as part -> ordered partner OEMs (KIT_COMPANION excluded)."""
    allowed = {str(t).strip().upper() for t in include_types}
    partners: dict[str, list[str]] = {}
    for link in links:
        link_type = str(getattr(link, "link_type", "")).strip().upper()
        if link_type not in allowed:
            continue
        src = str(getattr(link, "source_part", "")).strip().upper()
        dst = str(getattr(link, "target_part", "")).strip().upper()
        if src and dst and src != dst:
            bucket = partners.setdefault(src, [])
            if dst not in bucket:
                bucket.append(dst)
    return {src: tuple(dsts) for src, dsts in partners.items()}
