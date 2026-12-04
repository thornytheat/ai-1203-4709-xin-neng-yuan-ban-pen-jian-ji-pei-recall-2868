# 技术规格说明（SPEC）

## 1. 业务目标与运行约束

- 角色：事故车定损配件调度员。
- 输入：新能源事故车 VIN、损伤钣喷件清单、区域仓配库存增量以及厂端缺陷批次召回禁售表。
- 输出：完成三路召回融合、缺陷批次强阻断、可用替代件兜底并绑定上游版本快照的结构化急配清单与审计回执。
- 运行环境：Python 3.11 纯标准库，无第三方 pip 依赖，兼容 Apple Silicon (`arm64`) 与 `amd64` 容器镜像。

## 2. 模块职责与依赖拓扑

1. `M1` (`vin_damage_parser`)：校验 17 位 VIN（排除 `I/O/Q`）并推导车架平台，清洗定损行，对 `(claim_id, oem_part_no, panel_side)` 冲突行执行确定性仲裁并输出可导出的冲突表。
2. `M2` (`oem_lexical_recall`)：构建原厂件号、俗称与漆面部位 BM25 倒排索引与车架适配通道；提供 `evaluate_recall_bucket` 处理空正样本与零命中查询，避免除零异常。
3. `M3` (`defect_cooccur_recall`)：严格使用 `[cutoff_utc - lookback_days, cutoff_utc)` 内的历史结案定损单拟合共现统计量，并通过有效掩码保证单条与混长拼批推理得分完全一致。
4. `M4` (`warehouse_stock_sync`)：以 SQLite WAL 持久化区域仓配库存批次、停发状态及 `INTERCHANGE`/`KIT_COMPANION` 双向关联边，支持版本号乐观锁更新与单向缺边扫描修复，并提供出单事务内的条件扣减原语。
5. `M5` (`recall_lot_blocker`)：维护缺陷批次黑名单与替代件指向图，发布前校验 DAG 无环，并以 `code_version + config_hash + blacklist_version + blacklist_digest + stock_snapshot_version + strict_lot_blocking` 构造缓存失效键。
6. `M6` (`urgency_rank_merger`)：将词法 BM25、车架适配、历史共现三路异构分数统一转换为 RRF 与分位数校准分，按历史展示槽位施加 IPS 逆倾向加权纠偏，结合急配等级与区域仓时效输出最终排序。
7. `M7` (`claim_fulfill_audit`)：将每次调度结果连同库存快照版本、黑名单摘要、拦截明细与冲突记录写入 SQLite WAL，并支持原子临时文件替换导出 JSON 归档。
8. `M8` (`batch_fulfillment`)：在 M1-M7 之上执行批量出单。`recall_engine.build_dispatch_plans` 复用 M6 排序产出结构化计划；`BatchFulfillmentService` 完成开工/交车时限建模、唯一批次竞争仲裁、`BEGIN IMMEDIATE` 事务内实余复核与条件扣库、幂等回执持久化与不可变库存摘要快照，并提供 CLI `fulfill-batch/fulfill-receipt/fulfill-drill` 与 HTTP `/api/v1/fulfill/batch`、`/api/v1/fulfill/receipts`。

## 3. 核心工程陷阱登记表（8 条）

| 编号 | 陷阱场景 | 落地模块 | 实现策略与验证方式 |
|---|---|---|---|
| `TRAP-14` | 重复业务键取值冲突 | M1 `vin_damage_parser` | 按定损员级别、更新时间、损伤等级、行号确定性裁决，记录 `winning_reason` 与 `diff_fields` 并支持原子导出冲突表 |
| `TRAP-43` | 极度失衡或空正样本除零崩溃 | M2 `oem_lexical_recall` | 空查询返回 `EMPTY_QUERY`，零命中返回 `NO_CANDIDATE_HIT`，全负样本桶返回 `EMPTY_POSITIVE_SET` 且 PR-AUC/宏微 F1 归零不抛异常 |
| `TRAP-42` | 历史特征统计未来数据穿越 | M3 `defect_cooccur_recall` | 拟合共现矩阵与 IDF 前严格过滤 `settled_utc >= cutoff_utc` 记录，注入未来定损单绝不改变历史特征与得分 |
| `TRAP-53` | 混长动态补零批推理与单条不一致 | M3 `defect_cooccur_recall` | `score_batch` 对变长损伤列表补齐 `PAD_TOKEN` 后严格按 `valid_mask == 1` 聚合与归一化，`batch=1` 与 `batch=8` 误差 `<1e-9` |
| `TRAP-21` | 双向引用不一致（单向缺边） | M4 `warehouse_stock_sync` | `audit_bidirectional_links` 全量核验 `A->B` 是否存在对应 `B->A`，输出 `MissingReverseEdge` 缺边清单并支持自动回补 |
| `TRAP-26` | 陈旧提交覆盖最新库存 | M4 `warehouse_stock_sync` | `commit_stock_delta` 校验快照及行级 `expected_version`，旧版本抛出 `StaleStockRevisionError`（HTTP `409`）拒绝写入 |
| `TRAP-54` | 替代链环依赖与陈旧缓存复用 | M5 `recall_lot_blocker` | `verify_replacement_dag` 拦截循环替代（HTTP `422`）；任一上游配置/库存/黑名单版本变动自动失效重建缓存 |
| `TRAP-50` | 异构分数直接相加与曝光位置偏置 | M6 `urgency_rank_merger` | 采用 RRF + 分位数秩融合保证任意正倍率缩放不变，并以 IPS 逆倾向权重提升尾部高质替代件召回排序 |

## 4. M8 批量配货回执语义与并发约定

- **召回排序复用**：M8 不另起排序；每张定损单先经 `AutoBodyPartRecallEngine.build_dispatch_plans` 得到 M6 `UrgencyMergeOutcome`，每个配货行保留 `recall_rank_position` 与 `recall_final_score`。候选批次偏好顺序为：需求件 M6 首选批次锚定 → 同件号其余安全批次（区域仓优先级/时效/余量排序）→ M5 召回替代件（按 M6 名次）→ M4 双向 `INTERCHANGE` 互换件；`KIT_COMPANION` 边仅表示配套关系，不得当作替代。
- **只认仍能发的实余**：仲裁在计划期完成，扣库在单个 `RecallSqliteRepository.immediate_transaction()`（`BEGIN IMMEDIATE`）内执行：同一游标重读全部候选批次行，重新调用 M5 `screen_warehouse_lots`（缓存键绑定当前库存/黑名单版本），随后对每条配货执行条件更新 `... SET available_qty=available_qty-? ... WHERE stock_status='ACTIVE' AND available_qty>=?` 并校验 `rowcount=1`；读不到/已停发/余量不足的批次自动跳到下一候选，全部失败则需求登记 `UNFULFILLED` 与原因码，绝不虚发。
- **幂等重试**：请求携带 `idempotency_key`（或 HTTP `Idempotency-Key` 头）。出单前快速查 `fulfillment_receipts`；写事务内再次按唯一键复核以兜底并发同键重试。命中且 `request_hash` 一致即返回原回执（`idempotent_replay=true`），不重跑召回、不写 M7 台账、不扣库；同键不同载荷抛 `IdempotencyKeyConflictError`（HTTP 409）。
- **回执快照不可变**：`fulfillment_receipts.payload_json` 内嵌完整回执；`allocations[]` 记录扣减前后实余与行版本，`lot_stock_summary[]` 记录出单时刻全部候选批次状态/实余/本批分配量，`version_pins` 记录扣减前后库存快照版本与摘要、黑名单版本/摘要、配置哈希。事后库存同步停发或减库存只改 `warehouse_stock` 并推进版本，历史回执按 FR id 或幂等键原样查回，重启进程经 WAL 完整重载。
- **开工/交车时限仲裁**：需求时限取值优先级为行级字段 → 单级字段 → `configs/fulfillment_policy.json` 按急配等级的默认小时数（相对 `issued_utc`）。`independent_start` 行级显式声明，单行定损单缺省为可单独开工，多行单缺省为齐套件。紧缺竞争批次（多需求合计 qty > 批次计划实余）的竞争方排序键固定为 `(齐套保护标志, 交车时限升序, 开工时限升序, 急配等级, M6 召回位次, claim_id, line_id)`；全局先发序列在受保护胜方前置后沿用同一键。裁定结果写入 `contentions[]` 与 `arbitration_trace[]`，并在 `decision_basis[]` 用中文交代依据；被抢占的独立件登记 `SCARCE_BATCH_ALLOCATED_TO_HIGHER_PRIORITY`，批次状态按兑现比例取 `ISSUED` / `PARTIALLY_ISSUED` / `NOT_ISSUED`。
- **标准演练夹具**：`sample_data/batch_fulfill_orders.json`（ALPHA 可单独开工的大灯急件 vs BETA 含同一唯一大灯批次的紧交车齐套单 vs GAMMA 被停发的机盖单）与 `sample_data/batch_fulfill_stock_setup.json`（大灯实余减至 1、机盖批次置 HALTED）；`python3 -m auto_body_part_recall.main_cli fulfill-drill` 与 `scripts/run_batch_fulfill_demo.sh` 可一键复现全部约定。
