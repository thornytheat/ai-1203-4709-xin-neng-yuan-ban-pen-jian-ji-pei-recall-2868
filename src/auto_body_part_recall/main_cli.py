"""Command-line entry point for EV collision body-and-paint part recall and dispatch auditing."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .api_gateway import start_http_server
from .health_probe import build_diagnostics_payload
from .recall_engine import AutoBodyPartRecallEngine


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto-body-part-recall",
        description="EV body-and-paint urgent part multi-channel recall and defective-lot blocker CLI",
    )
    parser.add_argument("--config-dir", default=None, help="Override JSON configs directory")
    parser.add_argument("--seed-dir", default=None, help="Override sample_data seed directory")
    parser.add_argument("--runtime-dir", default=None, help="Override runtime/exports directory")
    parser.add_argument("--db-path", default=None, help="Override SQLite WAL database file path")

    subparsers = parser.add_subparsers(dest="command", required=True)

    serve_cmd = subparsers.add_parser("serve", help="Run ThreadingHTTPServer JSON API")
    serve_cmd.add_argument("--host", default=None, help="Bind host address")
    serve_cmd.add_argument("--port", type=int, default=None, help="Bind port number")

    dispatch_cmd = subparsers.add_parser("dispatch", help="Dispatch urgent parts for a single claim")
    dispatch_cmd.add_argument("--claim-file", default=None, help="JSON file containing a single claim object")
    dispatch_cmd.add_argument("--claim-id", default="CLM-CLI-001", help="Claim identifier")
    dispatch_cmd.add_argument("--vin", default="LNBSCU3H9RT104821", help="17-character EV VIN")
    dispatch_cmd.add_argument("--platform", default="", help="Optional platform override")
    dispatch_cmd.add_argument("--region", default="EAST_CN", help="Dispatch region code")
    dispatch_cmd.add_argument("--urgency", default="CRITICAL_IMMOBILIZED", help="Urgency tier")
    dispatch_cmd.add_argument("--oem", default="EVB-1010-FB-01", help="Damaged OEM part number")
    dispatch_cmd.add_argument("--part-text", default="前保险杠蒙皮总成", help="Damaged part description")
    dispatch_cmd.add_argument("--panel-side", default="FRONT_CENTER", help="Collision panel zone")
    dispatch_cmd.add_argument("--top-k", type=int, default=10, help="Maximum returned dispatch items")

    batch_cmd = subparsers.add_parser("batch-dispatch", help="Dispatch multiple claims from a JSON array file")
    batch_cmd.add_argument("--input-file", required=True, help="Path to JSON array of claim orders")
    batch_cmd.add_argument("--top-k", type=int, default=10, help="Maximum returned items per claim")

    fulfill_cmd = subparsers.add_parser(
        "fulfill-batch",
        aliases=["batch-fulfill"],
        help="Issue idempotent fulfillable batch allocation receipts (M8)",
    )
    fulfill_cmd.add_argument(
        "--input-file", required=True,
        help="Path to a fulfillment request object ({idempotency_key, issued_utc, orders}) or a JSON array of orders",
    )
    fulfill_cmd.add_argument("--idempotency-key", default="", help="Override/set the gateway idempotency key")
    fulfill_cmd.add_argument("--now-utc", default=None, help="Override issuance clock (ISO-8601 UTC) for deterministic runs")
    fulfill_cmd.add_argument("--top-k", type=int, default=None, help="Maximum recall candidates per claim")
    fulfill_cmd.add_argument(
        "--stock-setup-file", default=None,
        help="Optional JSON stock-update list applied with the current snapshot version before issuance",
    )

    fulfill_receipt_cmd = subparsers.add_parser("fulfill-receipt", help="Query a persisted M8 fulfillment receipt")
    fulfill_receipt_cmd.add_argument("--receipt-id", default="", help="Fulfillment receipt id (FR-...)")
    fulfill_receipt_cmd.add_argument("--idempotency-key", default="", help="Idempotency key used at issuance")
    fulfill_receipt_cmd.add_argument("--limit", type=int, default=20, help="Maximum summaries when listing")
    fulfill_receipt_cmd.add_argument("--claim-id", default="", help="Optional claim id filter when listing")

    subparsers.add_parser(
        "fulfill-drill",
        help="Drill scarce-batch arbitration, idempotent retry, live halt/reduce, and immutable receipt lookup",
    )

    stock_cmd = subparsers.add_parser("sync-stock", help="Commit warehouse stock updates with optimistic lock")
    stock_cmd.add_argument("--expected-version", type=int, required=True, help="Expected stock snapshot version")
    stock_cmd.add_argument("--updates-file", required=True, help="JSON file containing stock update list")

    recall_cmd = subparsers.add_parser("publish-recall", help="Publish manufacturer defective-lot blacklist")
    recall_cmd.add_argument("--blacklist-file", required=True, help="JSON file containing blocked_lots entries")
    recall_cmd.add_argument("--replace-all", action="store_true", help="Replace all existing blacklist entries")

    subparsers.add_parser("drill-dirty", help="Run dirty-data, conflict, cycle, link, and stale-lock drill")

    audit_cmd = subparsers.add_parser("audit-trail", help="Inspect diagnostics, recent receipts, or export archive")
    audit_cmd.add_argument("--limit", type=int, default=20, help="Maximum receipt summaries to list")
    audit_cmd.add_argument("--claim-id", default="", help="Optional claim ID filter")
    audit_cmd.add_argument("--export-archive", action="store_true", help="Atomically write JSON audit archive")

    return parser


def run_cli(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments, dispatch requested operation, and emit structured JSON output."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    engine = AutoBodyPartRecallEngine.from_paths(
        config_dir=args.config_dir,
        seed_dir=args.seed_dir,
        runtime_dir=args.runtime_dir,
        db_path=args.db_path,
    )

    if args.command == "serve":
        bind_host = args.host or engine.options.host
        bind_port = args.port or engine.options.port
        server = start_http_server(engine, host=bind_host, port=bind_port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    if args.command == "dispatch":
        if args.claim_file:
            claim_payload = json.loads(Path(args.claim_file).read_text(encoding="utf-8"))
        else:
            claim_payload = {
                "claim_id": args.claim_id,
                "vin": args.vin,
                "platform_code": args.platform,
                "region_code": args.region,
                "urgency_tier": args.urgency,
                "cutoff_utc": engine.options.default_cutoff_utc(),
                "dispatcher_id": "CLI-OPERATOR",
                "damage_lines": [
                    {
                        "line_id": "LN-01",
                        "oem_part_no": args.oem,
                        "part_text": args.part_text,
                        "panel_side": args.panel_side,
                        "paint_code": "PEARL_WHITE",
                        "damage_level": "REPLACE",
                        "qty": 1,
                        "inspector_rank": 3,
                    }
                ],
            }
        _emit_json(engine.dispatch_claim(claim_payload, top_k=args.top_k))
        return 0

    if args.command == "batch-dispatch":
        claims_list = json.loads(Path(args.input_file).read_text(encoding="utf-8"))
        if not isinstance(claims_list, list):
            raise ValueError("Batch input file must contain a JSON array of claims")
        receipts = engine.dispatch_batch(claims_list, top_k=args.top_k)
        _emit_json({"count": len(receipts), "receipts": receipts})
        return 0

    if args.command in ("fulfill-batch", "batch-fulfill"):
        raw_doc = json.loads(Path(args.input_file).read_text(encoding="utf-8"))
        if isinstance(raw_doc, list):
            fulfill_request: dict[str, Any] = {"orders": raw_doc}
        elif isinstance(raw_doc, dict):
            fulfill_request = raw_doc
        else:
            raise ValueError("Fulfill input file must contain a JSON object or array")
        if args.idempotency_key:
            fulfill_request["idempotency_key"] = args.idempotency_key
        if args.stock_setup_file:
            setup_updates = json.loads(Path(args.stock_setup_file).read_text(encoding="utf-8"))
            if not isinstance(setup_updates, list):
                raise ValueError("Stock setup file must contain a JSON array of stock updates")
            current_ver, _ = engine.stock_service.current_snapshot_meta()
            setup_result = engine.sync_warehouse_stock(
                expected_snapshot_version=current_ver,
                updates=setup_updates,
            )
            fulfill_request["_stock_setup"] = setup_result
        receipt = engine.fulfill_batch_orders(
            fulfill_request,
            idempotency_key=args.idempotency_key or str(fulfill_request.get("idempotency_key", "")),
            now_utc=args.now_utc,
            top_k=args.top_k,
        )
        if "_stock_setup" in fulfill_request and isinstance(receipt, dict):
            receipt["stock_setup_applied"] = fulfill_request["_stock_setup"]
        _emit_json(receipt)
        return 0

    if args.command == "fulfill-receipt":
        if args.receipt_id or args.idempotency_key:
            found = engine.get_fulfillment_receipt(
                receipt_id=args.receipt_id,
                idempotency_key=args.idempotency_key,
            )
            if found is None:
                _emit_json({"error": "FULFILLMENT_RECEIPT_NOT_FOUND", "receipt_id": args.receipt_id, "idempotency_key": args.idempotency_key})
                return 1
            _emit_json(found)
            return 0
        summaries = engine.list_fulfillment_receipts(limit=args.limit, claim_id=args.claim_id)
        _emit_json({"count": len(summaries), "receipts": summaries})
        return 0

    if args.command == "fulfill-drill":
        _emit_json(engine.run_batch_fulfill_drill())
        return 0

    if args.command == "sync-stock":
        updates = json.loads(Path(args.updates_file).read_text(encoding="utf-8"))
        result = engine.sync_warehouse_stock(
            expected_snapshot_version=args.expected_version,
            updates=updates,
        )
        _emit_json(result)
        return 0

    if args.command == "publish-recall":
        raw_doc = json.loads(Path(args.blacklist_file).read_text(encoding="utf-8"))
        entries = raw_doc.get("blocked_lots", raw_doc) if isinstance(raw_doc, dict) else raw_doc
        result = engine.publish_recall_blacklist(entries=entries, replace_all=args.replace_all)
        _emit_json(result)
        return 0

    if args.command == "drill-dirty":
        _emit_json(engine.run_dirty_drill())
        return 0

    if args.command == "audit-trail":
        receipts = engine.audit_service.list_recent_receipts(limit=args.limit, claim_id=args.claim_id)
        payload: dict[str, Any] = {
            "diagnostics": build_diagnostics_payload(engine),
            "recent_receipts": [item.to_dict() for item in receipts],
        }
        if args.export_archive:
            archive_path = engine.options.runtime_dir / "exports" / "dispatch_audit_archive.json"
            archive = engine.audit_service.export_audit_archive(archive_path, limit=max(100, args.limit))
            payload["archive"] = archive.to_dict()
        _emit_json(payload)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(run_cli())
