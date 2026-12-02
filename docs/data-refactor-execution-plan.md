# QuantPilot 数据链路改造执行清单

> 把 `data-update-dev-plan.md`（P0/P1）与 `p2-1-fundamentals-plan.md` 收敛成**按波次、按文件、可回滚**的执行清单。
> 这不是排期表，是提交粒度建议：**一波次一个 PR，先测试后实现，P0/P1/P2 不混提**。
>
> **执行状态（2026-11-27）**：W0–W11 及 P2-2/3/4/5/6 与 H5 数据状态页已全部实施；后端全量 **215 passed**，前端 **13 passed**。剩余仅为外部依赖/基础设施：ClickHouse、分钟线、付费数据源采购。

## 通用规则

1. 每波次独立可回滚；数据文件一律不入库（`.gitignore` 已排除 `sandbox/data/`、`*.bin`，新增 `data/lake/`）。
2. 所有新配置走 `QP_*` 环境变量并同步 `.env.example`，不在代码里写死路径。
3. 现有 160 个测试是全量基线；每波新增测试必须先红后绿。`tests/conftest.py` 已把 `QP_DATABASE_URL` 置为 `none`（内存仓储），不要绕过。
4. 严禁在 P1 阶段把 K 线搬进 PG/Redis——引擎继续吃 qlib binary。
5. 回测结果口径会变：P0-5 起结果必须带口径版本，避免旧结果被误读。

---

## 总览

| 波次 | 主题 | 依赖 | 主要新增 / 修改 | 回滚点 |
|---|---|---|---|---|
| W0 | 配置与测试基线 | — | `config.py`、`.env.example`、`tests/conftest.py` | 单提交还原 |
| W1 | P0-1 快照 + manifest | W0 | `app/data/snapshot.py`、`prepare_data.sh`、`app/api/app.py` | 保留旧数据目录，manifest 可删 |
| W2 | P0-2 qlib 门禁 | W1 | `app/data/quality.py`、`app/data/cli.py`、`executor/sandbox.py` | 关闭 preflight 开关 |
| W3 | P0-3 DatasetResolver 接入 | W0 | `task_service.py`、`tests/test_data_foundry.py` | 配置开关关闭 |
| W4 | P0-4 复权口径 | W0 | `operators.yaml`、`seed.py`、两个模板 | 旧因子保留，新增 `*_adj` |
| W5 | P0-5 回测真实性 | W4 | 两个模板、`strategy_spec.py` | 口径开关 |
| W6 | P1-1 L0 Parquet 真源 | W1 | `app/data/lake.py`、`scripts/data/bootstrap_lake.py` | 只新增分区，不动 qlib |
| W7 | P1-2 日更调度 + 原子切换 | W2, W6 | `app/data/jobs/daily_update.py`、cron、`app/api/app.py` | 保留上一版软链 |
| W8 | P1-3 版本化 L1 + 缓存 | W7 | 两个模板、`codegen_service.py`、`ast_guard.py`、`sandbox.py` | 路径回退到 `current` |
| W9 | P1-4 停牌 / ST / 板块 | W6, W5 | `market_status.py`、两个模板、`tracking/engine.py` | 关闭过滤开关 |
| W10 | P1-5 结果落库 + 快照绑定 | W1 | `db/models.py`、`task_service.py`、`api/deps.py` | 内存仓储仍可用 |
| W11 | P2-1 财报 PIT 接入 | W6 | `app/data/sources/fundamentals.py` 等（见专案） | 只追加 filings/facts |

---

## W0 — 配置与测试基线

**新建 / 修改**

- 新建 `.env.example`（当前仓库没有）：列出如下键，值只给示例，不含密钥。
- `app/core/config.py`：新增
  - `data_snapshot_path: str = ""`（空则取 `qlib_provider_uri/manifest.json`）
  - `stale_days_warn: int = 1`、`stale_days_block: int = 3`
  - `qlib_preflight_enabled: bool = True`
  - `dataset_resolver_enabled: bool = True`
  - `backtest_integrity_version: str = "legacy"`（W5 起切 `t1_open`）
  - `qlib_cache_dir: str = ""`、`data_versions_keep: int = 5`
  - `financial_source: str = "mock"`、`tushare_token: str = ""`、`fin_universes: str = "csi300,csi500"`
- `tests/conftest.py`：增加 `tmp_data_dir` fixture（复制最小 fixture 数据目录，不碰真实 `sandbox/data`）。

**验收**：新增 `tests/test_config.py` 断言默认值与环境变量覆盖；`pytest -q tests/test_config.py` 通过，全量测试不回退。

---

## W1 — P0-1 快照 ID 与 manifest

**新建**

- `app/data/snapshot.py`
  - `build_manifest(provider_uri, source="local") -> dict`：末交易日（`calendars/day.txt` 最后一行）、instrument 数、feature 字段集合、抽样/全量校验和、source、created_at。
  - `snapshot_id = f"{last_trade_date}-{checksum[:8]}"`。
  - `load_manifest(path)`、`assert_fresh(manifest, today, warn/block 阈值)`。
- `tests/test_snapshot.py`：正常目录、缺日历、校验和不一致三种 fixture。

**修改**

- `sandbox/prepare_data.sh:88-89`：解压校验后调用 `python -m app.data.snapshot build --provider-uri "$TARGET_DIR"`；提示语改为"每次更新生成新快照"。
- `app/api/app.py`：新增 `GET /api/v1/data/status`，返回 `snapshot_id / last_trade_date / lag_trading_days / source / freshness`。
- `app/orchestration/task_service.py:166-196`：结果注入 `data_snapshot_id` 与 `backtest_integrity_version`。

**验收**：用 `QP_DATA_ARCHIVE` 跑一次 `prepare_data.sh` 到临时目录，manifest 自动生成；接口返回滞后天数；任务结果带快照 ID。

---

## W2 — P0-2 qlib 数据健康检查与执行门禁

**新建**

- `app/data/cli.py`：统一入口 `python -m app.data.cli check-qlib | snapshot | check-financials`。
- `tests/test_qlib_quality.py`：删字段 / 改日历 / 数据过期 / 目录为空四种坏 fixture。

**修改**

- `app/data/quality.py`：新增 `check_qlib(provider_uri, manifest, today)`，检查日历连续性、末日新鲜度、features 与 instruments 数量、字段齐全、NaN 抽样率、manifest 校验和。复用现有 `QualityReport` 结构。
- `app/services/executor/sandbox.py:72-95`：执行前 preflight；`qlib_preflight_enabled=False` 可绕过（仅调试用）。
- `sandbox/entrypoint.sh:14-18`：保留现有非空检查，不改固定区逻辑。

**验收**：坏 fixture 必须阻断并输出具体原因；正常 fixture 通过；demo runner 不受影响。

---

## W3 — P0-3 DataFoundry 接入 Spec → 代码

**修改**

- `app/orchestration/task_service.py:219-227` 的 `_apply_asset_refs()`：
  - 若 `spec.signal.type == "model"` 且带 `dataset_ref`，调用 `get_data_service().dataset_spec_patch(ref)`；
  - 把返回的 `signals / label / segments / features / dataset_ref` 合并进 `spec.signal.model`；
  - 质量门禁不通过时抛错，任务进入 failed；
  - 受 `dataset_resolver_enabled` 开关控制。
- `tests/test_data_foundry.py`、`tests/test_generation.py`：增加"传 dataset ref → 生成代码含解析表达式/区间"的用例。

**不改**：`codegen_service.py`、两个模板——它们本来就消费 `spec.signal.model`。

**验收**：`dataset://momentum_cn` 生成的 custom handler 配置与资产定义一致；资产版本不匹配时失败并提示。

---

## W4 — P0-4 统一复权口径

**修改**

- `prompts/operators.yaml:5-13`：`fields` 增加 `$adjclose`（`$factor` 已有）。
- `app/data/seed.py`：
  - **不覆盖**旧因子（旧结果要可复现）；新增 `momentum_20d_adj` / `reversal_5d_adj` 等 `*_adj` 变体，表达式改用 `$adjclose`；
  - `low_position_1y` 保持不动并保留"价格位置代理"说明。
- `app/schemas/strategy_spec.py:161,192` 与 `app/data/seed.py:92,99`：新增数据集显式写 `label="Ref($adjclose,-2)/Ref($adjclose,-1)-1"`；旧数据集显式写回旧 label，避免默认值变更导致语义漂移。
- `docs/contracts.md`：补"收益率一律用后复权"的口径条款。

**验收**：`validate_expression("Ref($adjclose,20)")` 通过；新增因子进入 prompt 因子目录；跨除权日样本无人为跳变。

---

## W5 — P0-5 回测真实性修正

**修改**

- `prompts/spec2code/code_template.py`
  - `:95-97`：scores 按 instrument `shift(1)` 后再 rank（信号 T-1）。
  - `:121`：`deal_price` 由变量注入，默认 `"open"`。
  - `:116-123`：`exchange_kwargs` 补 `limit_threshold=0.095`；停牌先用 `volume>0` 代理（W9 换真实状态表）。
  - 成本从 `SPEC["cost"]` 读取，含新增 `slippage_bps`。
- `prompts/spec2code/model_workflow_template.py:148-155`：同步口径（它已有 `limit_threshold`）。
- `app/schemas/strategy_spec.py:225-229`：`Cost` 增可选 `slippage_bps`、`limit_threshold`。
- `tests/test_code_template_execution.py`、`tests/test_model_strategy.py`：A/B 用例断言同日收盘信号不会当日成交。

**验收**：修正前后收益差可解释；两个模板 `exchange_kwargs` 一致；`backtest_integrity_version` 写为 `t1_open`。

---

## W6 — P1-1 L0 Parquet 只追加真源

**新建**

- `app/data/lake.py`：schema 定义、按 `trade_date` 分区写入、只追加校验、`read_partition()`。
- `scripts/data/bootstrap_lake.py`：从现有 qlib bin 一次性回灌 `daily.parquet` + `status.parquet`。
- `tests/test_lake.py`：同日重复导入生成新版本文件、不覆盖；重建抽查误差 < 1e-6。

**修改**

- `.gitignore:18-22` 区块补 `quantpilot-server/data/lake/`。

**验收**：回灌后 L0 可独立重建现有 L1（抽查即可，不必全量）。

---

## W7 — P1-2 日更调度与原子切换

**新建**

- `app/data/jobs/daily_update.py`：拉数 → 写 L0 → `check_qlib()` → dump 到 `cn_data/.staging-<snapshot>` → 原子切 `current` → 冒烟回测 → 刷新 manifest；文件锁 + 重试 + 日志。
- `scripts/cron/quantpilot-data.sh`：Linux 交易日 15:30 调用，支持 `--once`。
- `tests/test_daily_update.py`：注入坏数据验证回滚；并发锁验证。

**修改**

- `app/api/app.py`：新增 `POST /api/v1/data/update`（手动触发）与 `GET /api/v1/data/update/last`。
- `app/core/config.py` 增加调度/保留版本配置（W0 已列）。

**验收**：连续 3 个交易日自动更新；注入坏数据时 `data/status` 仍指向旧快照。

---

## W8 — P1-3 版本化 L1 与持久化缓存

**新建**

- `app/data/versions.py`：`current` 软链解析、保留最近 N 版、清理。

**修改**

- `prompts/spec2code/code_template.py:3-7` 与 `model_workflow_template.py` 的 GENERATED_BLOCK：增加 `PROVIDER_URI = {{PROVIDER_URI}}`，`qlib.init(provider_uri=PROVIDER_URI, ...)`。
  - **不要 `import os`**：`app/services/llm/ast_guard.py:19` 的允许列表没有 `os`，会直接被拒。
- `app/services/llm/codegen_service.py:33-37,77-79`：`_prompt_variables()` 与 `render_deterministic()` 注入 `PROVIDER_URI`（取 `settings.qlib_provider_uri`）。
- `app/services/executor/sandbox.py:137,162`：runner 挂载与环境变量指向解析后的快照目录。
- `app/core/config.py:62`：`qlib_provider_uri` 语义改为"数据根/current"，保留旧值兼容。
- `tests/test_ast_guard.py`、`tests/test_generation.py`：断言生成代码无硬编码 `/data/qlib` 且 AST 仍通过。

**验收**：同 Spec + 同 snapshot 两次回测指标一致；缓存目录按 snapshot 隔离；模板全文搜索无 `/data/qlib` 字面量（容器挂载路径除外）。

---

## W9 — P1-4 停牌 / ST / 板块接入

**新建**

- `app/data/market_status.py`：读取 `status.parquet`，按交易日构造可交易池与限幅字典。
- `tests/test_market_status.py`。

**修改**

- 两个模板：交易池过滤 `suspended=0`、`volume>0`；`limit_threshold` 按板块/ST 取（主板 10% / 创业科创 20% / 北交所 30% / ST 5%）。
- `app/tracking/engine.py`：区分停牌（持仓不动、停牌前价估值）与数据缺失（gap 报错）。

**验收**：停牌标的无成交；ST/板块限幅用例正确；Track journal 能区分两种状态。

---

## W10 — P1-5 结果落库与快照绑定

**修改**

- `app/db/models.py`：新增任务/结果表（`task_id / spec / metrics / series / snapshot_id / integrity_version / created_at`）。
- `app/db/repositories.py`、`app/db/factories.py`：仓储实现与后端切换。
- `app/db/cli.py`：`init-db` 建新表。
- `app/orchestration/task_service.py:178-196`：结果写 PG，内存仓储降级为 fallback。
- `app/api/deps.py`：注入新仓储；`GET /api/v1/tasks/{id}` 返回 `snapshot_id`。
- `tests/test_api.py`、`tests/test_tracking.py`：重启后结果仍在。

**验收**：服务重启后历史任务可查；按 snapshot_id 可复现同组指标；H5 localStorage 历史不受影响。

---

## W11 — P2-1 财报 PIT 接入

按 `docs/p2-1-fundamentals-plan.md` 第 7 节四步执行，文件清单如下：

**新建**

- `app/data/sources/fundamentals.py`（adapter protocol + 工厂）
- `app/data/sources/adapters/{tushare,akshare,mock}.py`
- `app/data/fundamentals/{pit,derive}.py`
- `scripts/data/bootstrap_fundamentals.py`
- `app/data/jobs/fundamentals_daily.py`
- `tests/test_fundamentals_pit.py`

**修改**

- `app/data/quality.py`：新增 `check_financials(df, calendar)`（生效日严格晚于公告日、覆盖率、修订版本、TTM 口径）。
- `app/data/seed.py`：注册 `ds:fin_cn`（`kind=api_external`、`available_date_field="available_at"`）与 `TABLE_COL` 因子；`performance` 留空。
- `.env.example`、`app/core/config.py`：财报源与 token 配置。
- `docs/contracts.md`：字段与口径说明。

**验收**：公告日当天不可见、非交易日顺延、修订版本 asof、10 家公告抽查一致；资产目录能检索到 `roe_ttm` 等因子且无伪造绩效。

---

## 已完成但未纳入 W0–W11 编号的补充项

- **P2-5**：`app/data/export.py` 把 L0 facts 按 PIT asof 对齐后导出为 qlib `<field>.day.bin`。
- **P2-6**：`app/data/evaluation.py` 计算真实 IC/IR 与准入状态；seed 因子绩效已全部留空，不再展示示意先验。
- **P2-2 / P2-3 / P2-4**：资金流、舆情 LLM 派生、成分股/ST/行业历史均已接入 L0 并登记资产。
- **H5 数据状态页**：新 `page-data`，展示快照末日/滞后/快照 ID，支持手动触发更新，离线时明确降级。

## 仍需外部依赖（非代码缺口）

- ClickHouse、分钟线数据源、付费数据源采购、跨设备账号。

## 每波次收尾动作

1. 跑全量 `pytest -q`；新增测试必须全绿。
2. 核对 `.env.example` 与实际新增配置项一致。
3. 数据目录改动只提交脚本与 schema，不提交 Parquet / bin。
4. 在波次说明里写清"口径变化"与"回滚方式"，供后续复现旧结果。
