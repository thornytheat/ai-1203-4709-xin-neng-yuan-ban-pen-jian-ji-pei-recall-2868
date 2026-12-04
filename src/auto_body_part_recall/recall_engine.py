"""End-to-end EV body-and-paint part multi-channel recall and defective-lot blocking orchestrator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from .claim_fulfill_audit import ClaimFulfillAuditService
from .defect_cooccur_recall import CooccurQuerySpec, DefectCooccurRecallEngine
from .env_options import EngineRuntimeOptions, load_runtime_options
from .oem_lexical_recall import OemLexicalRecallEngine, RecallStatus
from .recall_lot_blocker import BlockerGraphCycleError, RecallLotBlockerService
from .storage_repo import RecallSqliteRepository
from .urgency_rank_merger import UrgencyRankMerger
from .vin_damage_parser import VinDamageParser, export_conflict_table
from .warehouse_stock_sync import StaleStockRevisionError, WarehouseStockSyncService


def _load_seed_json(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"Seed fixture missing: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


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

    def dispatch_batch(
        self,
        raw_claims: Sequence[dict[str, Any]],
        top_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute multi-claim dispatch while preserving strict TRAP-53 single-vs-batch score invariance."""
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
        receipts_out: list[dict[str, Any]] = []

        for bundle, cooccur_hits in zip(parsed_bundles, cooccur_batch_results):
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

            receipt = self.audit_service.record_dispatch(
                bundle=bundle,
                status_code=status_code,
                stock_snapshot_version=stock_version,
                stock_snapshot_digest=stock_digest,
                config_hash=self.options.config_hash,
                screening=screening,
                merge_outcome=merge_outcome,
            )
            payload = receipt.to_dict()
            payload["channel_counts"] = merge_outcome.channel_counts
            payload["vin_validation"] = bundle.vin_meta.to_dict()
            receipts_out.append(payload)

        return receipts_out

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
