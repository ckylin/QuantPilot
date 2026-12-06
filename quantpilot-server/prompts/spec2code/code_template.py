# ============ GENERATED_BLOCK (START) — LLM 仅可修改本区域 ============
# 以下内容由 Stage B 生成；AST 检查器只放行此区域内的赋值语句。
SPEC = {{SPEC_DICT}}
EXPRESSION = {{EXPRESSION}}
FILTERS = {{FILTERS}}
STRATEGY_KWARGS = {{STRATEGY_KWARGS}}
INTEGRITY_VERSION = {{INTEGRITY_VERSION}}
PROVIDER_URI = {{PROVIDER_URI}}
CACHE_DIR = {{CACHE_DIR}}
STATUS_PATH = {{STATUS_PATH}}
# ============ GENERATED_BLOCK (END) ====================================

# ============ 固定 runner — 任何策略共用，禁止修改 =====================
import json
import math

import pandas as pd
import qlib
from qlib.constant import REG_CN
from qlib.data import D
from qlib.contrib.strategy import TopkDropoutStrategy
from qlib.contrib.evaluate import backtest_daily as qlib_backtest, risk_analysis


def _apply_filters(instruments, filters, start, end):
    """在打分前按 filters 过滤标的（多个条件取并集：满足任一即保留）。

    过滤针对每个标的的“最新一个交易日”取值判断（如最新价 > 5 剔除低价股），
    避免全历史 every-day 交集导致标的池被过度削减。
    """
    if not filters:
        # instruments 可能是 D.instruments() 返回的配置 dict（如 csi300），
        # 必须原样返回；list(dict) 会变成 ["market","filter_pipe"] 破坏配置。
        return instruments
    kept = set()
    for f in filters:
        values = D.features(instruments, [f["field"]], start, end, freq="day")
        series = values.iloc[:, 0]
        # 取每个标的最后一个交易日的取值
        latest = series.groupby(level="instrument").tail(1)
        passed = _compare(latest, f["op"], f["value"])
        kept |= set(passed[passed].index.get_level_values("instrument"))
    return sorted(kept) if kept else instruments


def _compare(series, op, value):
    return {
        "gt": series > value, "gte": series >= value,
        "lt": series < value, "lte": series <= value,
        "eq": series == value, "ne": series != value,
    }[op]


def _load_market_status(end):
    """W9: 读取 L0 状态快照；读不到就返回空表，保持旧行为。"""
    try:
        status = pd.read_parquet(STATUS_PATH)
    except Exception:
        return pd.DataFrame()
    if status.empty or "trade_date" not in status.columns:
        return status
    status = status[status["trade_date"].astype(str) <= str(end)[:10]]
    if status.empty:
        return status
    latest = status["trade_date"].astype(str).max()
    return status[status["trade_date"].astype(str) == latest]


def _apply_market_status(instruments, end):
    if isinstance(instruments, dict):
        return instruments
    status = _load_market_status(end)
    if status.empty or "suspended" not in status.columns:
        return instruments
    allowed = set(
        status.loc[status["suspended"].astype(bool) == False, "symbol"].astype(str)
    )
    filtered = [symbol for symbol in instruments if str(symbol) in allowed]
    return filtered or instruments


def _status_limit_threshold(instruments, end, default):
    """qlib 只接受单一限幅，取组合内最保守的一档。"""
    if isinstance(instruments, dict):
        return default
    status = _load_market_status(end)
    if status.empty or "symbol" not in status.columns:
        return default

    def _limit(row):
        if bool(row.get("is_st", False)):
            return 0.05
        code = str(row["symbol"]).upper()
        board = str(row.get("board", "")).upper()
        if board == "BJ" or code.startswith("BJ"):
            return 0.30
        if board in {"CYB", "KC", "GEM", "STAR"} or code.startswith("SZ30") or code.startswith("SH688"):
            return 0.20
        return 0.10

    limits = {str(row["symbol"]): _limit(row) for _, row in status.iterrows()}
    chosen = [limits[str(symbol)] for symbol in instruments if str(symbol) in limits]
    return min(chosen) if chosen else default


def _downsample(series, max_points=500):
    """净值/回撤序列裁剪降采样，避免大 payload。"""
    if len(series) <= max_points:
        return series
    step = math.ceil(len(series) / max_points)
    return series.iloc[::step]


def _to_records(series, key):
    return [{"date": str(idx), "value": float(val)} for idx, val in series.items()]


def _compound_annual(nav):
    """复利年化（CAGR）：净值曲线的真实年化增速，而不是日均收益×252。"""
    if len(nav) < 2 or nav.iloc[-1] <= 0:
        return 0.0
    days = (nav.index[-1] - nav.index[0]).days
    years = max(days / 365.25, 1 / 365.25)
    return float(nav.iloc[-1] ** (1.0 / years) - 1.0)


def _sharpe(ret):
    if len(ret) < 2:
        return 0.0
    std = float(ret.std(ddof=1))
    if not std or not math.isfinite(std):
        return 0.0
    return float(ret.mean() / std * math.sqrt(252.0))


def _segment_metrics(ret, span):
    """按 Spec 的 in_sample / out_sample 区间切分收益，返回标准化指标。"""
    if not span:
        return {}
    try:
        sub = ret.loc[str(span["start"]):str(span["end"])]
    except Exception:
        return {}
    if sub.empty:
        return {}
    nav = (1 + sub).cumprod()
    drawdown = nav / nav.cummax() - 1
    return {
        "annual_return": _compound_annual(nav),
        "sharpe": _sharpe(sub),
        "max_drawdown": float(drawdown.min()) if len(drawdown) else 0.0,
    }


def _apply_drawdown_guard(ret, limit, exit_cost):
    """组合回撤触线后清仓并保持空仓；返回 (调整后收益, 风控记录)。

    触发日收盘确认回撤已越线，按当日收盘清仓（扣一次卖出成本），
    之后不再交易。这是日频数据下可执行、可解释的止损近似，不做未来函数。
    """
    if not limit or limit <= 0 or ret.empty:
        return ret, None
    nav = (1 + ret).cumprod()
    drawdown = nav / nav.cummax() - 1
    breached = drawdown[drawdown <= -float(limit)]
    if breached.empty:
        return ret, None
    trigger = breached.index[0]
    adjusted = ret.copy()
    pos = adjusted.index.get_loc(trigger)
    adjusted.iloc[pos] -= float(exit_cost)
    if pos + 1 < len(adjusted):
        adjusted.iloc[pos + 1:] = 0.0
    return adjusted, {
        "max_drawdown": float(limit),
        "triggered": True,
        "trigger_date": str(trigger)[:10],
        "action": "回撤触线后按当日收盘清仓，之后保持空仓至回测结束",
        "exit_cost": float(exit_cost),
    }


def _contributions(positions, start, end, initial_capital, limit=6):
    """逐股收益贡献 = Σ(前一日权重 × 次日涨跌)，按贡献从高到低取前 N。

    与净值同源（都用持仓权重和收盘价），不是用当前持仓反推全期收益。
    """
    if not positions:
        return []
    dates = sorted(positions)
    codes = set()
    for dt in dates:
        try:
            codes.update(positions[dt].get_stock_list())
        except Exception:
            continue
    if not codes:
        return []
    try:
        px = D.features(sorted(codes), ["$close"], start, end, freq="day")["$close"].unstack(level="instrument")
    except Exception:
        return []
    acc = {code: 0.0 for code in codes}
    for prev_dt, next_dt in zip(dates, dates[1:]):
        try:
            weights = positions[prev_dt].get_stock_weight_dict(only_stock=False)
        except Exception:
            continue
        if next_dt not in px.index or prev_dt not in px.index:
            continue
        day_ret = (px.loc[next_dt] / px.loc[prev_dt] - 1).to_dict()
        for code, weight in weights.items():
            value = day_ret.get(code)
            if value is None or not math.isfinite(float(value)):
                continue
            acc[code] = acc.get(code, 0.0) + float(weight) * float(value)
    rows = [
        {"name": str(code), "ret": float(value), "amount": float(value) * float(initial_capital)}
        for code, value in acc.items() if abs(value) > 1e-8
    ]
    rows.sort(key=lambda item: item["ret"], reverse=True)
    return rows[:limit]


def _latest_holdings(positions, start, end, limit=6):
    """最新一日的真实持仓与当日涨跌（不是按信号重算，避免与成交结果不一致）。"""
    if not positions:
        return []
    try:
        last_dt = max(positions)
        pos = positions[last_dt]
        weights = pos.get_stock_weight_dict(only_stock=False)
    except Exception:
        return []
    codes = [c for c, w in weights.items() if w and w > 0]
    if not codes:
        return []
    day_ret = {}
    try:
        px = D.features(codes, ["$close"], start, end, freq="day")["$close"].unstack(level="instrument")
        if len(px) >= 2:
            day_ret = (px.iloc[-1] / px.iloc[-2] - 1).to_dict()
    except Exception:
        day_ret = {}
    rows = []
    for code in sorted(codes, key=lambda c: weights[c], reverse=True)[:limit]:
        value = day_ret.get(code)
        rows.append({
            "name": str(code),
            "weight": float(weights[code]),
            "ret": float(value) if value is not None and math.isfinite(float(value)) else 0.0,
        })
    return rows


def _json_safe(obj):
    """递归把 NaN/Inf 清洗成 None，保证 JSON 可被前端 JSON.parse 消费。"""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def _init_qlib():
    """W8: 路径来自生成块变量；缓存按快照目录隔离。"""
    kwargs = {"provider_uri": PROVIDER_URI, "region": REG_CN}
    if CACHE_DIR:
        try:
            qlib.init(
                **kwargs,
                expression_cache={"class": "DiskExpressionCache",
                                  "kwargs": {"cache_dir": CACHE_DIR}},
                dataset_cache={"class": "DiskDatasetCache",
                               "kwargs": {"cache_dir": CACHE_DIR}},
            )
            return
        except TypeError:
            pass
    qlib.init(**kwargs)


def run():
    _init_qlib()

    universe_cfg = SPEC["universe"]
    instruments = (
        D.instruments(universe_cfg["name"])
        if universe_cfg["type"] == "builtin"
        else universe_cfg["custom_symbols"]
    )
    dr = SPEC["date_range"]
    start, end = dr["start"], dr["end"]

    # qlib 0.9.7 backtest 的 get_step_time 会访问 calendar[index+1]；若 end 落在
    # 数据日历最后一天会 IndexError。用真实交易日历把 end 收敛到倒数第二天。
    try:
        _cal = D.calendar(start_time=start, end_time=end)
        if len(_cal) >= 2:
            end = str(_cal[-2])[:10]
    except Exception:
        pass

    instruments = _apply_filters(instruments, FILTERS, start, end)
    instruments = _apply_market_status(instruments, end)

    # 打分：按表达式取值，横截面排序。
    # TopkDropoutStrategy 内部按 signal **降序**取前 topk，所以这里要把"越小越好"
    # 翻成"分数越高越好"：direction=asc 时 rank 必须降序，否则会精确选到最差的一批。
    scores = D.features(instruments, [EXPRESSION], start, end, freq="day").iloc[:, 0]
    if INTEGRITY_VERSION == "t1_open":
        # W5: 信号只能用 T-1 及之前的数据；T 日开盘成交，消除当日收盘偷价。
        scores = scores.groupby(level="instrument").shift(1)
        deal_price = "open"
    else:
        deal_price = "close"
    is_asc = STRATEGY_KWARGS["signal_direction"] == "asc"
    signal = scores.groupby(level="datetime").rank(ascending=not is_asc, pct=True)

    # 调仓频率：TopkDropoutStrategy 每个交易日都会按 signal 调仓，signal 每日变化
    # 就会变成"日频换手"（成本被放大一个数量级）。这里把信号冻结到调仓日，
    # 非调仓日沿用上一次的目标组合，只在调仓日允许整组替换。
    rb_freq = str((SPEC.get("rebalance") or {}).get("freq", "day"))
    n_drop = STRATEGY_KWARGS["n_drop"]
    if rb_freq in ("week", "month"):
        wide = signal.unstack(level="instrument")
        period = pd.Series(
            wide.index.to_period("M" if rb_freq == "month" else "W"),
            index=wide.index,
        )
        first_of_period = ~period.duplicated()
        signal = wide.where(first_of_period, axis=0).ffill().stack()
        n_drop = STRATEGY_KWARGS["topk"]

    strategy = TopkDropoutStrategy(
        signal=signal,
        topk=STRATEGY_KWARGS["topk"],
        n_drop=n_drop,
    )
    cost = SPEC.get("cost", {})
    slippage = float(cost.get("slippage_bps", 0.0)) / 10000.0
    # backtest_daily() 是 qlib 0.9.7 的兼容封装：内部构造 SimulatorExecutor，
    # 返回 (report_df, positions)，report_df 含 return / cost / bench / turnover 列。
    benchmark = SPEC.get("benchmark", "csi300")
    if benchmark in ("csi300", "csi500", "csi1000"):
        benchmark = {"csi300": "SH000300", "csi500": "SH000905", "csi1000": "SH000852"}[benchmark]
    report, positions = qlib_backtest(
        start_time=start,
        end_time=end,
        strategy=strategy,
        account=SPEC.get("account", {}).get("initial_capital", 100000000),
        benchmark=benchmark,
        exchange_kwargs={
            "freq": "day",
            "open_cost": cost.get("open_cost", 0.001) + slippage,
            "close_cost": cost.get("close_cost", 0.001) + slippage,
            "min_cost": cost.get("min_cost", 5.0),
            "deal_price": deal_price,
            "limit_threshold": _status_limit_threshold(
                instruments, end, cost.get("limit_threshold", 0.095)
            ),
        },
    )

    ret = report["return"]
    risk_cfg = SPEC.get("risk") or {}
    risk_control = None
    if risk_cfg.get("max_drawdown"):
        # 先按风控口径调整收益序列，再算净值/指标，避免"报告说回撤 60%，
        # 实际配置了 -20% 止损却没生效"。
        ret, risk_control = _apply_drawdown_guard(
            ret, risk_cfg["max_drawdown"], float(cost.get("close_cost", 0.001)) + slippage
        )

    # risk_analysis 返回 DataFrame（index=指标名, column="risk"）；夏普仍取 qlib IR。
    analysis = risk_analysis(ret)
    def _metric(name, default=0.0):
        try:
            return float(analysis.loc[name, "risk"])
        except (KeyError, TypeError):
            return default
    sharpe = _metric("information_ratio")  # qlib IR 即夏普式风险收益比
    nav = (1 + ret).cumprod()
    drawdown = nav / nav.cummax() - 1
    annual = _compound_annual(nav)
    mdd = float(drawdown.min()) if len(drawdown) else 0.0
    bench_nav = ((1 + report["bench"]).cumprod()
                 if "bench" in report else pd.Series(dtype="float64"))
    turnover_val = float(report["turnover"].mean()) if "turnover" in report else 0.0
    calmar = float(annual / abs(mdd)) if mdd else 0.0
    in_sample = _segment_metrics(ret, dr.get("in_sample"))
    out_sample = _segment_metrics(ret, dr.get("out_sample"))
    # 止损触发后已经清仓，不能再展示"历史最后一天持仓"。
    holdings = ([] if (risk_control and risk_control.get("triggered"))
                else _latest_holdings(positions, start, end, limit=min(6, STRATEGY_KWARGS["topk"])))
    contributions = _contributions(
        positions, start, end,
        float(SPEC.get("account", {}).get("initial_capital", 100000000)),
    )

    # ---- 标准化输出（前后端唯一契约）----
    result = {
        "task_id": "{{TASK_ID}}",
        "status": "done",
        "spec": SPEC,
        "metrics": {
            "annual_return": annual,
            "sharpe": sharpe,
            "max_drawdown": mdd,
            "win_rate": float((ret > 0).mean()),
            "turnover": turnover_val,
            "calmar": calmar,
            "in_sample": in_sample,
            "out_sample": out_sample,
        },
        "series": {
            "nav": _to_records(_downsample(nav), "nav"),
            "drawdown": _to_records(_downsample(drawdown), "drawdown"),
            "benchmark_nav": _to_records(_downsample(bench_nav), "benchmark_nav"),
        },
        "contributions": contributions,
        "holdings": holdings,
        "split": {"in_sample": in_sample, "out_sample": out_sample},
        "risk_control": risk_control,
        "positions": [],
        "trades": [],
        "logs_ref": "{{LOGS_REF}}",
    }
    print("QUANTPLOT_RESULT:" + json.dumps(_json_safe(result), ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    run()
