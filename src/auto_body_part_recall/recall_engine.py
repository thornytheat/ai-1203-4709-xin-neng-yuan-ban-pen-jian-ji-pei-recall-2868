"""End-to-end EV body-and-paint part multi-channel recall and defective-lot blocking orchestrator."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .batch_fulfillment import BatchFulfillmentService
from .claim_fulfill_audit import ClaimFulfillAuditService
from .claim_fulfill_audit.models import DispatchAuditReceipt
from .defect_cooccur_recall import CooccurQuerySpec, DefectCooccurRecallEngine
from .env_options import EngineRuntimeOptions, load_runtime_options
from .oem_lexical_recall import OemLexicalRecallEngine, RecallStatus
from .recall_lot_blocker import BlockerGraphCycleError, RecallLotBlockerService
from .recall_lot_blocker.models import LotScreeningOutcome
from .storage_repo import RecallSqliteRepository
from .urgency_rank_merger import UrgencyRankMerger
from .urgency_rank_merger.models import UrgencyMergeOutcome
from .vin_damage_parser import VinDamageParser, export_conflict_table
from .vin_damage_parser.models import ParsedClaimBundle
from .warehouse_stock_sync import StaleStockRevisionError, WarehouseStockSyncService


def _load_seed_json(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"Seed fixture missing: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass(slots=True)
class RecallPlan:
    """Structured per-claim recall result shared by M7 audit dispatch and M8 batch fulfillment."""

    raw_claim: dict[str, Any]
    bundle: ParsedClaimBundle
    status_code: str
    stock_version: int
    stock_digest: str
    screening: LotScreeningOutcome
    merge_outcome: UrgencyMergeOutcome
    hub_priority: tuple[str, ...]
    recall_receipt: DispatchAuditReceipt | None = None


class AutoBodyPartRecallEngine:
    """Coordinates all 7 isolated modules for urgent EV collision part dispatch."""

    def __init__(self, options: EngineRuntimeOptions) -> None:
        self.options = options
        self.repo = RecallSqliteRepository(options.db_path)

        parts_seed = _load_seed_json(options.seed_dir / "parts_and_stock_seed.json")
        blacklist_seed = _load_seed_json(options.seed_dir / "recall_blacklist_seed.json")

        self.parser = VinDamageParser(
            default_region=str(options.warehouse_regions.get("default_region", "EAST_CN")),
            default_cutoff_utc=options.default_cutoff_utc(),
        )
        self.lexical_engine = OemLexicalRecallEngine(
            catalog_rows=parts_seed.get("catalog_parts", []),
            bm25_k1=float(options.engine_defaults.get("bm25_k1", 1.4)),
            bm25_b=float(options.engine_defaults.get("bm25_b", 0.72)),
        )
        self.cooccur_engine = DefectCooccurRecallEngine(
            historical_rows=parts_seed.get("historical_claims", []),
            lookback_days=int(options.engine_defaults.get("cooccur_lookback_days", 180)),
            min_support=int(options.engine_defaults.get("min_cooccur_support", 1)),
        )
        self.stock_service = WarehouseStockSyncService(self.repo)
        self.stock_service.seed_if_empty(
            inventory_rows=parts_seed.get("warehouse_inventory", []),
            interchange_rows=parts_seed.get("interchange_links", []),
        )
        self.blocker_service = RecallLotBlockerService(
            repo=self.repo,
            code_version=options.code_version(),
            max_replacement_hops=int(options.recall_policy.get("max_replacement_hops", 4)),
        )
        self.blocker_service.seed_if_empty(blacklist_seed)
        self.rank_merger = UrgencyRankMerger(
            weights_cfg=options.urgency_weights,
            enable_ips_debias=bool(options.engine_defaults.get("enable_ips_debias", True)),
        )
        self.audit_service = ClaimFulfillAuditService(self.repo)
        self.fulfillment_service = BatchFulfillmentService.for_engine(self)

    @classmethod
    def from_paths(
        cls,
        config_dir: str | Path | None = None,
        seed_dir: str | Path | None = None,
        runtime_dir: str | Path | None = None,
        db_path: str | Path | None = None,
    ) -> AutoBodyPartRecallEngine:
        opts = load_runtime_options(
            config_dir=config_dir,
            seed_dir=seed_dir,
            runtime_dir=runtime_dir,
            db_path=db_path,
        )
        return cls(opts)

    def _catalog_map(self) -> dict[str, Any]:
        return {doc.oem_part_no: doc for doc in self.lexical_engine.list_parts()}

    def dispatch_claim(self, raw_claim: dict[str, Any], top_k: int | None = None) -> dict[str, Any]:
        """Execute full 7-stage pipeline for one collision claim and persist audit receipt."""
        results = self.dispatch_batch([raw_claim], top_k=top_k)
        return results[0]

    def dispatch_claim(self, raw_claim: dict[str, Any], top_k: int | None = None) -> dict[str, Any]:
        """Execute full 7-stage pipeline for one collision claim and persist audit receipt."""
        results = self.dispatch_batch([raw_claim], top_k=top_k)
        return results[0]

    def build_dispatch_plans(
        self,
        raw_claims: Sequence[dict[str, Any]],
        top_k: int | None = None,
        persist_audit: bool = True,
    ) -> list[RecallPlan]:
        """Run the full M1-M6 recall pipeline per claim and return structured plans.

        The same plans back both the M7 audit ``dispatch_batch`` receipts and the M8
        batch fulfillment arbitration, guaranteeing fulfillment consumes the existing
        recall ranking instead of a parallel one.
        """
        if not raw_claims:
            return []
        effective_top_k = max(1, int(top_k or self.options.engine_defaults.get("final_top_k", 10)))
        max_per_channel = int(self.options.engine_defaults.get("max_recall_per_channel", 15))
        strict_blocking = bool(self.options.recall_policy.get("strict_lot_blocking", True))
        block_halted = bool(self.options.recall_policy.get("block_halted_warehouses", True))
        allow_replacement = bool(self.options.recall_policy.get("allow_verified_replacement_fallback", True))

        parsed_bundles = [self.parser.parse_claim(item) for item in raw_claims]
        cooccur_specs = [
            CooccurQuerySpec(
                claim_id=bundle.claim_id,
                platform_code=bundle.vin_meta.platform_code,
                seed_parts=tuple(line.oem_part_no for line in bundle.valid_lines),
                cutoff_utc=bundle.cutoff_utc,
                top_k=max_per_channel,
            )
            for bundle in parsed_bundles
        ]
        cooccur_batch_results = self.cooccur_engine.score_batch(cooccur_specs)

        stock_version, stock_digest = self.stock_service.current_snapshot_meta()
        all_lots = self.stock_service.list_lots_for_parts()
        catalog_lookup = self._catalog_map()
        plans: list[RecallPlan] = []

        for raw_claim, bundle, cooccur_hits in zip(raw_claims, parsed_bundles, cooccur_batch_results):
            lexical_outcome = self.lexical_engine.recall_for_claim(bundle, max_per_channel=max_per_channel)
            candidate_oems: set[str] = {hit.oem_part_no for hit in lexical_outcome.lexical_hits}
            candidate_oems.update(hit.oem_part_no for hit in lexical_outcome.fitment_hits)
            candidate_oems.update(hit.oem_part_no for hit in cooccur_hits)

            compiled_blocker = self.blocker_service.load_or_compile_index(
                config_hash=self.options.config_hash,
                stock_snapshot_version=stock_version,
                strict_lot_blocking=strict_blocking,
            )
            if allow_replacement:
                for oem_no in list(candidate_oems):
                    replacement_no = compiled_blocker.replacement_edges.get(oem_no, "")
                    if replacement_no:
                        candidate_oems.add(replacement_no)

            relevant_lots = tuple(lot for lot in all_lots if lot.oem_part_no in candidate_oems)
            screening = self.blocker_service.screen_warehouse_lots(
                lots=relevant_lots,
                config_hash=self.options.config_hash,
                stock_snapshot_version=stock_version,
                strict_lot_blocking=strict_blocking,
                block_halted_warehouses=block_halted,
            )
            hub_priority = self.options.hub_priority_for_region(bundle.region_code)
            merge_outcome = self.rank_merger.merge_and_rank(
                lexical_hits=lexical_outcome.lexical_hits,
                fitment_hits=lexical_outcome.fitment_hits,
                cooccur_hits=cooccur_hits,
                screening=screening,
                catalog_lookup=catalog_lookup,
                hub_priority=hub_priority,
                urgency_tier=bundle.urgency_tier,
                top_k=effective_top_k,
                allow_replacement_fallback=allow_replacement,
            )

            if lexical_outcome.status == RecallStatus.EMPTY_QUERY:
                status_code = RecallStatus.EMPTY_QUERY.value
            elif not merge_outcome.ranked_items:
                status_code = RecallStatus.NO_CANDIDATE_HIT.value
            else:
                status_code = RecallStatus.OK.value

            recall_receipt = None
            if persist_audit:
                recall_receipt = self.audit_service.record_dispatch(
                    bundle=bundle,
                    status_code=status_code,
                    stock_snapshot_version=stock_version,
                    stock_snapshot_digest=stock_digest,
                    config_hash=self.options.config_hash,
                    screening=screening,
                    merge_outcome=merge_outcome,
                )

            plans.append(
                RecallPlan(
                    raw_claim=raw_claim,
                    bundle=bundle,
                    status_code=status_code,
                    stock_version=stock_version,
                    stock_digest=stock_digest,
                    screening=screening,
                    merge_outcome=merge_outcome,
                    hub_priority=hub_priority,
                    recall_receipt=recall_receipt,
                )
            )
        return plans

    def dispatch_batch(
        self,
        raw_claims: Sequence[dict[str, Any]],
        top_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute multi-claim dispatch while preserving strict TRAP-53 single-vs-batch score invariance."""
        plans = self.build_dispatch_plans(raw_claims, top_k=top_k)
        receipts_out: list[dict[str, Any]] = []
        for plan in plans:
            assert plan.recall_receipt is not None
            payload = plan.recall_receipt.to_dict()
            payload["channel_counts"] = plan.merge_outcome.channel_counts
            payload["vin_validation"] = plan.bundle.vin_meta.to_dict()
            receipts_out.append(payload)
        return receipts_out

    # ------------------------------------------------------- M8 batch fulfillment

    def fulfill_batch_orders(
        self,
        request: dict[str, Any] | Sequence[dict[str, Any]],
        idempotency_key: str = "",
        now_utc: str | None = None,
        top_k: int | None = None,
    ) -> dict[str, Any]:
        """Issue fulfillable batch allocation receipts via M8 deadline-kit arbitration.

        Accepts either a full request object ``{"idempotency_key", "orders", ...}`` or a
        bare JSON array of claim orders (in which case ``idempotency_key`` is required for
        retry semantics; an auto key is generated otherwise).
        """
        if isinstance(request, dict):
            payload = request
        else:
            if not isinstance(request, Sequence) or isinstance(request, (str, bytes)):
                raise ValueError("fulfill_batch_orders expects a request dict or a list of orders")
            payload = {"orders": list(request)}
        return self.fulfillment_service.fulfill_batch(
            payload,
            idempotency_key=idempotency_key,
            now_utc=now_utc,
            top_k=top_k,
        )

    def batch_fulfill(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Short alias for :meth:`fulfill_batch_orders`."""
        return self.fulfill_batch_orders(*args, **kwargs)

    def get_fulfillment_receipt(
        self,
        receipt_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any] | None:
        """Reload an immutable M8 batch fulfillment receipt by FR id or idempotency key."""
        if receipt_id.strip():
            return self.fulfillment_service.get_receipt(receipt_id)
        if idempotency_key.strip():
            return self.fulfillment_service.get_by_idempotency_key(idempotency_key)
        return None

    def list_fulfillment_receipts(
        self,
        limit: int = 20,
        claim_id: str = "",
    ) -> list[dict[str, Any]]:
        """List persisted M8 batch fulfillment receipt summaries."""
        return [item.to_dict() for item in self.fulfillment_service.list_receipts(limit=limit, claim_id=claim_id)]

    def run_batch_fulfill_drill(self) -> dict[str, Any]:
        """Exercise the full M8 narrative: scarce unique-batch arbitration, idempotent retry,
        live halt/reduce verification, immutable post-halt receipt lookup, and later halt effect."""
        scenario = _load_seed_json(self.options.seed_dir / "batch_fulfill_orders.json")
        setup_updates = _load_seed_json(self.options.seed_dir / "batch_fulfill_stock_setup.json")
        drill_key = f"BF-DRILL-{uuid.uuid4().hex[:10].upper()}"

        setup_ver_before, _ = self.stock_service.current_snapshot_meta()
        setup_result = self.sync_warehouse_stock(
            expected_snapshot_version=setup_ver_before,
            updates=setup_updates,
        )

        request = dict(scenario)
        request["idempotency_key"] = drill_key
        first = self.fulfill_batch_orders(request)
        hl_qty_after_first = self._lot_available_qty("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12")

        retry = self.fulfill_batch_orders(request)
        hl_qty_after_retry = self._lot_available_qty("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12")

        # After issuance the contested batch is later stopped by the main warehouse.
        halt_ver, _ = self.stock_service.current_snapshot_meta()
        halt_result = self.sync_warehouse_stock(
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
        original = self.get_fulfillment_receipt(idempotency_key=drill_key)
        original_hl_alloc = next(
            (
                item
                for item in (original or {}).get("allocations", [])
                if item["allocated_oem_part_no"] == "EVB-1012-HL-L1"
                and item["lot_code"] == "LOT-2026Q3-HL12"
            ),
            None,
        )
        live_hl_after_halt = self._lot_row("WH-SH-01", "EVB-1012-HL-L1", "LOT-2026Q3-HL12")

        # A brand-new batch after the halt must only see the halted reality (no HL stock).
        later_order = dict(scenario["orders"][0])
        later_key = f"BF-DRILL-LATER-{uuid.uuid4().hex[:10].upper()}"
        later = self.fulfill_batch_orders({"idempotency_key": later_key, "orders": [later_order]})

        contention = first["contentions"][0] if first.get("contentions") else {}
        return {
            "scenario_setup": {
                "stock_version_before_setup": setup_ver_before,
                "setup_committed_version": setup_result["stock_snapshot_version"],
                "setup_rows": setup_result["applied_rows"],
            },
            "first_issuance": {
                "fulfillment_receipt_id": first["fulfillment_receipt_id"],
                "idempotency_key": drill_key,
                "status_code": first["status_code"],
                "allocation_count": first["allocation_count"],
                "allocated_qty_total": first["allocated_qty_total"],
                "contention_winner_claim_ids": contention.get("winner_claim_ids", []),
                "contention_loser_demand_keys": contention.get("loser_demand_keys", []),
                "resolution_code": contention.get("resolution_code", ""),
                "decision_basis": first["decision_basis"],
            },
            "gateway_retry": {
                "same_receipt_returned": retry["fulfillment_receipt_id"] == first["fulfillment_receipt_id"],
                "replay_flag": bool(retry.get("idempotent_replay")),
                "hl_qty_after_first": hl_qty_after_first,
                "hl_qty_after_retry": hl_qty_after_retry,
                "deduction_not_repeated": hl_qty_after_first == hl_qty_after_retry,
            },
            "later_batch_halt": {
                "halt_committed_version": halt_result["stock_snapshot_version"],
                "live_hl_status_after_halt": live_hl_after_halt.get("stock_status") if live_hl_after_halt else "",
                "live_hl_qty_after_halt": int(live_hl_after_halt["available_qty"]) if live_hl_after_halt else -1,
                "original_receipt_still_queryable": original is not None,
                "original_receipt_id_unchanged": (original or {}).get("fulfillment_receipt_id") == first["fulfillment_receipt_id"],
                "original_hl_allocation_preserved": original_hl_alloc is not None
                and original_hl_alloc["qty_allocated"] == 1
                and original_hl_alloc["stock_qty_before_deduction"] == 1
                and original_hl_alloc["stock_qty_after_deduction"] == 0,
                "original_stock_summary_preserved": any(
                    item["lot_code"] == "LOT-2026Q3-HL12"
                    and item["qty_at_verification"] == 1
                    and item["batch_allocated_qty"] == 1
                    for item in (original or {}).get("lot_stock_summary", [])
                ),
            },
            "new_batch_after_halt": {
                "fulfillment_receipt_id": later["fulfillment_receipt_id"],
                "status_code": later["status_code"],
                "allocation_count": later["allocation_count"],
                "order_statuses": [order["status_code"] for order in later["orders"]],
            },
        }

    def _lot_available_qty(self, warehouse_id: str, oem_part_no: str, lot_code: str) -> int:
        row = self._lot_row(warehouse_id, oem_part_no, lot_code)
        return int(row["available_qty"]) if row else -1

    def _lot_row(self, warehouse_id: str, oem_part_no: str, lot_code: str) -> dict[str, Any] | None:
        return self.repo.fetch_one(
            """
            SELECT warehouse_id, oem_part_no, lot_code, available_qty, stock_status, row_version
            FROM warehouse_stock
            WHERE warehouse_id = ? AND oem_part_no = ? AND lot_code = ?
            """,
            (warehouse_id.upper(), oem_part_no.upper(), lot_code.upper()),
        )

    def sync_warehouse_stock(
        self,
        expected_snapshot_version: int,
        updates: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        """Apply stock delta guarded by TRAP-26 optimistic locking."""
        next_ver, digest, applied = self.stock_service.commit_stock_delta(
            expected_snapshot_version=expected_snapshot_version,
            updates=updates,
        )
        return {
            "status": "COMMITTED",
            "stock_snapshot_version": next_ver,
            "stock_snapshot_digest": digest,
            "applied_rows": applied,
        }

    def publish_recall_blacklist(
        self,
        entries: Sequence[dict[str, Any]],
        issued_utc: str = "",
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """Publish defective-lot blacklist entries with TRAP-54 cycle verification and cache invalidation."""
        next_ver, digest = self.blocker_service.publish_blacklist_entries(
            entries=entries,
            issued_utc=issued_utc,
            replace_all=replace_all,
        )
        stock_ver, _ = self.stock_service.current_snapshot_meta()
        compiled = self.blocker_service.load_or_compile_index(
            config_hash=self.options.config_hash,
            stock_snapshot_version=stock_ver,
            strict_lot_blocking=bool(self.options.recall_policy.get("strict_lot_blocking", True)),
        )
        return {
            "status": "PUBLISHED",
            "blacklist_version": next_ver,
            "blacklist_digest": digest,
            "blocker_cache": compiled.summary_dict(),
            "cache_stats": self.blocker_service.cache_stats().to_dict(),
        }

    def run_dirty_drill(self) -> dict[str, Any]:
        """Execute end-to-end drill exercising TRAP-14, TRAP-43, TRAP-21, TRAP-26, and TRAP-54."""
        dirty_cases = _load_seed_json(self.options.seed_dir / "dirty_claim_cases.json")

        dup_claim = dirty_cases["conflicting_duplicate_claim"]
        parsed_dup = self.parser.parse_claim(dup_claim)
        conflict_export_path = self.options.runtime_dir / "exports" / "drill_conflicts.json"
        export_conflict_table(parsed_dup, conflict_export_path)
        dup_receipt = self.dispatch_claim(dup_claim)

        empty_receipt = self.dispatch_claim(dirty_cases["empty_hit_claim"])

        asym_probe = dirty_cases["asymmetric_link_probe"]
        self.stock_service.register_interchange_link(
            source_part=asym_probe["source_part"],
            target_part=asym_probe["target_part"],
            link_type=asym_probe["link_type"],
            bidirectional=False,
        )
        asym_report = self.stock_service.audit_bidirectional_links()
        repaired_count = self.stock_service.repair_missing_reverse_links()
        repaired_report = self.stock_service.audit_bidirectional_links()

        stock_ver, _ = self.stock_service.current_snapshot_meta()
        stale_rejected = False
        stale_message = ""
        try:
            self.sync_warehouse_stock(
                expected_snapshot_version=max(0, stock_ver - 1),
                updates=[
                    {
                        "warehouse_id": "WH-SH-01",
                        "oem_part_no": "EVB-1012-HL-L1",
                        "lot_code": "LOT-2026Q3-HL12",
                        "region_code": "EAST_CN",
                        "available_qty": 99,
                        "stock_status": "ACTIVE",
                        "lead_time_hours": 6,
                    }
                ],
            )
        except StaleStockRevisionError as err:
            stale_rejected = True
            stale_message = str(err)

        cycle_rejected = False
        cycle_path: list[str] = []
        try:
            self.publish_recall_blacklist(dirty_cases["cyclic_replacement_probe"])
        except BlockerGraphCycleError as err:
            cycle_rejected = True
            cycle_path = list(err.cycle_path)

        return {
            "conflict_attribution_drill": {
                "claim_id": dup_receipt["claim_id"],
                "conflict_count": dup_receipt["conflict_count"],
                "quarantined_count": dup_receipt["quarantined_count"],
                "conflict_export_path": str(conflict_export_path),
            },
            "empty_hit_drill": {
                "claim_id": empty_receipt["claim_id"],
                "status_code": empty_receipt["status_code"],
                "recommended_count": empty_receipt["recommended_count"],
            },
            "bidirectional_link_drill": {
                "detected_asymmetric": not asym_report.is_consistent,
                "missing_count_before_repair": len(asym_report.missing_reverse_edges),
                "repaired_edges": repaired_count,
                "consistent_after_repair": repaired_report.is_consistent,
            },
            "optimistic_lock_drill": {
                "stale_write_rejected": stale_rejected,
                "detail": stale_message,
            },
            "replacement_cycle_drill": {
                "cycle_rejected": cycle_rejected,
                "cycle_path": cycle_path,
            },
        }
