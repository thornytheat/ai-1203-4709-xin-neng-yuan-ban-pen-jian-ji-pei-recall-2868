# 技术规格说明（SPEC）

## 1. 业务目标与运行约束

- 角色：事故车定损配件调度员。
- 输入：新能源事故车 VIN、损伤钣喷件清单、区域仓配库存增量以及厂端缺陷批次召回禁售表。
- 输出：完成三路召回融合、缺陷批次强阻断、可用替代件兜底并绑定上游版本快照的结构化急配清单与审计回执。
- 运行环境：Python 3.11 纯标准库，无第三方 pip 依赖，兼容 Apple Silicon (`arm64`) 与 `amd64` 容器镜像。

## 2. 7 模块职责与依赖拓扑

1. `M1` (`vin_damage_parser`)：校验 17 位 VIN（排除 `I/O/Q`）并推导车架平台，清洗定损行，对 `(claim_id, oem_part_no, panel_side)` 冲突行执行确定性仲裁并输出可导出的冲突表。
2. `M2` (`oem_lexical_recall`)：构建原厂件号、俗称与漆面部位 BM25 倒排索引与车架适配通道；提供 `evaluate_recall_bucket` 处理空正样本与零命中查询，避免除零异常。
3. `M3` (`defect_cooccur_recall`)：严格使用 `[cutoff_utc - lookback_days, cutoff_utc)` 内的历史结案定损单拟合共现统计量，并通过有效掩码保证单条与混长拼批推理得分完全一致。
4. `M4` (`warehouse_stock_sync`)：以 SQLite WAL 持久化区域仓配库存批次、停发状态及 `INTERCHANGE`/`KIT_COMPANION` 双向关联边，支持版本号乐观锁更新与单向缺边扫描修复。
5. `M5` (`recall_lot_blocker`)：维护缺陷批次黑名单与替代件指向图，发布前校验 DAG 无环，并以 `code_version + config_hash + blacklist_version + blacklist_digest + stock_snapshot_version + strict_lot_blocking` 构造缓存失效键。
6. `M6` (`urgency_rank_merger`)：将词法 BM25、车架适配、历史共现三路异构分数统一转换为 RRF 与分位数校准分，按历史展示槽位施加 IPS 逆倾向加权纠偏，结合急配等级与区域仓时效输出最终排序。
7. `M7` (`claim_fulfill_audit`)：将每次调度结果连同库存快照版本、黑名单摘要、拦截明细与冲突记录写入 SQLite WAL，并支持原子临时文件替换导出 JSON 归档。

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
