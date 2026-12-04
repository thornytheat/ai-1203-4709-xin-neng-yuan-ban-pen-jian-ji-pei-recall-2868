"""Standard-library ThreadingHTTPServer JSON API gateway for urgent EV part recall dispatch."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .health_probe import build_diagnostics_payload, build_liveness_payload
from .recall_engine import AutoBodyPartRecallEngine
from .batch_fulfillment import IdempotencyKeyConflictError
from .recall_lot_blocker import BlockerGraphCycleError
from .warehouse_stock_sync import StaleStockRevisionError

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness probe and active version digests"},
    {"method": "GET", "path": "/diagnostics", "summary": "Storage counts, link audit, and blocker cache telemetry"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API endpoints"},
    {"method": "GET", "path": "/api/v1/stock/links/audit", "summary": "Run TRAP-21 bidirectional link audit"},
    {"method": "GET", "path": "/api/v1/audit/receipts", "summary": "List recent persisted dispatch receipts"},
    {"method": "GET", "path": "/api/v1/fulfill/receipts", "summary": "Query immutable batch fulfillment receipts (FR id or idempotency key)"},
    {"method": "POST", "path": "/api/v1/dispatch", "summary": "Run single claim multi-channel recall & lot blocking"},
    {"method": "POST", "path": "/api/v1/dispatch/batch", "summary": "Run batch claim dispatch with TRAP-53 invariance"},
    {"method": "POST", "path": "/api/v1/fulfill/batch", "summary": "Issue idempotent deadline-kit-aware batch allocation receipts (M8)"},
    {"method": "POST", "path": "/api/v1/batch/fulfill", "summary": "Alias for /api/v1/fulfill/batch"},
    {"method": "POST", "path": "/api/v1/stock/sync", "summary": "Commit regional stock delta with TRAP-26 lock"},
    {"method": "POST", "path": "/api/v1/recall-lots/publish", "summary": "Publish defective-lot recalls (TRAP-54)"},
    {"method": "POST", "path": "/api/v1/audit/export", "summary": "Atomically export audit archive JSON"},
)


class RecallApiServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying the bound AutoBodyPartRecallEngine instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], engine: AutoBodyPartRecallEngine) -> None:
        self.engine = engine
        super().__init__(server_address, RecallRequestHandler)


class RecallRequestHandler(BaseHTTPRequestHandler):
    """JSON request dispatcher mapping domain errors to 400/404/409/422 HTTP statuses."""

    server: RecallApiServer

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        content_len = int(self.headers.get("Content-Length", "0") or "0")
        if content_len <= 0:
            return {}
        raw_bytes = self.rfile.read(content_len)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request JSON body must be an object")
        return parsed

    def _handle_get_healthz(self, _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return HTTPStatus.OK, build_liveness_payload(self.server.engine)

    def _handle_get_diagnostics(self, _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return HTTPStatus.OK, build_diagnostics_payload(self.server.engine)

    def _handle_get_routes(self, _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)}

    def _handle_get_links_audit(self, _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        report = self.server.engine.stock_service.audit_bidirectional_links()
        return HTTPStatus.OK, report.to_dict()

    def _handle_get_receipts(self, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        receipt_id = (query.get("receipt_id") or [""])[0].strip()
        if receipt_id:
            found = self.server.engine.audit_service.get_receipt(receipt_id)
            if found is None:
                return HTTPStatus.NOT_FOUND, {"error": "RECEIPT_NOT_FOUND", "receipt_id": receipt_id}
            return HTTPStatus.OK, found
        limit = int((query.get("limit") or ["20"])[0])
        claim_id = (query.get("claim_id") or [""])[0]
        summaries = self.server.engine.audit_service.list_recent_receipts(limit=limit, claim_id=claim_id)
        return HTTPStatus.OK, {"count": len(summaries), "receipts": [item.to_dict() for item in summaries]}

    def _handle_get_fulfillment_receipts(self, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        receipt_id = (query.get("receipt_id") or [""])[0].strip()
        idem_key = (query.get("idempotency_key") or [""])[0].strip()
        if receipt_id or idem_key:
            found = self.server.engine.get_fulfillment_receipt(receipt_id=receipt_id, idempotency_key=idem_key)
            if found is None:
                return HTTPStatus.NOT_FOUND, {
                    "error": "FULFILLMENT_RECEIPT_NOT_FOUND",
                    "receipt_id": receipt_id,
                    "idempotency_key": idem_key,
                }
            return HTTPStatus.OK, found
        limit = int((query.get("limit") or ["20"])[0])
        claim_id = (query.get("claim_id") or [""])[0]
        summaries = self.server.engine.list_fulfillment_receipts(limit=limit, claim_id=claim_id)
        return HTTPStatus.OK, {"count": len(summaries), "receipts": summaries}

    def _handle_post_dispatch(self, body: dict[str, Any], _headers: Any = None) -> tuple[int, dict[str, Any]]:
        top_k = body.get("top_k")
        receipt = self.server.engine.dispatch_claim(body, top_k=int(top_k) if top_k else None)
        return HTTPStatus.OK, receipt

    def _handle_post_dispatch_batch(self, body: dict[str, Any], _headers: Any = None) -> tuple[int, dict[str, Any]]:
        claims = body.get("claims", [])
        if not isinstance(claims, list):
            raise ValueError("'claims' must be a JSON array")
        top_k = body.get("top_k")
        receipts = self.server.engine.dispatch_batch(claims, top_k=int(top_k) if top_k else None)
        return HTTPStatus.OK, {"count": len(receipts), "receipts": receipts}

    def _handle_post_fulfill_batch(self, body: dict[str, Any], headers: Any = None) -> tuple[int, dict[str, Any]]:
        if "orders" not in body and isinstance(body.get("claims"), list):
            body = {**body, "orders": body["claims"]}
        idem_key = ""
        if headers is not None:
            idem_key = str(headers.get("Idempotency-Key", "") or "").strip()
        top_k = body.get("top_k")
        receipt = self.server.engine.fulfill_batch_orders(
            body,
            idempotency_key=idem_key,
            top_k=int(top_k) if top_k else None,
        )
        return HTTPStatus.OK, receipt

    def _handle_post_stock_sync(self, body: dict[str, Any], _headers: Any = None) -> tuple[int, dict[str, Any]]:
        if "expected_snapshot_version" not in body:
            raise ValueError("Missing required field: expected_snapshot_version")
        updates = body.get("updates", [])
        if not isinstance(updates, list):
            raise ValueError("'updates' must be a JSON array")
        result = self.server.engine.sync_warehouse_stock(
            expected_snapshot_version=int(body["expected_snapshot_version"]),
            updates=updates,
        )
        return HTTPStatus.OK, result

    def _handle_post_publish_recall(self, body: dict[str, Any], _headers: Any = None) -> tuple[int, dict[str, Any]]:
        entries = body.get("blocked_lots", body.get("entries", []))
        if not isinstance(entries, list):
            raise ValueError("'blocked_lots' must be a JSON array")
        result = self.server.engine.publish_recall_blacklist(
            entries=entries,
            issued_utc=str(body.get("issued_utc", "")),
            replace_all=bool(body.get("replace_all", False)),
        )
        return HTTPStatus.OK, result

    def _handle_post_export_audit(self, body: dict[str, Any], _headers: Any = None) -> tuple[int, dict[str, Any]]:
        limit = int(body.get("limit", 100))
        filename = Path(str(body.get("filename", "dispatch_audit_archive.json"))).name
        target = self.server.engine.options.runtime_dir / "exports" / filename
        summary = self.server.engine.audit_service.export_audit_archive(target, limit=limit)
        return HTTPStatus.OK, summary.to_dict()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        get_routes: dict[str, Callable[[dict[str, list[str]]], tuple[int, dict[str, Any]]]] = {
            "/healthz": self._handle_get_healthz,
            "/diagnostics": self._handle_get_diagnostics,
            "/routes": self._handle_get_routes,
            "/api/v1/stock/links/audit": self._handle_get_links_audit,
            "/api/v1/audit/receipts": self._handle_get_receipts,
            "/api/v1/fulfill/receipts": self._handle_get_fulfillment_receipts,
        }
        handler = get_routes.get(parsed.path)
        if handler is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "ROUTE_NOT_FOUND", "path": parsed.path})
            return
        try:
            status, payload = handler(query)
            self._send_json(int(status), payload)
        except ValueError as err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_REQUEST", "detail": str(err)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        post_routes: dict[str, Callable[..., tuple[int, dict[str, Any]]]] = {
            "/api/v1/dispatch": self._handle_post_dispatch,
            "/api/v1/dispatch/batch": self._handle_post_dispatch_batch,
            "/api/v1/fulfill/batch": self._handle_post_fulfill_batch,
            "/api/v1/batch/fulfill": self._handle_post_fulfill_batch,
            "/api/v1/stock/sync": self._handle_post_stock_sync,
            "/api/v1/recall-lots/publish": self._handle_post_publish_recall,
            "/api/v1/audit/export": self._handle_post_export_audit,
        }
        handler = post_routes.get(parsed.path)
        if handler is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "ROUTE_NOT_FOUND", "path": parsed.path})
            return
        try:
            body = self._read_json_body()
            status, payload = handler(body, self.headers)
            self._send_json(int(status), payload)
        except IdempotencyKeyConflictError as err:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "IDEMPOTENCY_KEY_CONFLICT",
                    "idempotency_key": err.idempotency_key,
                    "existing_request_hash": err.existing_hash,
                    "incoming_request_hash": err.incoming_hash,
                    "detail": str(err),
                },
            )
        except StaleStockRevisionError as err:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "STALE_STOCK_REVISION",
                    "expected_version": err.expected_version,
                    "actual_version": err.actual_version,
                    "detail": str(err),
                },
            )
        except BlockerGraphCycleError as err:
            self._send_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {
                    "error": "REPLACEMENT_GRAPH_CYCLE",
                    "cycle_path": list(err.cycle_path),
                    "detail": str(err),
                },
            )
        except (ValueError, json.JSONDecodeError) as err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_REQUEST", "detail": str(err)})


def start_http_server(engine: AutoBodyPartRecallEngine, host: str = "0.0.0.0", port: int = 8000) -> RecallApiServer:
    """Instantiate and return a bound RecallApiServer ready for serve_forever()."""
    return RecallApiServer((host, int(port)), engine)
