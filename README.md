> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 新能源钣喷件急配召回引擎 (`auto_body_part_recall`)

面向事故车定损配件调度员的纯后端急配召回与缺陷件禁售阻断系统，基于 Python 3.11 标准库运行（零第三方依赖），集成 SQLite WAL 持久化、CLI 命令行与 `ThreadingHTTPServer` JSON API。

## 核心业务能力

- 接收新能源事故车 17 位 VIN 与定损损伤件清单，完成车架平台识别、脏数据隔离以及重复业务键冲突归因导出。
- 并行运行原厂件号词法 BM25 召回、车架平台部位适配召回与历史事故共现召回，严格以 `cutoff_utc` 截断历史统计防止未来数据穿越。
- 强联动区域仓配库存（含停发状态与双向互换件一致性核验）以及厂端缺陷批次召回黑名单，在排序前阻断问题批次并引导可用替代件。
- 采用尺度不变的 RRF + 分位数校准与 IPS 曝光位置去偏融合三路召回，叠加急配等级与区域仓时效生成审计台账。
- 【M8 批量配货回执】复用现有 M6 召回排序对多件定损单批量出单：出单事务内重读主仓实余并条件扣减，并发停发/减库存只认仍能发的余量；幂等键保证网关超时同单重试拿回原回执、不重复扣库；回执永久固化当时配货与库存摘要；按开工时限与交车时限做齐套保护的唯一批次仲裁并在回执交代依据。

## 模块划分（8 个独立子包）

| 编号 | 子包目录 | 职责 |
|---|---|---|
| M1 | `src/auto_body_part_recall/vin_damage_parser/` | VIN 校验、定损配件清洗、脏行隔离与重复业务键冲突归因导出 |
| M2 | `src/auto_body_part_recall/oem_lexical_recall/` | 原厂件号/俗称 BM25 倒排召回、车架适配召回与空正样本安全评估 |
| M3 | `src/auto_body_part_recall/defect_cooccur_recall/` | 历史定损共现召回、历史时间窗防穿越拟合与混长拼批一致性推理 |
| M4 | `src/auto_body_part_recall/warehouse_stock_sync/` | 区域仓配库存与停发状态 WAL 持久化、双向件号引用核验与乐观锁更新、出单条件扣减原语 |
| M5 | `src/auto_body_part_recall/recall_lot_blocker/` | 缺陷批次召回黑名单强拦截、替代链环检测与配置/版本摘要缓存失效 |
| M6 | `src/auto_body_part_recall/urgency_rank_merger/` | 三路异构分数分位数/RRF 校准、IPS 曝光去偏与急配时效排序 |
| M7 | `src/auto_body_part_recall/claim_fulfill_audit/` | 绑定仓配版本与缺陷拦截快照的急配审计台账持久化与原子 JSON 导出 |
| M8 | `src/auto_body_part_recall/batch_fulfillment/` | 批量配货回执：召回排序复用、实余核验与条件扣库、幂等重试、不可变库存快照、开工/交车时限齐套仲裁 |

## 快速运行

```bash
# 1. 运行全量单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 批量定损单急配召回演示
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli \
  --runtime-dir /tmp/abpr_demo \
  batch-dispatch --input-file sample_data/normal_claim_orders.json

# 3. 脏数据、重复键冲突、单向边、陈旧锁与循环替代演练
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli \
  --runtime-dir /tmp/abpr_demo \
  drill-dirty

# 3b. M8 钣喷急配批量出单演练：唯一批次仲裁、超时同单重试、停发后原回执可查
bash scripts/run_batch_fulfill_demo.sh
# 或单步执行（先应用 sample_data/batch_fulfill_stock_setup.json 的减库存/停发）
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli \
  --runtime-dir /tmp/abpr_fulfill_demo \
  fulfill-batch --input-file sample_data/batch_fulfill_orders.json \
  --stock-setup-file sample_data/batch_fulfill_stock_setup.json

# 4. 检查审计回执并原子导出归档
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli \
  --runtime-dir /tmp/abpr_demo \
  audit-trail --export-archive

# 5. 启动 HTTP 服务（容器默认映射 18328 -> 8000）
PYTHONPATH=src python3 -m auto_body_part_recall.main_cli serve --host 0.0.0.0 --port 8000
```

## 文档导航

- 技术规格与陷阱矩阵：`docs/SPEC.md`
- 深度登记与模块不变量：`docs/DEPTH.md`
- HTTP 与 CLI 接口手册：`docs/API_GUIDE.md`
