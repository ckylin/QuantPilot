# QuantPilot 数据持续完善开发计划表（P0 / P1）

## 目标与范围

解决两件事：**数据能持续更新**，以及**更新后的数据能被回测可信地消费**。

当前基线：`sandbox/data/cn_data` 是唯一行情副本，靠 `sandbox/prepare_data.sh` 整包下载覆盖（约 6.2 万个 `.bin` 小文件），无快照版本、无健康检查；回测模板硬编码 `qlib.init(provider_uri="/data/qlib")`；`dataset_ref` 只写入 Spec 未参与代码生成。详见 `docs/design-baseline.md` §5.4–5.7、`docs/DEPLOYMENT.md` §8。

**本次范围**：P0 = 让结果可信（快照、门禁、链路接通、口径修正）；P1 = 让更新自动（L0 真源、日更调度、版本切换、停牌/ST、结果落库）。

**规模定义**：S = 单点改动 / 可独立提交；M = 多文件联动 + 单测；L = 新模块 + 调度或联调。此为改动面评估，不含排期承诺。

---

## P0 — 让结果可信

| 编号 | 任务 | 具体改动（代码位置） | 验收标准 | 依赖 | 规模 |
|---|---|---|---|---|---|
| P0-1 | 数据快照 ID 与 manifest | 新增 `quantpilot-server/app/data/snapshot.py`：`build_manifest(provider_uri)` 计算 `snapshot_id`（数据末日 + 校验和前 8 位）、`last_trade_date`、`instrument_count`、`feature_fields`、`source`、`created_at`，写入 `sandbox/data/cn_data/manifest.json`；`sandbox/prepare_data.sh` 末尾调用；`app/core/config.py` 增加快照路径与陈旧阈值；`app/api/app.py` 增加 `GET /api/v1/data/status`；`app/orchestration/task_service.py` 把 `snapshot_id` 注入结果 | `prepare_data.sh` 完成后 manifest 自动生成；接口返回数据末日与滞后交易日数；任务结果携带 `snapshot_id`；单测覆盖 manifest 缺失/损坏 | — | S |
| P0-2 | qlib 数据健康检查与执行门禁 | 扩展 `app/data/quality.py` 增加 `check_qlib()`：日历连续性、末日新鲜度、features/instruments 数量一致、字段齐全、NaN 抽样率、manifest 校验和；新增 CLI `python -m app.data.quality check-qlib`；`app/services/executor/sandbox.py` 执行前 preflight，失败直接返回原因 | 人为破坏 fixture（删字段 / 改日历 / 数据过期）均能阻断回测并给出具体原因；正常数据通过；至少 5 个用例 | P0-1 | M |
| P0-3 | DataFoundry 接入 Spec → 代码链路 | `app/orchestration/task_service.py:219` 的 `_apply_asset_refs()` 调用 `app/data/resolver.py:DatasetResolver.to_strategy_spec_patch()`，把解析出的 `signals / label / segments / dataset_ref` 合并进 `spec.signal.model`（`codegen_service.py` 与两个模板无需改）；`tests/test_data_foundry.py` 增加端到端用例 | 传 `dataset://<id>` 时生成代码包含资产解析出的表达式与区间；资产版本不匹配或质量门禁未通过时任务失败并提示原因；`dataset_ref` 不再只是字符串记录 | — | M |
| P0-4 | 统一复权口径 | `prompts/operators.yaml` 白名单加入 `$adjclose`、`$factor`；`app/data/seed.py` 预置因子与 `prompts/spec2code/model_workflow_template.py:80` 默认 label 改用后复权 `$adjclose`；`docs/contracts.md` 写明"收益率一律用后复权" | 跨除权日的价格序列无人为跳变；新字段进入 prompt 提示与 AST 白名单；回归测试覆盖含分红样本 | — | S |
| P0-5 | 回测真实性修正（偷价 / 涨跌停 / 停牌） | `prompts/spec2code/code_template.py`：打分后按 instrument `shift(1)`、`deal_price="open"`、补 `limit_threshold=0.095`、以 `volume>0` 剔除停牌、滑点与成本从 Spec 读取；`model_workflow_template.py` 同步口径；`app/schemas/strategy_spec.py:Cost` 增可选 `slippage_bps` / `limit_threshold` | 同一策略修正前后收益差可解释；测试断言"当日信号不会以当日收盘成交"；两个模板的 `exchange_kwargs` 口径一致 | P0-4 | M |

**P0 完成标志**：同一份数据 + 同一份 Spec 的结果可复现，结果带快照 ID；资产门禁与数据门禁能真正阻断任务；偷价路径已消除。

---

## P1 — 让更新自动

| 编号 | 任务 | 具体改动（代码位置） | 验收标准 | 依赖 | 规模 |
|---|---|---|---|---|---|
| P1-1 | L0 Parquet 只追加真源 | 新增 `app/data/lake.py`（schema、按 `trade_date` 分区写入、只追加校验）与 `scripts/data/bootstrap_lake.py`（从现有 qlib bin 一次性回灌）；每日落 `data/lake/trade_date=YYYY-MM-DD/daily.parquet` 与 `status.parquet`（`symbol / board / is_st / suspended / source / ingested_at`）；目录加入 `.gitignore` | 同一交易日重复导入生成新版本文件而非覆盖；从 L0 重建的 L1 与现有 bin 抽查误差 < 1e-6；历史修订留下可追溯记录 | P0-1 | L |
| P1-2 | 日更调度与原子切换 | 新增 `app/data/jobs/daily_update.py`：拉当日全市场 → 写 L0 → 跑 `check_qlib()` → dump 到 `cn_data/.staging-<snapshot>` → 原子切换 `current` 软链 → 冒烟回测 → 刷新 manifest；用 Linux cron（或 APScheduler）在交易日 15:30 后触发；文件锁避免并发，失败保留上一版本并记日志 | 连续 5 个交易日自动更新；注入坏数据时自动回滚且 `data/status` 仍指向旧快照；无并发重复运行；日志含每步耗时与失败原因 | P1-1, P0-2 | L |
| P1-3 | 版本化 L1 与持久化缓存 | 数据目录改为 `sandbox/data/cn_data/<snapshot_id>/` + `current` 软链；`app/core/config.py:62` 的 provider_uri 指向 current；两个模板的 `qlib.init` 改为读取 `QLIB_PROVIDER_URI`（runner 已在 `app/services/executor/sandbox.py:137,162` 设置）；qlib ExpressionCache / DatasetCache 落盘并按 snapshot 隔离，保留最近 N 个版本 | 同 Spec + 同 snapshot 两次回测指标一致；模板中不再出现硬编码 `/data/qlib`；缓存命中耗时下降并记录基线 | P1-2 | M |
| P1-4 | 停牌 / ST / 板块接入回测与 Track | 两个模板从 L0 `status.parquet` 构造可交易池（`suspended=0` 且 `volume>0`），按板块 / ST 设置 `limit_threshold`（主板 10% / 创业与科创 20% / 北交所 30% / ST 5%）；`app/tracking/engine.py` 用停牌语义记账（持仓不动、按停牌前价估值），缺数据仍报 gap | 停牌标的不会出现在成交明细；ST / 板块用例限幅正确；Track journal 能区分"停牌"与"数据缺失" | P1-1, P0-5 | L |
| P1-5 | 回测结果持久化与快照绑定 | `app/db/models.py` 增加任务 / 结果表（`task_id / spec / metrics / series / snapshot_id / created_at`）；`app/orchestration/task_service.py` 由内存仓储改为写 PG；`GET /api/v1/tasks/{id}` 返回 `snapshot_id`；提供按 snapshot 查询 | 服务重启后历史结果仍在；按 `snapshot_id` 可取回同一组指标；与 H5 的 localStorage 历史不冲突 | P0-1 | M |

**P1 完成标志**：交易日结束无需人工介入即可产出新快照；回测与观察期都跑在明确版本的数据上；失败可回滚、结果可追溯。

---

## 执行顺序

| 里程碑 | 任务顺序 | 产出 |
|---|---|---|
| M1 数据可信 | P0-1 → P0-2；P0-3、P0-4 可并行；P0-5 在 P0-4 之后 | 结果带快照、门禁生效、DataFoundry 真正参与回测、偷价消除 |
| M2 日更闭环 | P1-1 → P1-2 → P1-3 | L0 只追加真源 + 每日自动更新 + 版本化切换与缓存 |
| M3 真实性闭环 | P1-4 → P1-5（P1-4 依赖 P0-5，P1-5 依赖 P0-1） | 停牌/涨跌停真实约束 + 结果落库可复现 |
| M4 信息面扩展 | P2-1 → P2-5 → P2-6 先闭环，再并行 P2-2 / P2-3 / P2-4 | 基本面 / 资金 / 事件因子可进入回测，且带真实 IC/IR 与 PIT 保护 |

## P2 — 非行情数据（策略的信息面）

行情只回答"价格怎么走"，不回答"为什么走"。只靠 OHLCV 的策略容易在同质化信号里打转，至少要补四类信息：**基本面**（盈利、估值、现金流）、**资金与交易行为**（北向、融资融券、龙虎榜、大宗）、**事件与情绪**（公告、研报、新闻，用 LLM 派生因子）、**市场结构**（指数成分变动、ST/行业/停牌历史——P1-1 的 `status.parquet` 已开口）。

关键约束：所有非行情数据必须带 **`available_at`（可获取时点）** 并按生效日对齐，否则就是未来函数。`app/data/normalize.py` 已有 PIT 对齐（`effective = max(report_date, available_date)`）、`app/data/quality.py` 已有 PIT 检查，可直接复用。

| 编号 | 任务 | 具体改动（代码位置） | 验收标准 | 依赖 | 规模 |
|---|---|---|---|---|---|
| P2-1 | 财报 / 基本面 PIT 接入 | 新增 `app/data/sources/fundamentals.py`：营收、净利、ROE、经营现金流、股本、PE/PB/PS；`app/data/normalize.py` 用 `max(report_date, announce_date)` 定生效日；落 L0 `facts.parquet` | 任一财报在公告日之前不可见；抽查 10 家公司的生效日与公告一致 | P1-1 | L |
| P2-2 | 资金流与交易异动 | adapter 接北向资金、主力净流入、融资融券余额、龙虎榜、大宗交易，按日落 L0，并登记为 `Factor(kind=TABLE_COL)` | 字段有来源与时间戳；按日覆盖率可统计；缺失日不前向填充超过配置上限 | P1-1 | M |
| P2-3 | 公告 / 舆情与 LLM 派生因子 | 采集公告与新闻元数据（`published_at`、来源、关联标的），LLM 输出情绪 / 事件标签，按 `available_at` 生效；复用 `Factor(kind=LLM_DERIVED)` | 每条派生因子可追溯到原文与时间；发布前信息不进入回测 | P1-1, P0-3 | L |
| P2-4 | 市场结构与成分股变动 | 在 P1-1 `status.parquet` 上补指数成分调整、IPO/退市、行业分类、ST 变更历史；universe 按生效日回放 | 回测不会用到"当时尚未纳入"的成分股；ST 状态按历史时点正确 | P1-4 | M |
| P2-5 | 因子入 qlib 的桥接 | 新增 `scripts/data/export_factors_to_qlib.py`：L0 因子按生效日 asof 对齐后写成 `features/<symbol>/<field>.day.bin`；`prompts/operators.yaml` 同步白名单；禁止未来值填充 | `$pe_ttm`、`$north_flow` 等可被 qlib 表达式引用；PIT 单测通过 | P1-3, P2-1 | L |
| P2-6 | 因子准入与真实 IC/IR | 用 L2 DuckDB/Parquet 计算 IC/IR、分位收益、换手、行业/市值中性化；替换 `app/data/seed.py` 与 `app/models/registry.py` 的手写先验 | 因子卡显示可复现的真实计算值；不达标因子不得发布 | P2-5 | L |

**先把 P2-1 → P2-5 → P2-6 这条闭环打通再扩数据源**，否则只是堆字段。`app/data/resolver.py:103` 的 `_factor_expression()` 对 `TABLE_COL` 返回 `$column`——但 qlib 目前看不见这些字段，P2-5 就是补这个断点。

## 边界与风险

- **暂不做**：ClickHouse 与分钟线、付费数据源的商业采购、H5 数据状态页、跨设备账号——均归更后续阶段。
- **数据源合规**：`chenditc/investment_data` 为社区源，商用授权需先确认（`docs/design-baseline.md` §7）。切换上游时只替换 L0 adapter，不改下游。
- **调度落点**：Windows 开发机不适合跑 cron，P1-2 的调度器放 Linux 机器；本机仍可手动触发同一脚本。
- **性能**：6.2 万小文件放 NAS 冷启动慢，按 P1-3 的版本目录 + 本地 SSD 缓存缓解；不要在 P1 阶段引入数据库替 qlib 存 K 线。
- **口径变更提示**：P0-5 会系统性降低历史回测收益，需在结果中标注使用的口径版本，避免被误读为策略退化。
