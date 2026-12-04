# HTTP 与 CLI 接口手册

## 1. HTTP JSON API（默认容器端口 `8000`，宿主机映射 `18328`）

| 方法 | 路径 | 说明 | 常见错误码 |
|---|---|---|---|
| `GET` | `/healthz` | 探活并返回 WAL 模式、库存/黑名单版本与配置摘要 | — |
| `GET` | `/diagnostics` | 返回表行数、双向链接审计、黑名单缓存计数与历史窗口摘要 | — |
| `GET` | `/routes` | 列出全部已注册路由 | — |
| `GET` | `/api/v1/stock/links/audit` | 执行双向件号映射核验并返回缺边清单 | — |
| `GET` | `/api/v1/audit/receipts` | 查询最近调度回执（支持 `limit`、`claim_id` 或 `receipt_id`） | `404` |
| `POST` | `/api/v1/dispatch` | 单张事故车定损单多路召回、禁售阻断与急配排序 | `400` |
| `POST` | `/api/v1/dispatch/batch` | 批量定损单调度（保持单条与拼批得分一致） | `400` |
| `POST` | `/api/v1/stock/sync` | 提交区域仓库存更新（需提供 `expected_snapshot_version`） | `400` / `409` |
| `POST` | `/api/v1/recall-lots/publish` | 发布缺陷批次黑名单并触发缓存失效重建 | `400` / `422` |
| `POST` | `/api/v1/audit/export` | 原子导出调度审计 JSON 归档并返回 SHA-256 校验值 | `400` |

## 2. CLI 子命令（`python3 -m auto_body_part_recall.main_cli`）

- `serve [--host HOST] [--port PORT]`：启动多线程 JSON HTTP 服务。
- `dispatch [--claim-file PATH | --vin ... --oem ...]`：对单张定损单执行召回与禁售拦截。
- `batch-dispatch --input-file PATH [--top-k K]`：批量运行定损单列表。
- `sync-stock --expected-version N --updates-file PATH`：带乐观锁提交仓配库存增量。
- `publish-recall --blacklist-file PATH [--replace-all]`：发布厂端缺陷批次禁售表。
- `drill-dirty`：一键演练重复键冲突、空命中、单向边检测修复、陈旧锁拒绝与循环替代拦截。
- `audit-trail [--limit N] [--claim-id ID] [--export-archive]`：查看诊断与历史回执并可选导出归档。
