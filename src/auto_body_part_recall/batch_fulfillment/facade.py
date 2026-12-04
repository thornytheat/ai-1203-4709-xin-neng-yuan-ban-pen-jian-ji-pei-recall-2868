"""M8 batch fulfillment: recall-ranking-driven, concurrency-safe, idempotent配货回执 issuance.

Guarantees implemented here:

* Uses the existing M6 recall ranking (``engine.build_dispatch_plans``) rather than a
  parallel ranking; every allocation keeps its recall rank/score provenance.
* Inside one ``BEGIN IMMEDIATE`` SQLite transaction it re-reads live lots, re-runs M4/M5
  screening, and deducts only ACTIVE lots with sufficient real remaining quantity via a
  conditional UPDATE — concurrent main-warehouse halt/reduction can never be over-sold.
* The batch request carries an idempotency key; retries (e.g. gateway timeout) return the
  original persisted receipt and never deduct stock twice. Same key + different payload is
  rejected with ``IdempotencyKeyConflictError`` (HTTP 409).
* The receipt embeds the full allocation list and the issuance-time lot stock summary; a
  later halt of the issued batch leaves the original receipt queryable and unchanged.
* Deadline-and-kit-aware arbitration (开工时限 / 交车时限) orders issuance and records the
  basis for every contested unique batch.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Sequence

from ..storage_repo import RecallSqliteRepository
from ..warehouse_stock_sync.models import (
    LotAllocationUnavailableError,
    StockStatus,
    WarehouseLotRecord,
)
from . import arbitration as arb
from .models import (
    AllocationKind,
    AllocationRecord,
    BatchFulfillmentReceipt,
    ContentionRecord,
    Demand,
    DemandStatus,
    FulfillmentRequestError,
    FulfillmentStatus,
    FulfillmentReceiptSummary,
    IdempotencyKeyConflictError,
    OrderFulfillmentStatus,
    OrderFulfillmentReceipt,
    ArbitrationTraceEntry,
    LotStockSummary,
    lot_key,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


class BatchFulfillmentService:
    """Issues fulfillable batch allocation receipts with idempotency and deadline arbitration."""

    def __init__(self, repo: RecallSqliteRepository, engine: Any, policy: dict[str, Any] | None = None) -> None:
        self._repo = repo
        self._engine = engine
        self._policy = arb.merge_policy(policy)

    @classmethod
    def for_engine(cls, engine: Any) -> "BatchFulfillmentService":
        """Construct the service and load ``configs/fulfillment_policy.json`` when present."""
        file_policy: dict[str, Any] | None = None
        policy_path = Path(engine.options.config_dir) / "fulfillment_policy.json"
        if policy_path.is_file():
            loaded = json.loads(policy_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                file_policy = loaded
        return cls(repo=engine.repo, engine=engine, policy=file_policy)

    # ------------------------------------------------------------------ public API

    def fulfill_batch(
        self,
        request: dict[str, Any],
        *,
        idempotency_key: str = "",
        now_utc: str | None = None,
        top_k: int | None = None,
        plans: Sequence[Any] | None = None,
    ) -> dict[str, Any]:
        """Validate, arbitrate, verify live stock, deduct, and persist one batch receipt."""
        if not isinstance(request, dict):
            raise FulfillmentRequestError("Fulfillment request must be a JSON object")
        raw_orders = request.get("orders")
        if not isinstance(raw_orders, list) or not raw_orders:
            raise FulfillmentRequestError("Fulfillment request requires a non-empty 'orders' array")
        if not all(isinstance(order, dict) for order in raw_orders):
            raise FulfillmentRequestError("Every order in 'orders' must be a JSON object")

        policy = arb.merge_policy(request.get("policy") if isinstance(request.get("policy"), dict) else None, self._policy)
        key = str(
            idempotency_key
            or request.get("idempotency_key")
            or request.get("request_id")
            or request.get("batch_request_id")
            or ""
        ).strip()
        if not key:
            key = f"BF-AUTO-{uuid.uuid4().hex[:12].upper()}"
        request_hash = self._request_hash(raw_orders, key, top_k, request, policy)

        # Fast path: a completed retry (the common gateway-timeout replay) returns before any
        # recall re-run or stock action, so no duplicate audit rows or deductions are created.
        existing = self._repo.fetch_one(
            "SELECT request_hash, payload_json FROM fulfillment_receipts WHERE idempotency_key = ?",
            (key,),
        )
        if existing is not None:
            self._assert_same_request(key, str(existing["request_hash"]), request_hash)
            payload = json.loads(str(existing["payload_json"]))
            payload["idempotent_replay"] = True
            return payload

        as_of_dt = (
            arb.parse_utc(now_utc)
            or arb.parse_utc(request.get("issued_utc"))
            or arb.parse_utc(request.get("as_of_utc"))
            or datetime.now(timezone.utc)
        )
        issued_utc = arb.format_utc(as_of_dt) or _utc_now_iso()

        if plans is None:
            plan_top_k = int(top_k or request.get("top_k") or policy.get("fulfill_top_k", 50))
            plans = self._engine.build_dispatch_plans(raw_orders, top_k=max(1, plan_top_k))
        else:
            if len(plans) != len(raw_orders):
                raise FulfillmentRequestError(
                    f"Prebuilt plans count {len(plans)} does not match orders count {len(raw_orders)}"
                )

        interchange_partners = arb.build_interchange_partners(self._engine.stock_service.list_interchange_links())
        demands = arb.build_demands(
            plans=plans,
            raw_orders=raw_orders,
            as_of_dt=as_of_dt,
            policy=policy,
            interchange_partners=interchange_partners,
        )
        groups = arb.detect_and_resolve_contention(demands, policy)
        ordered_demands = sorted(
            demands,
            key=lambda demand: arb.arbitration_sort_key(demand, bool(policy.get("protect_kit_completion", True))),
        )
        for sequence, demand in enumerate(ordered_demands, start=1):
            demand.arbitration_sequence = sequence

        with self._repo.immediate_transaction() as cursor:
            raced = cursor.execute(
                "SELECT request_hash, payload_json FROM fulfillment_receipts WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            if raced is not None:
                self._assert_same_request(key, str(raced["request_hash"]), request_hash)
                payload = json.loads(str(raced["payload_json"]))
                payload["idempotent_replay"] = True
                return payload

            receipt = self._build_receipt_locked(
                cursor=cursor,
                raw_orders=raw_orders,
                plans=plans,
                demands=demands,
                ordered_demands=ordered_demands,
                groups=groups,
                policy=policy,
                key=key,
                request_hash=request_hash,
                as_of_dt=as_of_dt,
                issued_utc=issued_utc,
            )
            self._persist_receipt_locked(cursor, receipt)
        return receipt.to_dict()

    def get_receipt(self, fulfillment_receipt_id: str) -> dict[str, Any] | None:
        """Reload an immutable batch fulfillment receipt by its FR id."""
        row = self._repo.fetch_one(
            "SELECT payload_json FROM fulfillment_receipts WHERE fulfillment_receipt_id = ?",
            (str(fulfillment_receipt_id).strip().upper(),),
        )
        if row is None:
            return None
        return json.loads(str(row["payload_json"]))

    def get_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self._repo.fetch_one(
            "SELECT payload_json FROM fulfillment_receipts WHERE idempotency_key = ?",
            (str(idempotency_key).strip(),),
        )
        if row is None:
            return None
        return json.loads(str(row["payload_json"]))

    def list_receipts(self, limit: int = 20, claim_id: str = "") -> tuple[FulfillmentReceiptSummary, ...]:
        """List batch receipts newest-first, optionally filtered by a contained claim id."""
        capped = max(1, min(200, int(limit)))
        if claim_id.strip():
            rows = self._repo.fetch_all(
                """
                SELECT fr.fulfillment_receipt_id, fr.idempotency_key, fr.status_code,
                       fr.order_count, fr.allocation_count, fr.allocated_qty_total,
                       fr.stock_version_after, fr.issued_utc, fr.recorded_utc,
                       GROUP_CONCAT(fo.claim_id, '||') AS claim_ids
                FROM fulfillment_receipts fr
                JOIN fulfillment_orders fo ON fo.fulfillment_receipt_id = fr.fulfillment_receipt_id
                WHERE fr.fulfillment_receipt_id IN (
                    SELECT fulfillment_receipt_id FROM fulfillment_orders WHERE claim_id = ?
                )
                GROUP BY fr.fulfillment_receipt_id
                ORDER BY fr.recorded_utc DESC, fr.fulfillment_receipt_id DESC
                LIMIT ?
                """,
                (claim_id.strip(), capped),
            )
        else:
            rows = self._repo.fetch_all(
                """
                SELECT fr.fulfillment_receipt_id, fr.idempotency_key, fr.status_code,
                       fr.order_count, fr.allocation_count, fr.allocated_qty_total,
                       fr.stock_version_after, fr.issued_utc, fr.recorded_utc,
                       (SELECT GROUP_CONCAT(claim_id, '||') FROM fulfillment_orders fo
                         WHERE fo.fulfillment_receipt_id = fr.fulfillment_receipt_id) AS claim_ids
                FROM fulfillment_receipts fr
                ORDER BY fr.recorded_utc DESC, fr.fulfillment_receipt_id DESC
                LIMIT ?
                """,
                (capped,),
            )
        return tuple(
            FulfillmentReceiptSummary(
                fulfillment_receipt_id=str(row["fulfillment_receipt_id"]),
                idempotency_key=str(row["idempotency_key"]),
                status_code=str(row["status_code"]),
                order_count=int(row["order_count"]),
                allocation_count=int(row["allocation_count"]),
                allocated_qty_total=int(row["allocated_qty_total"]),
                stock_snapshot_version_after=int(row["stock_version_after"]),
                issued_utc=str(row["issued_utc"]),
                recorded_utc=str(row["recorded_utc"]),
                claim_ids=tuple(str(row["claim_ids"] or "").split("||")) if row["claim_ids"] else (),
            )
            for row in rows
        )

    # ------------------------------------------------------------- internal helpers

    @staticmethod
    def _assert_same_request(key: str, existing_hash: str, incoming_hash: str) -> None:
        if existing_hash != incoming_hash:
            raise IdempotencyKeyConflictError(key, existing_hash, incoming_hash)

    @staticmethod
    def _request_hash(
        raw_orders: Sequence[dict[str, Any]],
        key: str,
        top_k: int | None,
        request: dict[str, Any],
        policy: Mapping[str, Any] | dict[str, Any],
    ) -> str:
        """Canonical hash of the business request (server-generated clocks excluded)."""
        canonical = {
            "idempotency_key": key,
            "top_k": top_k or request.get("top_k"),
            "issued_utc": request.get("issued_utc") or request.get("as_of_utc") or "",
            "policy": policy,
            "orders": raw_orders,
        }
        encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]

    def _load_live_lots(self, cursor: Any, oem_parts: Sequence[str]) -> list[WarehouseLotRecord]:
        cleaned = sorted({str(part).strip().upper() for part in oem_parts if str(part).strip()})
        if not cleaned:
            return []
        placeholders = ",".join("?" for _ in cleaned)
        rows = cursor.execute(
            f"""
            SELECT warehouse_id, region_code, oem_part_no, lot_code,
                   available_qty, stock_status, lead_time_hours, row_version, updated_utc
            FROM warehouse_stock
            WHERE oem_part_no IN ({placeholders})
            ORDER BY oem_part_no, lead_time_hours, warehouse_id, lot_code
            """,
            tuple(cleaned),
        ).fetchall()
        return [
            WarehouseLotRecord(
                warehouse_id=str(row["warehouse_id"]),
                region_code=str(row["region_code"]),
                oem_part_no=str(row["oem_part_no"]),
                lot_code=str(row["lot_code"]),
                available_qty=int(row["available_qty"]),
                stock_status=StockStatus(str(row["stock_status"])),
                lead_time_hours=int(row["lead_time_hours"]),
                row_version=int(row["row_version"]),
                updated_utc=str(row["updated_utc"]),
            )
            for row in rows
        ]

    def _build_receipt_locked(
        self,
        *,
        cursor: Any,
        raw_orders: Sequence[dict[str, Any]],
        plans: Sequence[Any],
        demands: list[Demand],
        ordered_demands: list[Demand],
        groups: dict[str, dict[str, Any]],
        policy: dict[str, Any],
        key: str,
        request_hash: str,
        as_of_dt: datetime,
        issued_utc: str,
    ) -> BatchFulfillmentReceipt:
        engine = self._engine
        strict_blocking = bool(engine.options.recall_policy.get("strict_lot_blocking", True))
        block_halted = bool(engine.options.recall_policy.get("block_halted_warehouses", True))

        stock_ver_before, stock_dig_before = engine.stock_service.read_stock_meta_on_cursor(cursor)
        blacklist_ver, blacklist_dig = engine.blocker_service.current_blacklist_meta()

        # Always watch the demanded OEMs themselves: a lot blocked at plan time still needs
        # fresh re-verification so the receipt records the current halt/recall/zero reason.
        candidate_oems = sorted(
            {demand.demanded_oem for demand in demands}
            | {spec.oem_part_no for demand in demands for spec in demand.options}
        )
        live_lots = self._load_live_lots(cursor, candidate_oems)
        fresh_screening = engine.blocker_service.screen_warehouse_lots(
            lots=live_lots,
            config_hash=engine.options.config_hash,
            stock_snapshot_version=stock_ver_before,
            strict_lot_blocking=strict_blocking,
            block_halted_warehouses=block_halted,
        )

        live_lot_by_key: dict[str, WarehouseLotRecord] = {}
        for lot in live_lots:
            live_lot_by_key[lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code)] = lot

        # Resolve each plan-time option spec against the LIVE screened lots, preserving preference.
        live_options: dict[str, list[tuple[Any, tuple[WarehouseLotRecord, ...]]]] = {}
        for demand in demands:
            resolved: list[tuple[Any, tuple[WarehouseLotRecord, ...]]] = []
            for spec in demand.options:
                safe = list(fresh_screening.dispatchable_by_part.get(spec.oem_part_no, ()))
                if not safe:
                    resolved.append((spec, ()))
                    continue
                if spec.anchor_lot_key:
                    anchored = [lot for lot in safe if lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code) == spec.anchor_lot_key]
                    rest = [lot for lot in safe if lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code) != spec.anchor_lot_key]
                    safe = anchored + rest
                resolved.append((spec, tuple(safe)))
            live_options[demand.demand_key] = resolved

        lot_remaining: dict[str, int] = {}
        for lots in live_options.values():
            for _spec, lots_tuple in lots:
                for lot in lots_tuple:
                    key_lot = lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code)
                    lot_remaining.setdefault(key_lot, int(lot.available_qty))

        receipt_id = _new_id("FR")
        recorded_utc = _utc_now_iso()
        allocations: list[AllocationRecord] = []
        trace_outcomes: dict[str, dict[str, Any]] = {}
        allocated_by_lot: dict[str, int] = {}
        deduction_count_by_lot: dict[str, int] = {}
        demand_results: dict[str, dict[str, Any]] = {}

        for sequence, demand in enumerate(ordered_demands, start=1):
            need = demand.qty
            demand_allocs: list[AllocationRecord] = []
            for spec, live_lots_tuple in live_options[demand.demand_key]:
                for lot in live_lots_tuple:
                    lkey = lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code)
                    remaining = lot_remaining.get(lkey, 0)
                    if remaining <= 0:
                        continue
                    take = min(need, remaining)
                    try:
                        before_qty, after_qty, row_ver_after, status_after = engine.stock_service.deduct_allocation_on_cursor(
                            cursor,
                            warehouse_id=lot.warehouse_id,
                            oem_part_no=lot.oem_part_no,
                            lot_code=lot.lot_code,
                            qty=take,
                            now_iso=issued_utc,
                        )
                    except LotAllocationUnavailableError:
                        # Concurrent halt/reduction or a raced deduction invalidated this lot; try next option.
                        lot_remaining[lkey] = 0
                        continue

                    lot_remaining[lkey] = after_qty
                    allocated_by_lot[lkey] = allocated_by_lot.get(lkey, 0) + take
                    deduction_count_by_lot[lkey] = deduction_count_by_lot.get(lkey, 0) + 1
                    eta_dt = as_of_dt + timedelta(hours=int(lot.lead_time_hours))
                    used_anchor = spec.anchor_lot_key == lkey
                    if spec.kind == AllocationKind.EXACT_RANKED_LOT and used_anchor:
                        kind = AllocationKind.EXACT_RANKED_LOT.value
                        code = "EXACT_RECALL_RANKED_LOT_ALLOCATED"
                        basis = (
                            f"采用现有 M6 召回排序第 {spec.rank_position if spec.rank_position is not None else '-'} 位、"
                            f"融合分 {spec.recall_score if spec.recall_score is not None else '-'} 的原厂件 "
                            f"{demand.demanded_oem} 首选批次 {lot.lot_code}@{lot.warehouse_id}；"
                            f"仲裁序列 #{sequence}（{demand.arbitration_tier}），按 "
                            f"开工 {demand.work_start_deadline_utc}/交车 {demand.delivery_deadline_utc} 时限裁定先发"
                        )
                    elif spec.kind == AllocationKind.EXACT_RANKED_LOT:
                        kind = AllocationKind.EXACT_FALLBACK_LOT.value
                        code = "EXACT_LOT_FALLBACK_AFTER_LIVE_VERIFY"
                        basis = (
                            f"M6 首选批次在出单事务内核验已无足额实余（并发停发/减库存或本批先占），"
                            f"改选同件号仍可发的最快安全批次 {lot.lot_code}@{lot.warehouse_id}（lead={lot.lead_time_hours}h）；"
                            f"召回位次 {spec.rank_position}"
                        )
                    elif spec.kind == AllocationKind.RECALL_REPLACEMENT:
                        kind = AllocationKind.RECALL_REPLACEMENT.value
                        code = "VERIFIED_RECALL_REPLACEMENT_ALLOCATED"
                        basis = (
                            f"原需求 {demand.demanded_oem} 命中缺陷/停发阻断，按 M5 召回替代排序（M6 位次 "
                            f"{spec.rank_position}，分 {spec.recall_score}）配发已核验替代件 {lot.oem_part_no} "
                            f"{lot.lot_code}@{lot.warehouse_id}"
                        )
                    else:
                        kind = AllocationKind.INTERCHANGE_FALLBACK.value
                        code = "BIDIRECTIONAL_INTERCHANGE_FALLBACK_ALLOCATED"
                        basis = (
                            f"按 M4 双向 INTERCHANGE 核验边，以互换件 {lot.oem_part_no} "
                            f"{lot.lot_code}@{lot.warehouse_id} 兑现需求 {demand.demanded_oem}（M6 位次 {spec.rank_position}）"
                        )

                    record = AllocationRecord(
                        allocation_id=_new_id("AL"),
                        fulfillment_receipt_id=receipt_id,
                        claim_id=demand.claim_id,
                        order_index=demand.order_index,
                        line_id=demand.line_id,
                        demand_key=demand.demand_key,
                        demanded_oem_part_no=demand.demanded_oem,
                        allocated_oem_part_no=lot.oem_part_no,
                        substitution=lot.oem_part_no != demand.demanded_oem,
                        allocation_kind=kind,
                        recall_rank_position=spec.rank_position,
                        recall_final_score=round(float(spec.recall_score), 6) if spec.recall_score is not None else None,
                        arbitration_sequence=sequence,
                        arbitration_tier=demand.arbitration_tier,
                        warehouse_id=lot.warehouse_id,
                        lot_code=lot.lot_code,
                        region_code=lot.region_code,
                        qty_allocated=take,
                        lead_time_hours=int(lot.lead_time_hours),
                        issued_utc=issued_utc,
                        eta_utc=arb.format_utc(eta_dt) or issued_utc,
                        stock_status_at_issue=lot.stock_status.value,
                        stock_qty_before_deduction=before_qty,
                        stock_qty_after_deduction=after_qty,
                        lot_qty_at_verification=int(lot.available_qty),
                        lot_row_version_before=int(lot.row_version),
                        lot_row_version_after=row_ver_after,
                        decision_code=code,
                        decision_basis=basis,
                    )
                    allocations.append(record)
                    demand_allocs.append(record)
                    need -= take
                    if need == 0:
                        break
                if need == 0:
                    break

            allocated_qty = demand.qty - need
            if need == 0:
                status = DemandStatus.FULFILLED.value
                reason_code = "LIVE_REMAINDER_ALLOCATED"
                detail = f"需求 {demand.qty} 件已按召回排序从仍可发实余全额配发"
            elif allocated_qty > 0:
                status = DemandStatus.PARTIAL.value
                reason_code = "INSUFFICIENT_LIVE_REMAINDER"
                detail = f"实余仅兑现 {allocated_qty}/{demand.qty}，缺口 {need}"
            else:
                status = DemandStatus.UNFULFILLED.value
                reason_code, detail = self._describe_unmet_demand(demand, fresh_screening, allocated_by_lot, groups)

            demand_results[demand.demand_key] = {
                "demand": demand,
                "status": status,
                "allocated_qty": allocated_qty,
                "unmet_qty": need,
                "reason_code": reason_code,
                "detail": detail,
                "allocations": demand_allocs,
            }
            trace_outcomes[demand.demand_key] = {
                "outcome_status": status,
                "allocated_qty": allocated_qty,
                "unmet_qty": need,
                "outcome_reason_code": reason_code,
                "outcome_detail": detail,
            }

        stock_ver_after, stock_dig_after = engine.stock_service.advance_snapshot_version_on_cursor(cursor, issued_utc)

        # Contention records annotated with the actual allocation outcomes.
        contentions = self._build_contention_records(
            groups=groups,
            demands=demands,
            allocations=allocations,
            live_lot_by_key=live_lot_by_key,
            policy=policy,
        )

        # Immutable issuance-time stock summary for every candidate lot touched by screening.
        lot_summaries: list[LotStockSummary] = []
        touched_keys = set(allocated_by_lot)
        final_rows: dict[str, dict[str, Any]] = {}
        if touched_keys:
            placeholders = ",".join("?" for _ in touched_keys)
            final_rows = {
                str(row["warehouse_id"]) + "|" + str(row["oem_part_no"]) + "|" + str(row["lot_code"]): dict(row)
                for row in cursor.execute(
                    f"""
                    SELECT warehouse_id, oem_part_no, lot_code, available_qty, stock_status, row_version
                    FROM warehouse_stock
                    WHERE warehouse_id || '|' || oem_part_no || '|' || lot_code IN ({placeholders})
                    """,
                    tuple(touched_keys),
                ).fetchall()
            }
        for lot in live_lots:
            lkey = lot_key(lot.warehouse_id, lot.oem_part_no, lot.lot_code)
            batch_qty = allocated_by_lot.get(lkey, 0)
            final = final_rows.get(lkey)
            lot_summaries.append(
                LotStockSummary(
                    lot_key=lkey,
                    warehouse_id=lot.warehouse_id,
                    oem_part_no=lot.oem_part_no,
                    lot_code=lot.lot_code,
                    region_code=lot.region_code,
                    stock_status_at_issue=lot.stock_status.value,
                    qty_at_verification=int(lot.available_qty),
                    qty_before_batch_deduction=int(lot.available_qty),
                    qty_after_batch_deduction=int(final["available_qty"]) if final is not None else int(lot.available_qty) - batch_qty,
                    batch_allocated_qty=batch_qty,
                    row_version_before=int(lot.row_version),
                    row_version_after=int(final["row_version"]) if final is not None else int(lot.row_version) + deduction_count_by_lot.get(lkey, 0),
                    lead_time_hours=int(lot.lead_time_hours),
                )
            )
        lot_summaries.sort(key=lambda item: (item.oem_part_no, item.warehouse_id, item.lot_code))

        trace_entries = self._build_trace_entries(ordered_demands, trace_outcomes)
        order_receipts = self._build_order_receipts(
            raw_orders=raw_orders,
            plans=plans,
            demands=demands,
            demand_results=demand_results,
            allocations=allocations,
        )

        total_allocated_qty = sum(record.qty_allocated for record in allocations)
        fulfilled_count = sum(1 for result in demand_results.values() if result["status"] == DemandStatus.FULFILLED.value)
        unfulfilled_count = sum(1 for result in demand_results.values() if result["status"] == DemandStatus.UNFULFILLED.value)
        if unfulfilled_count == 0 and fulfilled_count == len(demands):
            status_code = FulfillmentStatus.ISSUED.value
        elif allocations:
            status_code = FulfillmentStatus.PARTIALLY_ISSUED.value
        else:
            status_code = FulfillmentStatus.NOT_ISSUED.value

        basis = self._build_batch_basis(
            policy=policy,
            status_code=status_code,
            contentions=contentions,
            demand_results=demand_results,
            stock_ver_before=stock_ver_before,
            stock_ver_after=stock_ver_after,
        )

        return BatchFulfillmentReceipt(
            fulfillment_receipt_id=receipt_id,
            idempotency_key=key,
            request_hash=request_hash,
            policy_version=str(policy.get("policy_version", arb.POLICY_VERSION)),
            arbitration_policy=str(policy.get("arbitration_policy", arb.ARBITRATION_POLICY_NAME)),
            status_code=status_code,
            issued_utc=issued_utc,
            as_of_utc=issued_utc,
            recorded_utc=recorded_utc,
            order_count=len(raw_orders),
            demand_count=len(demands),
            allocation_count=len(allocations),
            allocated_qty_total=total_allocated_qty,
            fully_fulfilled_demand_count=fulfilled_count,
            unfulfilled_demand_count=unfulfilled_count,
            stock_snapshot_version_before=stock_ver_before,
            stock_snapshot_version_after=stock_ver_after,
            stock_snapshot_digest_before=stock_dig_before,
            stock_snapshot_digest_after=stock_dig_after,
            blacklist_version=blacklist_ver,
            blacklist_digest=blacklist_dig,
            config_hash=engine.options.config_hash,
            orders=tuple(order_receipts),
            allocations=tuple(allocations),
            contentions=tuple(contentions),
            arbitration_trace=tuple(trace_entries),
            lot_stock_summary=tuple(lot_summaries),
            decision_basis=tuple(basis),
        )

    def _describe_unmet_demand(
        self,
        demand: Demand,
        fresh_screening: Any,
        allocated_by_lot: dict[str, int],
        groups: dict[str, dict[str, Any]],
    ) -> tuple[str, str]:
        """Explain why a demand received no stock at issuance time."""
        target_oems = [spec.oem_part_no for spec in demand.options]
        blocked_codes: list[str] = []
        for event in fresh_screening.blocked_events:
            if event.oem_part_no in set(target_oems) or event.oem_part_no == demand.demanded_oem:
                blocked_codes.append(f"{event.block_code}:{event.oem_part_no}/{event.lot_code}@{event.warehouse_id}")
        touched_contested = [
            group for group in groups.values()
            if demand.demand_key in group.get("competitor_keys", []) and group.get("is_scarce")
        ]
        consumed_elsewhere = any(allocated_by_lot.get(group["lot_key"], 0) > 0 for group in touched_contested)

        if demand.options and consumed_elsewhere:
            winner = ""
            for group in touched_contested:
                winner_key = group.get("resolved_winner_key", "")
                winner_demand = next((d for d in group["competitor_demands"] if d.demand_key == winner_key), None)
                if winner_demand is not None:
                    winner = f"{winner_demand.claim_id}/{winner_demand.line_id}"
            return (
                "SCARCE_BATCH_ALLOCATED_TO_HIGHER_PRIORITY",
                f"唯一/紧缺批次在仲裁中优先供齐套与更早交车时限的单据（获胜方 {winner or '更高优先级单据'}），"
                f"本单 {demand.claim_id}/{demand.line_id} 未取得实余，需等待补货或替代件",
            )
        if blocked_codes:
            return (
                "NO_SHIPPABLE_STOCK_AFTER_LIVE_VERIFY",
                "出单事务内复核无可发实余：" + "；".join(sorted(set(blocked_codes))[:4]),
            )
        if not demand.options:
            return (
                "NO_RANKED_FULFILLMENT_OPTION",
                f"现有召回排序与仓配/阻断核验均未为 {demand.demanded_oem} 提供可发批次",
            )
        return ("INSUFFICIENT_LIVE_REMAINDER", "候选批次实余在核验时已耗尽")

    def _build_contention_records(
        self,
        *,
        groups: dict[str, dict[str, Any]],
        demands: list[Demand],
        allocations: Sequence[AllocationRecord],
        live_lot_by_key: dict[str, WarehouseLotRecord],
        policy: dict[str, Any],
    ) -> list[ContentionRecord]:
        records: list[ContentionRecord] = []
        allocs_by_lot: dict[str, list[AllocationRecord]] = {}
        for record in allocations:
            allocs_by_lot.setdefault(lot_key(record.warehouse_id, record.allocated_oem_part_no, record.lot_code), []).append(record)

        for key, group in sorted(groups.items()):
            if not group.get("is_scarce"):
                continue
            lot = live_lot_by_key.get(key)
            lot_qty = int(lot.available_qty) if lot is not None else int(group["plan_qty"])
            lot_allocs = allocs_by_lot.get(key, [])
            winner_keys = tuple(sorted({a.demand_key for a in lot_allocs}))
            winner_claim_ids = tuple(sorted({a.claim_id for a in lot_allocs}))
            competitor_keys = tuple(group["competitor_keys"])
            loser_keys = tuple(k for k in competitor_keys if k not in winner_keys)
            winner_demand = next((d for d in group["competitor_demands"] if d.demand_key == group.get("resolved_winner_key")), None)
            protect = bool(policy.get("protect_kit_completion", True))
            other_competitors = [d for d in group["competitor_demands"] if winner_demand is not None and d.demand_key != winner_demand.demand_key]
            if winner_demand is not None and protect and winner_demand.kit_size > 1:
                code = "KIT_ON_TIME_COMPLETION_DELIVERY_DEADLINE_PRIORITY"
                loser_desc = "；".join(
                    f"{d.claim_id}/{d.line_id}（{'可单独开工' if d.independent_start else '齐套件'}，"
                    f"开工 {d.work_start_deadline_utc}，交车 {d.delivery_deadline_utc}）"
                    for d in other_competitors
                ) or "无"
                basis = (
                    f"按开工/交车双时限仲裁：批次 {key} 核验实余 {lot_qty}，{len(group['competitor_demands'])} 张单合计需求 "
                    f"{group['total_demand_qty']}；齐套件 {winner_demand.claim_id}（{winner_demand.kit_size} 行，"
                    f"交车截止 {winner_demand.delivery_deadline_utc}，开工截止 {winner_demand.work_start_deadline_utc}）"
                    f"若失去该唯一批次将无法按期齐套交车，故优先配发；竞争方 {loser_desc} 顺延并登记缺口/补货"
                )
            else:
                code = "DEADLINE_AND_RECALL_RANK_PRIORITY"
                basis = (
                    f"按交车/开工时限、急配等级与 M6 召回位次排序裁定 {key} 的配发顺序；"
                    f"获胜方 {', '.join(winner_claim_ids) or '无'}，核验实余 {lot_qty}，竞争需求合计 {group['total_demand_qty']}"
                )
            records.append(
                ContentionRecord(
                    contention_id=_new_id("CT"),
                    lot_key=key,
                    warehouse_id=group["warehouse_id"],
                    oem_part_no=group["oem_part_no"],
                    lot_code=group["lot_code"],
                    live_remaining_qty=lot_qty,
                    total_demand_qty=int(group["total_demand_qty"]),
                    competing_demands=tuple(
                        {
                            "demand_key": d.demand_key,
                            "claim_id": d.claim_id,
                            "line_id": d.line_id,
                            "oem_part_no": d.demanded_oem,
                            "qty": d.qty,
                            "independent_start": d.independent_start,
                            "kit_size": d.kit_size,
                            "work_start_deadline_utc": d.work_start_deadline_utc,
                            "delivery_deadline_utc": d.delivery_deadline_utc,
                            "recall_rank_position": d.best_rank_position,
                        }
                        for d in group["competitor_demands"]
                    ),
                    winner_demand_keys=winner_keys or (group.get("resolved_winner_key", ""),),
                    winner_claim_ids=winner_claim_ids,
                    loser_demand_keys=loser_keys,
                    resolution_code=code,
                    resolution_basis=basis,
                )
            )
        return records

    def _build_trace_entries(
        self,
        ordered_demands: Sequence[Demand],
        outcomes: dict[str, dict[str, Any]],
    ) -> tuple[ArbitrationTraceEntry, ...]:
        entries: list[ArbitrationTraceEntry] = []
        for sequence, demand in enumerate(ordered_demands, start=1):
            outcome = outcomes.get(demand.demand_key, {})
            entries.append(
                ArbitrationTraceEntry(
                    sequence=sequence,
                    demand_key=demand.demand_key,
                    claim_id=demand.claim_id,
                    order_index=demand.order_index,
                    line_id=demand.line_id,
                    demanded_oem_part_no=demand.demanded_oem,
                    independent_start=demand.independent_start,
                    kit_id=demand.kit_id,
                    kit_size=demand.kit_size,
                    urgency_tier=demand.urgency_tier,
                    work_start_deadline_utc=demand.work_start_deadline_utc,
                    delivery_deadline_utc=demand.delivery_deadline_utc,
                    arbitration_tier=demand.arbitration_tier,
                    recall_rank_position=demand.best_rank_position,
                    recall_final_score=round(float(demand.best_recall_score), 6) if demand.best_recall_score is not None else None,
                    priority_reason=demand.priority_reason,
                    outcome_status=str(outcome.get("outcome_status", DemandStatus.UNFULFILLED.value)),
                    allocated_qty=int(outcome.get("allocated_qty", 0)),
                    unmet_qty=int(outcome.get("unmet_qty", demand.qty)),
                    outcome_reason_code=str(outcome.get("outcome_reason_code", "")),
                    outcome_detail=str(outcome.get("outcome_detail", "")),
                )
            )
        return tuple(entries)

    def _build_order_receipts(
        self,
        *,
        raw_orders: Sequence[dict[str, Any]],
        plans: Sequence[Any],
        demands: Sequence[Demand],
        demand_results: dict[str, dict[str, Any]],
        allocations: Sequence[AllocationRecord],
    ) -> tuple[OrderFulfillmentReceipt, ...]:
        receipts: list[OrderFulfillmentReceipt] = []
        for order_index, (raw_order, plan) in enumerate(zip(raw_orders, plans)):
            order_demands = [d for d in demands if d.order_index == order_index]
            order_allocs = [a for a in allocations if a.order_index == order_index]
            bundle = plan.bundle
            if not order_demands:
                receipts.append(
                    OrderFulfillmentReceipt(
                        claim_id=bundle.claim_id,
                        order_index=order_index,
                        vin=bundle.vin_meta.normalized_vin,
                        region_code=bundle.region_code,
                        urgency_tier=bundle.urgency_tier,
                        recall_receipt_id=getattr(plan.recall_receipt, "receipt_id", "") or "",
                        kit_id=str(raw_order.get("kit_id") or bundle.claim_id),
                        kit_line_count=0,
                        kit_complete=False,
                        status_code=OrderFulfillmentStatus.REJECTED.value,
                        work_start_deadline_utc=_first_deadline(raw_order, ("work_start_deadline_utc", "work_start_utc")),
                        delivery_deadline_utc=_first_deadline(raw_order, ("delivery_deadline_utc", "delivery_utc")),
                        demanded_line_count=0,
                        allocated_line_count=0,
                        allocated_qty_total=0,
                        demands=(),
                        blocked_events=tuple(evt.to_dict() for evt in plan.screening.blocked_events),
                        decision_basis=("定损单无有效损伤行，未生成配货需求（脏数据已在 M1 隔离/仲裁）",),
                    )
                )
                continue

            statuses = [demand_results[d.demand_key]["status"] for d in order_demands]
            allocated_lines = sum(1 for d in order_demands if demand_results[d.demand_key]["allocated_qty"] > 0)
            allocated_qty_total = sum(a.qty_allocated for a in order_allocs)
            kit_complete = all(status == DemandStatus.FULFILLED.value for status in statuses)
            if all(status == DemandStatus.UNFULFILLED.value for status in statuses):
                status_code = OrderFulfillmentStatus.UNFULFILLED.value
            elif kit_complete:
                status_code = OrderFulfillmentStatus.ISSUED.value
            else:
                status_code = OrderFulfillmentStatus.PARTIAL.value

            demand_dicts = []
            basis: list[str] = []
            for demand in order_demands:
                result = demand_results[demand.demand_key]
                demand_dicts.append(
                    {
                        "demand_key": demand.demand_key,
                        "line_id": demand.line_id,
                        "oem_part_no": demand.demanded_oem,
                        "qty": demand.qty,
                        "independent_start": demand.independent_start,
                        "kit_id": demand.kit_id,
                        "work_start_deadline_utc": demand.work_start_deadline_utc,
                        "delivery_deadline_utc": demand.delivery_deadline_utc,
                        "arbitration_tier": demand.arbitration_tier,
                        "recall_rank_position": demand.best_rank_position,
                        "status_code": result["status"],
                        "allocated_qty": result["allocated_qty"],
                        "unmet_qty": result["unmet_qty"],
                        "reason_code": result["reason_code"],
                        "detail": result["detail"],
                        "allocation_ids": [a.allocation_id for a in result["allocations"]],
                    }
                )
                basis.append(f"{demand.line_id} {demand.demanded_oem}: {result['detail']}（仲裁：{demand.priority_reason}）")
            if kit_complete and len(order_demands) > 1:
                basis.append(
                    f"齐套判定：本单 {len(order_demands)} 个损伤行全部按实余配发，满足交车时限 "
                    f"{order_demands[0].delivery_deadline_utc} 的齐套要求"
                )
            elif not kit_complete:
                basis.append("齐套判定：存在未全额兑现行，本单按 PARTIAL/UNFULFILLED 出回执，缺口与依据如实登记，不承诺无实余的批次")

            receipts.append(
                OrderFulfillmentReceipt(
                    claim_id=bundle.claim_id,
                    order_index=order_index,
                    vin=bundle.vin_meta.normalized_vin,
                    region_code=bundle.region_code,
                    urgency_tier=bundle.urgency_tier,
                    recall_receipt_id=getattr(plan.recall_receipt, "receipt_id", "") or "",
                    kit_id=demand_dicts[0]["kit_id"],
                    kit_line_count=len(order_demands),
                    kit_complete=kit_complete,
                    status_code=status_code,
                    work_start_deadline_utc=order_demands[0].work_start_deadline_utc,
                    delivery_deadline_utc=order_demands[0].delivery_deadline_utc,
                    demanded_line_count=len(order_demands),
                    allocated_line_count=allocated_lines,
                    allocated_qty_total=allocated_qty_total,
                    demands=tuple(demand_dicts),
                    blocked_events=tuple(evt.to_dict() for evt in plan.screening.blocked_events),
                    decision_basis=tuple(basis),
                )
            )
        return tuple(receipts)

    @staticmethod
    def _build_batch_basis(
        *,
        policy: dict[str, Any],
        status_code: str,
        contentions: Sequence[ContentionRecord],
        demand_results: dict[str, dict[str, Any]],
        stock_ver_before: int,
        stock_ver_after: int,
    ) -> list[str]:
        basis = [
            f"仲裁策略 {policy.get('arbitration_policy')}（版本 {policy.get('policy_version')}）："
            "复用 M6 三路融合召回排序确定候选件与批次偏好；可单独开工件按开工时限越早越先，"
            "多件定损单按交车时限与齐套完整性保护；同一唯一批次竞争时按 齐套保护→交车时限→开工时限→急配等级→召回位次→业务键 裁定。",
            f"出单核验在单一 BEGIN IMMEDIATE 写事务内重读仓配实余（stock v{stock_ver_before}），"
            "M4/M5 重新核验停发与缺陷黑名单，条件扣减仅认 ACTIVE 且 available_qty≥需求 的实余；"
            f"扣减后库存快照推进至 v{stock_ver_after}。",
        ]
        for contention in contentions:
            basis.append(f"批次竞争裁定：{contention.resolution_basis}")
        for result in demand_results.values():
            if result["status"] != DemandStatus.FULFILLED.value:
                demand = result["demand"]
                basis.append(
                    f"未兑现登记：{demand.claim_id}/{demand.line_id} {demand.demanded_oem} -> "
                    f"{result['reason_code']}（{result['detail']}）；原回执永久保留本次裁定与库存摘要，后续补货/停发不回改。"
                )
        if status_code == FulfillmentStatus.ISSUED.value:
            basis.append("本批次全部需求均已按可发实余出具配货，回执中的批次/数量/ETA 可直接执行。")
        else:
            basis.append("本批次含未能全额兑现的需求，回执按实出具 PARTIAL/NOT_ISSUED 配货回执；已扣库部分幂等可查，缺口不得虚报发货。")
        return basis

    def _persist_receipt_locked(self, cursor: Any, receipt: BatchFulfillmentReceipt) -> None:
        payload_json = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
        cursor.execute(
            """
            INSERT INTO fulfillment_receipts (
                fulfillment_receipt_id, idempotency_key, request_hash, policy_version,
                status_code, order_count, demand_count, allocation_count, allocated_qty_total,
                stock_version_before, stock_version_after, blacklist_version,
                issued_utc, recorded_utc, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.fulfillment_receipt_id,
                receipt.idempotency_key,
                receipt.request_hash,
                receipt.policy_version,
                receipt.status_code,
                receipt.order_count,
                receipt.demand_count,
                receipt.allocation_count,
                receipt.allocated_qty_total,
                receipt.stock_snapshot_version_before,
                receipt.stock_snapshot_version_after,
                receipt.blacklist_version,
                receipt.issued_utc,
                receipt.recorded_utc,
                payload_json,
            ),
        )
        for order in receipt.orders:
            cursor.execute(
                """
                INSERT INTO fulfillment_orders (
                    fulfillment_receipt_id, claim_id, order_index, order_status, kit_complete
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    receipt.fulfillment_receipt_id,
                    order.claim_id,
                    order.order_index,
                    order.status_code,
                    1 if order.kit_complete else 0,
                ),
            )


def _first_deadline(raw_order: Mapping[str, Any], aliases: Sequence[str]) -> str | None:
    for alias in aliases:
        value = raw_order.get(alias)
        if value not in (None, ""):
            return str(value)
    return None
