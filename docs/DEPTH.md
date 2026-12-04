# 深度登记 · 新能源钣喷件急配召回引擎

- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 核心机制：围绕新能源事故车定损钣喷件急配与厂端缺陷批次召回禁售联动场景，实现 VIN 车架解析与重复业务键冲突归因、BM25 原厂件号词法与车架适配召回、严格历史时间窗防穿越共现召回与掩码批不变推理、SQLite WAL 仓配库存乐观锁与双向互换件一致性核验、缺陷批次强拦截与替代链环检测/摘要缓存失效、RRF 分位数尺度不变融合叠加 IPS 曝光去偏，以及绑定上游版本快照的急配审计台账与原子导出。
- 使用者与场景：事故车定损配件调度员在录入碰撞定损单后，实时获取剔除缺陷召回批次、优先区域急配仓并附带替代件建议与版本追溯的急配清单。

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 测试 |
|---|---|---|---|---|
| M1 VIN 与定损损伤解析 | 校验 17 位 VIN、清洗脏行并对重复业务键冲突做确定性归因与导出 | `POST /api/v1/dispatch` | `src/auto_body_part_recall/vin_damage_parser/models.py` `src/auto_body_part_recall/vin_damage_parser/facade.py` | `tests/test_vin_damage_parser.py` |
| M2 原厂件号词法与适配召回 | 执行 BM25 件号/俗称倒排召回与车架平台部位匹配，安全处理零命中与空正样本 | `POST /api/v1/dispatch` | `src/auto_body_part_recall/oem_lexical_recall/models.py` `src/auto_body_part_recall/oem_lexical_recall/facade.py` | `tests/test_oem_lexical_recall.py` |
| M3 历史定损共现召回 | 严格在历史截断窗内拟合事故部位共现特征，并通过有效掩码保证单条与拼批一致 | `POST /api/v1/dispatch/batch` | `src/auto_body_part_recall/defect_cooccur_recall/models.py` `src/auto_body_part_recall/defect_cooccur_recall/facade.py` | `tests/test_defect_cooccur_recall.py` |
| M4 区域仓配库存同步 | 在 SQLite WAL 中持久化区域库存与停发状态，执行双向互换边核验与乐观锁更新 | `POST /api/v1/stock/sync` | `src/auto_body_part_recall/warehouse_stock_sync/models.py` `src/auto_body_part_recall/warehouse_stock_sync/facade.py` | `tests/test_warehouse_stock_sync.py` |
| M5 缺陷批次召回强拦截 | 发布并检索缺陷批次禁售表，拦截循环替代链并在上游版本或配置变动时失效缓存 | `POST /api/v1/recall-lots/publish` | `src/auto_body_part_recall/recall_lot_blocker/models.py` `src/auto_body_part_recall/recall_lot_blocker/facade.py` | `tests/test_recall_lot_blocker.py` |
| M6 三路融合与急配时效排序 | 对词法/适配/共现三路异构分数做 RRF 分位数校准、IPS 曝光去偏与急配时效排序 | `POST /api/v1/dispatch` | `src/auto_body_part_recall/urgency_rank_merger/models.py` `src/auto_body_part_recall/urgency_rank_merger/facade.py` | `tests/test_urgency_rank_merger.py` |
| M7 急配审计台账与原子导出 | 持久化仓配版本、黑名单摘要、阻断明细与冲突记录并支持原子 JSON 归档导出 | `POST /api/v1/audit/export` | `src/auto_body_part_recall/claim_fulfill_audit/models.py` `src/auto_body_part_recall/claim_fulfill_audit/facade.py` | `tests/test_claim_fulfill_audit.py` |
| M8 批量配货回执与时限齐套仲裁 | 用 M6 现有召回排序对多件定损单批量出单，事务内按实余条件扣库，幂等重试回原回执，固化出单库存摘要，按开工/交车时限仲裁唯一批次 | `POST /api/v1/fulfill/batch` | `src/auto_body_part_recall/batch_fulfillment/models.py` `src/auto_body_part_recall/batch_fulfillment/arbitration.py` `src/auto_body_part_recall/batch_fulfillment/facade.py` | `tests/test_batch_fulfillment.py` |

## 陷阱登记

| TRAP | 现象 | 朴素实现会怎样 | 本项目处理 | 处理位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-14 | 同一事故定损单中 `(claim_id, oem_part_no, panel_side)` 重复出现但损伤等级或漆面不同 | 后写静默覆盖或整张定损单直接报错丢弃 | 按定损员级别、更新时间、损伤等级、行号确定性仲裁，记录 `winning_reason` 与 `diff_fields` 并支持原子导出冲突表 | `src/auto_body_part_recall/vin_damage_parser/facade.py:106` | `tests/test_vin_damage_parser.py::TestVinDamageParser::test_trap14_duplicate_business_key_conflict_attributed_and_exported` |
| TRAP-43 | 非新能源无关查询零命中或离线评估桶内全部样本无正例 | 计算 Precision/Recall/PR-AUC/F1 除零抛出 `ZeroDivisionError` 或给出虚假高分 | 返回 `NO_CANDIDATE_HIT` / `EMPTY_QUERY` / `EMPTY_POSITIVE_SET` 显式状态码、空集计数与安全 PR-AUC/宏微 F1 | `src/auto_body_part_recall/oem_lexical_recall/facade.py:217` | `tests/test_oem_lexical_recall.py::TestOemLexicalRecall::test_trap43_evaluator_handles_all_negative_bucket_without_zero_division` |
| TRAP-42 | 共现召回矩阵混入 `cutoff_utc` 之后的未来结案定损单 | 全量统计 IDF 与共现频次导致未来信息穿越到历史评估与线上特征 | `fit_historical_snapshot` 在统计前严格过滤 `settled_utc >= cutoff_utc`，注入未来记录绝不改变历史特征与得分 | `src/auto_body_part_recall/defect_cooccur_recall/facade.py:72` | `tests/test_defect_cooccur_recall.py::TestDefectCooccurRecall::test_trap42_mutating_future_records_does_not_alter_historical_features_or_scores` |
| TRAP-53 | 短定损单与长定损单拼批补零推理时共现得分与单条推理不一致 | 补零位置参与分母归一化或跨样本统计污染导致拼批结果漂移 | `score_batch` 补齐 `PAD_TOKEN` 后在每层严格按 `valid_mask == 1` 聚合，`batch=1` 与 `batch=8` 误差 `<1e-6` | `src/auto_body_part_recall/defect_cooccur_recall/facade.py:121` | `tests/test_defect_cooccur_recall.py::TestDefectCooccurRecall::test_trap53_batch1_equals_mixed_length_batch8_inference` |
| TRAP-21 | 互换件或套件伴随映射仅录入 `A->B` 而缺失反向边 `B->A` | 单向查询漏报反向可替代件，急配替代链路静默失效 | `audit_bidirectional_links` 扫描全库输出 `MissingReverseEdge` 缺边清单并提供一键回补修复 | `src/auto_body_part_recall/warehouse_stock_sync/facade.py:276` | `tests/test_warehouse_stock_sync.py::TestWarehouseStockSync::test_trap21_asymmetric_one_way_interchange_link_detected_and_repaired` |
| TRAP-26 | 多个区域仓同步终端并发上报库存，陈旧版本请求后到 | 无条件覆盖最新库存或解除已下发的停发状态 | 事务内强校验快照级与行级 `expected_version`，旧版本抛出 `StaleStockRevisionError`（HTTP `409`）回滚拒绝 | `src/auto_body_part_recall/warehouse_stock_sync/facade.py:98` | `tests/test_warehouse_stock_sync.py::TestWarehouseStockSync::test_trap26_optimistic_lock_advances_version_and_rejects_stale_commit` |
| TRAP-54 | 发布循环替代链或更新缺陷批次/配置/库存版本后仍复用旧拦截缓存 | 替代解析陷入死循环或线上继续放行已宣布召回的缺陷件批次 | `verify_replacement_dag` 拦截循环替代（HTTP `422`）；缓存键绑定代码、配置哈希、黑名单摘要与库存版本，变动即自动失效重建 | `src/auto_body_part_recall/recall_lot_blocker/facade.py:27` | `tests/test_recall_lot_blocker.py::TestRecallLotBlocker::test_trap54_publishing_new_recall_lot_immediately_invalidates_stale_cache` |
| TRAP-50 | BM25、车架适配与历史共现原始量纲直接相加且忽略头部曝光位置偏置 | 数值范围大的通道垄断排序，历史靠后槽位的改良替代件长期被压制 | 采用尺度不变的 RRF + 分位数校准融合并叠加 IPS 逆倾向加权纠偏，单路放大 500 倍排序不变且尾部优质件排序提升 | `src/auto_body_part_recall/urgency_rank_merger/facade.py:24` | `tests/test_urgency_rank_merger.py::TestUrgencyRankMerger::test_trap50_positive_scale_multiplication_on_one_channel_preserves_exact_ranking_and_scores` |

## 对账与不变量规则

- 缺陷批次零放行不变量：在 `strict_lot_blocking=true` 模式下，任何命中 `recall_blacklist` 的 `(oem_part_no, lot_code)` 绝不会出现在 `recommended_items` 中，且必在 `blocked_events` 留下公告号与缺陷说明。
- 时间窗单调防穿越不变量：在固定 `cutoff_utc` 下，增删任意 `settled_utc >= cutoff_utc` 的记录，历史共现 IDF 与单条召回得分保持逐位一致。
- 尺度与批大小不变性：单路召回分乘以任意正倍数融合排名与校准分不变；`batch=1` 与 `batch=8` 混长拼批得分误差 `<1e-6`。
- 原子导出与 WAL 持久化不变量：所有库存变更与审计回执写入 SQLite WAL，重启实例可完整重载；JSON 归档与冲突表经临时文件 `fsync` + `os.replace` 原子落盘并校验 SHA-256。
- 配货可兑现与实余不变量（M8）：每张配货回执的每条扣库行都来自出单事务内重读且经 M4/M5 核验的 `ACTIVE` 批次，条件 UPDATE 保证 `available_qty` 不为负、停发/缺陷批次零扣减；任意并发批次合计扣减不超过该批次事务起始实余（8 线程竞争 qty=3 场景恰好出 3 件）。
- 幂等出单不变量（M8）：同一 `idempotency_key`（含 `Idempotency-Key` 头）的重试在快速路径或 `BEGIN IMMEDIATE` 事务内唯一键约束下返回同一 `fulfillment_receipt_id`，库存只扣一次；同键不同业务载荷返回 `IDEMPOTENCY_KEY_CONFLICT`（HTTP 409）。
- 回执快照不可变不变量（M8）：配货回执内嵌每条配货的仓/批/数量/扣减前后实余/行版本/ETA 与出单时刻 `lot_stock_summary`；批次事后停发或减库存不回改历史回执，重启引擎仍可按 FR id 或幂等键查回原摘要。
- 时限齐套仲裁可解释不变量（M8）：唯一/紧缺批次的竞争裁定顺序固定为「齐套保护（多行单）→ 交车时限升序 → 开工时限升序 → 急配等级 → M6 召回位次 → 业务键」，胜方/败方、`arbitration_trace` 先发序列与中英文 `decision_basis` 完整落回执；可单独开工件的开工早到偏好不得抢占另一张单按期齐套所依赖的唯一批次。

## 已知不覆盖

- 当前版本聚焦纯后端配件召回与缺陷件阻断，不包含保险理赔影像识别、承运商实时 GPS 轨迹订阅及 Web 展示界面。
