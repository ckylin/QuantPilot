# P2-1 财报 / 基本面 PIT 接入方案

> 目标：把三大报表和估值指标变成**带可获取时点、可追溯、可回测**的因子，而不是一张"看起来合理"的静态表。
> 依赖：P1-1（L0 只追加真源）。若 P1-1 尚未落地，可先按本文的目录约定写最小 Parquet 落地区，接口保持一致。

---

## 1. 现状与缺口（代码核查）

项目里已经有 PIT 的地基，但没有财报数据源：

| 已有能力 | 位置 | 状态 |
|---|---|---|
| 代码/日期标准化 | `app/data/normalize.py:15-47` | 可用 |
| PIT 对齐 `max(report_date, available_date)` | `app/data/normalize.py:50-65` | 可用，但**没有"次一交易日生效"** |
| PIT 合规门禁 | `app/data/quality.py:78-86` | 只检查字段存在，不校验日期真假 |
| 数据源契约 `point_in_time` / `available_date_field` | `app/data/schemas.py:38-67` | 可用，API 源声称 PIT 时必须给可用日字段 |
| 表列因子 `Factor(kind=TABLE_COL)` | `app/data/schemas.py:125-153`、`app/data/factors.py:58-68` | 解析成 `$column`，但 qlib 还看不到这些字段（P2-5 解决） |
| 低估值代理因子 | `app/data/seed.py:62-64` | 自述"价格位置近似，不是 PE/PB" |
| 文档明确缺口 | `docs/USER-GUIDE.md:341,369`、`docs/design-baseline.md:129` | 用户问 ROE/净利润时明确答"做不到" |

**三个必须补的洞**：① 没有财报 adapter；② 公告日≠可交易日（收盘后披露）；③ 报表修订/多 report_type 会污染历史。

---

## 2. 数据源选型

| 源 | 优点 | 风险 | 用法 |
|---|---|---|---|
| Tushare Pro | `income` / `balancesheet` / `cashflow` / `fina_indicator` 有 `ann_date`、`f_ann_date`、`update_flag`、`report_type`；`daily_basic` 直接给 PE/PB/PS 且天然按交易日 | 有积分门槛，全市场批量接口权限更高；字段口径需锁定 | 首选；通过 `QP_TUSHARE_TOKEN` 注入，按实际权限降级 |
| AKShare（新浪源） | 免费、`stock_financial_report_sina()` 三张表全历史返回，含"公告日期" | 逐只股票请求（约 6000 次），慢且不稳；列名为中文、版本会变 | 冷启动回灌，先覆盖 CSI300/CSI500；带重试与缓存 |
| mock fixture | 可控、可测 | 无真实值 | 单测与离线开发 |

统一接口（新增 `app/data/sources/fundamentals.py`）：

```python
class FinancialSource(Protocol):
    def fetch_statements(self, symbol: str, start: str, end: str) -> pd.DataFrame: ...
    def fetch_daily_basic(self, symbol: str, start: str, end: str) -> pd.DataFrame: ...
```

配置：`QP_FINANCIAL_SOURCE=tushare|akshare|mock`、`QP_TUSHARE_TOKEN`、`QP_FIN_UNIVERSES=csi300,csi500`（首批范围）。

**硬规则**：上游的"更新日期 / 入库时间"只能写进 `ingested_at`，**绝不能当 `available_at`**。可用时点只认实际公告日期（`f_ann_date` 优先，其次 `ann_date` / "公告日期"）。

---

## 3. PIT 时间规则（本方案的核心）

```
报告期 2026-06-30  →  公告日 2026-08-27（盘后）  →  生效 2026-08-28  →  因子可被回测读取
                          ↑ 不能用"更新日期"                ↑ 不能用公告日当天
```

新增 `app/data/fundamentals/pit.py`，**不改动现有 `normalize_frame()` / `pit_align()`**（它们服务 CSV 上传，改了会回归）：

1. `available_at` = 实际公告日；缺失则丢弃该条并记录 gap，不用报告期兜底。
2. `effective_trade_date` = 公告日之后的**下一个交易日**。公告时间未知一律按盘后处理（保守但正确）。
3. 生效日来自 qlib `calendars/day.txt`，不能用自然日 `+1`。
4. asof 规则：对 `(symbol, field)` 在交易日 T 只取 `available_at <= T` 的最后一条；同日多版本取 `update_flag=1`，再取最新 `ingested_at`。
5. 历史面板**不回改**：上游修订产生新版本行，旧快照仍可复现（与 P0-1 快照 ID 绑定）。

验收反例：2026-08-27 及之前的面板里出现 2026 年中报数据 = 失败。

---

## 4. 数据模型与落地区

沿用 `docs/design-baseline.md` §5.5 的 L0 只追加原则，新开两个分区（不碰行情的 `daily.parquet`）：

```
data/lake/filings/ingest_date=YYYY-MM-DD/filings.parquet    # 原始行，永不改写
data/lake/facts/trade_date=YYYY-MM-DD/facts.parquet         # PIT 日面板，可重建
data/lake/meta/fundamentals_sources.json                    # 源、版本、抓取时间
```

**filings（原始层，宽表 + JSON）**

| 列 | 说明 |
|---|---|
| `symbol` | `SH600000` / `SZ000001`，走 `normalize_symbol()` |
| `report_period` | 报告期自然日 |
| `report_type` | 只保留合并报表（Tushare `1` / 新浪"合并期末"） |
| `ann_date` / `f_ann_date` | 公告日期，取实际值 |
| `available_at` | 由上面两列派生的最终可用日 |
| `update_flag` | 修订标识；保留全部版本 |
| `currency` / `source` / `source_row_id` / `ingested_at` | 溯源 |
| `raw_payload` | 上游原始字段 JSON，便于口径变更时重算 |
| 核心指标列 | `revenue`、`op_cost`、`net_profit`、`parent_net_profit`、`ocf`、`total_assets`、`total_liab`、`total_equity`、`total_shares` 等 |

**facts（PIT 日面板，长表）**：`trade_date, symbol, field, value, report_period, available_at, source`。按交易日分区，每天全市场 × 字段集。长表格式便于 P2-5 直接 pivot 成 qlib 的 `<field>.day.bin`。

**v1 字段集**（先少后多）：

- 报表原始：营收、营业成本、净利润、归母净利润、经营现金流净额、总资产、总负债、净资产、货币资金。
- 派生：`roe_ttm`、`revenue_yoy`、`net_profit_yoy`、`ocf_to_net_profit`、`gross_margin`、`debt_to_assets`。
- 估值：`pe_ttm`、`pb`、`ps_ttm`——优先直接取 Tushare `daily_basic`；无权限则暂不提供，不用伪值填充。

TTM 口径：利润表/现金流量表是**年内累计**，先算单季（本期累计 − 上年同期累计），再滚动四季求和；资产负债表是时点值，直接 asof 取最近一期。

---

## 5. 处理流程

| 阶段 | 步骤 | 失败处理 |
|---|---|---|
| 冷启动 | 按 `QP_FIN_UNIVERSES` 取股票列表 → 逐只拉全历史三表 → 写 `filings` → PIT 对齐 + 派生 → 写 `facts` | 单只失败记 gap 并重试 3 次，不中断整批；断点续跑按 `source_row_id` 去重 |
| 日更 | 拉前一日新公告 → 追加 `filings` → 重算受影响 `(symbol, field)` 的 asof 面板 → 写新 `trade_date` 分区 | 保留上一版分区；失败不发布新快照（接入 P1-2 的原子切换） |
| 登记 | `DataService.ingest()` 复用现有标准化/门禁；注册 `ds:fin_cn`（`kind=api_external`、`point_in_time=True`、`available_date_field="available_at"`） | 质量报告未通过则资产状态保持 `draft` |
| 因子化 | 每个字段注册 `Factor(kind=TABLE_COL, table_ref="ds:fin_cn", column=<field>)`，`source_refs=["ds:fin_cn"]` 建血缘 | `performance` 留空，**不许写示意先验**（`seed.py` 的老因子是历史遗留） |
| 可回测 | P2-5 把 facts 导出成 qlib bin，`DatasetResolver` 的 `$roe_ttm` 才能真正执行 | P2-1 验收止于面板 + 资产登记，不假装已完成回测 |

日更脚本：`scripts/data/bootstrap_fundamentals.py` 与 `app/data/jobs/fundamentals_daily.py`；后者由 P1-2 的调度器调用，也支持手动执行。

---

## 6. 质量门禁与验收

扩展 `app/data/quality.py`，新增 `check_financials(df, calendar)`：

1. `effective_trade_date` 严格大于 `available_at`，且在交易日历中存在；
2. `available_at` 非空率 100%，`report_type` 全为合并报表；
3. 核心字段覆盖率：CSI300 ≥ 95%、CSI500 ≥ 90%，低于阈值阻断发布；
4. 单位一致性：营收/净利/现金流同量纲（元），百分比字段 0–1 或 0–100 全表统一；
5. 修订版本可追溯：同一 `(symbol, report_period)` 多条时 `update_flag` 唯一且历史行未被覆盖；
6. 随机抽 10 家与公告原文核对生效日。

新增 `tests/test_fundamentals_pit.py`，至少覆盖：盘后公告次日生效、公告日当天不可见、非交易日顺延、修订版本 asof、缺失公告不回退到报告期、TTM 单季差分正确。

---

## 7. 实施顺序与文件清单

| 步骤 | 产物 | 完成标志 |
|---|---|---|
| 1 | `app/data/sources/fundamentals.py`、`adapters/{tushare,akshare,mock}.py`、`app/data/fundamentals/{pit,derive}.py` | mock 单测全绿；真实 adapter 取回一只股票三张表 |
| 2 | `scripts/data/bootstrap_fundamentals.py` + `data/lake/*` 分区 | CSI300 全量回灌完成，facts 面板可查 |
| 3 | 扩展 `quality.py`、`seed.py` 登记 `ds:fin_cn` 与因子资产、血缘 | 资产目录能检索到 `roe_ttm` 等因子且无伪造绩效 |
| 4 | `app/data/jobs/fundamentals_daily.py` 接入 P1-2 调度 | 连续 3 个交易日自动更新且失败可回滚 |

不改动：`app/orchestration/task_service.py`、两个回测模板、`prompts/operators.yaml`——这些属于 P2-5，避免一次提交横跨太多模块。

---

## 8. 风险与未决项

- **权限与合规**：Tushare 财报接口有积分门槛，AKShare 依赖第三方站点且条款可能变化；先确认账号权限与用途，商业化前复核授权。
- **披露时间精度**：多数源只给日期不给时刻，统一按盘后处理会牺牲半天信息，但杜绝偷价；若后续拿到带时刻的数据可再收紧。
- **幸存者偏差**：只用当前成分股回灌会高估因子表现；P2-4 补齐成分股历史后需重算。
- **行业/市值中性化**：P2-1 不做，留给 P2-6 的真实 IC/IR 评测，否则因子纯度会被行业暴露污染。
- **数据体积**：全市场长表面板约每年千万级行，按 `trade_date` 分区 + zstd 压缩；不要写进 PG。
