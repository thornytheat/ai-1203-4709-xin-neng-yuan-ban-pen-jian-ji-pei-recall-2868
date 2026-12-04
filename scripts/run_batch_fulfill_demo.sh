#!/usr/bin/env bash
# 钣喷急配批量出单（M8）端到端演示：
#   1. fulfill-drill 一键演练 唯一批次仲裁 / 网关超时同单重试 / 并发停发减库存只认实余 /
#      已出单批次后来停发后原回执仍可查；
#   2. fulfill-batch 用 sample_data/batch_fulfill_orders.json + 库存setup 出单，
#      再用同一幂等键重试，拿回原回执且不重复扣库；
#   3. fulfill-receipt 按幂等键回查不可变配货回执。
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT"

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
  export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
else
  PY="python3"
  export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
fi

RUNTIME="${ABPR_FULFILL_DEMO_RUNTIME:-/tmp/abpr_fulfill_demo}"
DB="$RUNTIME/fulfill_demo.db"
mkdir -p "$RUNTIME"

COMMON=(--config-dir "$ROOT/configs" --seed-dir "$ROOT/sample_data" --runtime-dir "$RUNTIME" --db-path "$DB")

echo "=================================================================="
echo "[1/3] fulfill-drill：仲裁 + 幂等重试 + 停发后原回执快照"
echo "=================================================================="
"$PY" -m auto_body_part_recall.main_cli "${COMMON[@]}" fulfill-drill

echo
echo "=================================================================="
echo "[2/3] fulfill-batch：场景出单（先应用 减库存/停发 setup）"
echo "=================================================================="
"$PY" -m auto_body_part_recall.main_cli "${COMMON[@]}" \
  fulfill-batch \
  --input-file "$ROOT/sample_data/batch_fulfill_orders.json" \
  --stock-setup-file "$ROOT/sample_data/batch_fulfill_stock_setup.json" \
  | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({k:d.get(k) for k in ("fulfillment_receipt_id","idempotency_key","status_code","allocation_count","allocated_qty_total")}, ensure_ascii=False, indent=2)); print("winner:", d["contentions"][0]["winner_claim_ids"] if d.get("contentions") else [])'

echo
echo "------------------------------------------------------------------"
echo "[2b] 网关超时后同单重试（同一 idempotency_key，不带 setup）"
echo "------------------------------------------------------------------"
"$PY" -m auto_body_part_recall.main_cli "${COMMON[@]}" \
  fulfill-batch --input-file "$ROOT/sample_data/batch_fulfill_orders.json" \
  | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({"fulfillment_receipt_id":d.get("fulfillment_receipt_id"),"idempotent_replay":d.get("idempotent_replay"),"status_code":d.get("status_code")}, ensure_ascii=False, indent=2))'

echo
echo "=================================================================="
echo "[3/3] fulfill-receipt：按幂等键回查原回执（含配货与库存摘要）"
echo "=================================================================="
"$PY" -m auto_body_part_recall.main_cli "${COMMON[@]}" \
  fulfill-receipt --idempotency-key BF-SCENARIO-20261204-CONTENTION-01 \
  | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("receipt:", d.get("fulfillment_receipt_id"), d.get("status_code")); print("allocations:", [(a["claim_id"], a["allocated_oem_part_no"], a["lot_code"], a["qty_allocated"]) for a in d.get("allocations", [])]); print("stock summary lots:", [(s["lot_code"], s["stock_status_at_issue"], s["qty_at_verification"], s["batch_allocated_qty"]) for s in d.get("lot_stock_summary", [])])'

echo
echo "演示完成。数据库与回执位于: $DB"
