# HTTP 与 CLI 接口手册

## 1. HTTP JSON API（默认容器端口 `8000`，宿主机映射 `18328`）

| 方法 | 路径 | 说明 | 常见错误码 |
|---|---|---|---|
| `GET` | `/healthz` | 探活并返回 WAL 模式、库存/黑名单版本与配置摘要 | — |
| `GET` | `/diagnostics` | 返回表行数、双向链接审计、黑名单缓存计数与历史窗口摘要 | — |
| `GET` | `/routes` | 列出全部已注册路由 | — |
| `GET` | `/api/v1/stock/links/audit` | 执行双向件号映射核验并返回缺边清单 | — |
| `GET` | `/api/v1/audit/receipts` | 查询最近调度回执（支持 `limit`、`claim_id` 或 `receipt_id`） | `404` |
| `GET` | `/api/v1/fulfill/receipts` | 查询 M8 批量配货回执（支持 `receipt_id`、`idempotency_key`、`limit`、`claim_id`） | `404` |
| `POST` | `/api/v1/dispatch` | 单张事故车定损单多路召回、禁售阻断与急配排序 | `400` |
| `POST` | `/api/v1/dispatch/batch` | 批量定损单调度（保持单条与拼批得分一致） | `400` |
| `POST` | `/api/v1/fulfill/batch` | M8 批量出单：复用召回排序、实余核验扣库、时限齐套仲裁并出具配货回执；支持 `Idempotency-Key` 请求头 | `400` / `409` |
| `POST` | `/api/v1/batch/fulfill` | `/api/v1/fulfill/batch` 的别名 | `400` / `409` |
| `POST` | `/api/v1/stock/sync` | 提交区域仓库存更新（需提供 `expected_snapshot_version`） | `400` / `409` |
| `POST` | `/api/v1/recall-lots/publish` | 发布缺陷批次黑名单并触发缓存失效重建 | `400` / `422` |
| `POST` | `/api/v1/audit/export` | 原子导出调度审计 JSON 归档并返回 SHA-256 校验值 | `400` |

### 1.1 M8 批量配货回执（`/api/v1/fulfill/batch`）

请求体为批量出单请求对象（也兼容 `{"claims": [...]}` 形态）：

```json
{
  "idempotency_key": "BF-REQ-20261204-0001",
  "issued_utc": "2026-12-04T00:30:00Z",
  "top_k": 50,
  "policy": {"protect_kit_completion": true},
  "orders": [
    {
      "claim_id": "CLM-BF-BETA-02",
      "vin": "LNBSCU3H9RT104821",
      "region_code": "EAST_CN",
      "urgency_tier": "CRITICAL_IMMOBILIZED",
      "work_start_deadline_utc": "2026-12-04T12:00:00Z",
      "delivery_deadline_utc": "2026-12-05T14:00:00Z",
      "damage_lines": [
        {"line_id": "LN-01", "oem_part_no": "EVB-1012-HL-L1", "qty": 1, "independent_start": false},
        {"line_id": "LN-02", "oem_part_no": "EVB-1020-FN-L1", "qty": 1}
      ]
    }
  ]
}
```

- 幂等键可取请求头 `Idempotency-Key` 或请求体 `idempotency_key` / `request_id`；网关超时后用同一键重试，返回同一 `fulfillment_receipt_id` 且 `idempotent_replay=true`，库存只扣一次。同键不同载荷返回 `409 IDEMPOTENCY_KEY_CONFLICT`。
- 每个 `orders[]` 元素即一张定损单，调度字段可选：`work_start_deadline_utc`（开工时限，可在 `damage_lines[]` 行级覆盖）、`delivery_deadline_utc`（交车时限）、`independent_start`（该行件可单独开工；单行单缺省为 true，多行单缺省为 false）、`kit_id/kit_group`（缺省取 `claim_id`）。缺省时限按 `configs/fulfillment_policy.json` 的急配等级小时数相对 `issued_utc` 推导。
- 回执关键字段：`status_code`（`ISSUED` / `PARTIALLY_ISSUED` / `NOT_ISSUED`）、`orders[].status_code`（`ISSUED`/`PARTIAL`/`UNFULFILLED`/`REJECTED` 与 `kit_complete`）、`allocations[]`（每批扣库行：召回位次/分数、仲裁序列与层级、仓批次、`qty_allocated`、扣减前后实余、行版本、ETA、`decision_code` 与中文 `decision_basis`）、`contentions[]`（唯一/紧缺批次的竞争方、胜方、败方与裁定依据）、`arbitration_trace[]`（先发顺序与每条件的时限依据和兑现结果）、`lot_stock_summary[]`（出单时刻各候选批次的库存摘要快照）、`version_pins`（扣减前后库存快照版本/摘要、黑名单版本、配置哈希）、`decision_basis[]`（批次级裁定说明）。
- 出单在单个 `BEGIN IMMEDIATE` 事务内重读库存并重新执行 M4/M5 核验，条件扣减 `stock_status='ACTIVE' AND available_qty>=?`；主仓并发停发或减库存时只认事务内仍能发的实余，优选批次失效则按 M6 召回顺序改选同件号批次、M5 替代件或 M4 双向 `INTERCHANGE` 互换件（`KIT_COMPANION` 仅表示配套不做替代）。
- 回执写入 `fulfillment_receipts` / `fulfillment_orders` 表并内嵌完整 JSON 载荷；批次后来停发不回改历史回执，`GET /api/v1/fulfill/receipts?receipt_id=FR-...` 或 `?idempotency_key=...` 永远返回出单当时的配货与库存摘要。

## 2. CLI 子命令（`python3 -m auto_body_part_recall.main_cli`）

- `serve [--host HOST] [--port PORT]`：启动多线程 JSON HTTP 服务。
- `dispatch [--claim-file PATH | --vin ... --oem ...]`：对单张定损单执行召回与禁售拦截。
- `batch-dispatch --input-file PATH [--top-k K]`：批量运行定损单列表。
- `fulfill-batch --input-file PATH [--idempotency-key K] [--now-utc T] [--top-k N] [--stock-setup-file PATH]`：M8 批量出单并出具配货回执；`--input-file` 可为上述请求对象或纯订单数组；`--stock-setup-file` 可在出单前按当前快照版本提交库存增量（演练用）。
- `fulfill-receipt [--receipt-id FR-ID | --idempotency-key K] [--limit N] [--claim-id ID]`：回查 M8 配货回执或列出摘要。
- `fulfill-drill`：一键演练唯一批次时限齐套仲裁、超时同单重试不重复扣库、出单后批次停发而原回执快照可查、停发后新批次不可发。
- `sync-stock --expected-version N --updates-file PATH`：带乐观锁提交仓配库存增量。
- `publish-recall --blacklist-file PATH [--replace-all]`：发布厂端缺陷批次禁售表。
- `drill-dirty`：一键演练重复键冲突、空命中、单向边检测修复、陈旧锁拒绝与循环替代拦截。
- `audit-trail [--limit N] [--claim-id ID] [--export-archive]`：查看诊断与历史回执并可选导出归档。
