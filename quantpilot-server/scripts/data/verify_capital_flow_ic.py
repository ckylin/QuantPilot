"""用真实市场数据验证资金流因子的 IC / IR。

数据源（均为公开真实数据，不编造）：
- 行情 / 前向收益：腾讯证券日线（ak.stock_zh_a_hist_tx，前复权）
- 资金流因子：东方财富个股资金流（ak.stock_fund_flow_individual_hist_em 的"主力净流入-净额"）
- 股票池：中证指数官网沪深300成分（ak.index_stock_cons_csindex）

口径（避免前视偏差）：
- 因子用 T 日盘后主力净流入；收益用 T+1 收盘相对 T 日收盘的收益，
  并把该收益登记在 T 日索引上，保证 eval 时 factor[T] 对 forward_return[T]。
- 东方财富 push2 接口限流时脚本会明确报错退出，绝不回退到模拟数据。

用法：
    python -m scripts.data.verify_capital_flow_ic --limit 30 --cache-dir .cache/flow_ic
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import pandas as pd


def _to_qp_symbol(code: str) -> str:
    code = str(code).zfill(6)
    return ("SH" if code[0] in "56" or code.startswith("688") else "SZ") + code


def _tx_symbol(code: str) -> str:
    code = str(code).zfill(6)
    return ("sh" if code[0] in "56" or code.startswith("688") else "sz") + code


def load_universe(limit: int) -> list[str]:
    import akshare as ak

    members = ak.index_stock_cons_csindex(symbol="000300")
    codes = [str(c).zfill(6) for c in members["成分券代码"].tolist()]
    return codes[:limit]


def fetch_price(code: str, start: str, end: str) -> pd.DataFrame | None:
    import akshare as ak

    hist = ak.stock_zh_a_hist_tx(
        symbol=_tx_symbol(code), start_date=start, end_date=end, adjust="qfq"
    )
    if hist is None or hist.empty:
        return None
    frame = hist[["date", "close", "amount"]].copy()
    frame["trade_date"] = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    frame["amount"] = pd.to_numeric(frame["amount"], errors="coerce")
    return frame[["trade_date", "close", "amount"]].dropna()


def fetch_flow(code: str, start: str, end: str) -> pd.DataFrame | None:
    import akshare as ak

    fn = getattr(ak, "stock_fund_flow_individual_hist_em", None)
    if fn is None:
        raise RuntimeError("akshare 缺少东方财富个股资金流历史接口")
    frame = fn(symbol=code, market="sh" if _tx_symbol(code).startswith("sh") else "sz")
    if frame is None or frame.empty:
        return None
    frame = frame[["日期", "主力净流入-净额"]].copy()
    frame.columns = ["trade_date", "main_net"]
    frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.strftime("%Y-%m-%d")
    frame["main_net"] = pd.to_numeric(frame["main_net"], errors="coerce")
    frame = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)]
    return frame.dropna()


def cached(cache_dir: Path, key: str, fetcher) -> pd.DataFrame | None:
    path = cache_dir / f"{key}.parquet"
    if path.is_file():
        return pd.read_parquet(path)
    frame = fetcher()
    if frame is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
    return frame


def build_panels(codes: list[str], start: str, end: str,
                 cache_dir: Path) -> dict[str, Any]:
    """Return panels for several factor variants plus the shared forward return.

    - main_net: 主力净流入原始金额（元）
    - main_net_ratio: 主力净流入 / 当日成交额，消除市值与流动性规模差异
    - main_net_ratio_5d: ratio 的 5 日均值，降低单日噪音
    forward_return[date, symbol] = T+1 收益（登记在 T 日，无前视偏差）
    """
    factor_rows: dict[str, list[pd.DataFrame]] = {
        "main_net": [], "main_net_ratio": [], "main_net_ratio_5d": [],
    }
    return_rows: list[pd.DataFrame] = []
    used = 0
    for code in codes:
        try:
            price = cached(cache_dir, f"px_{code}", lambda c=code: fetch_price(c, start, end))
            flow = cached(cache_dir, f"flow_{code}", lambda c=code: fetch_flow(c, start, end))
        except Exception as exc:
            print(f"[warn] {code} 拉取失败: {type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr)
            continue
        if price is None or flow is None or price.empty or flow.empty:
            continue
        merged = flow.merge(price, on="trade_date", how="inner").sort_values("trade_date")
        if len(merged) < 30:
            continue
        symbol = _to_qp_symbol(code)
        # T+1 收益：shift(-1) 后登记回 T 日，保证无前视偏差。
        merged["fwd_return"] = merged["close"].shift(-1) / merged["close"] - 1.0
        merged["main_net_ratio"] = merged["main_net"] / merged["amount"].replace(0, pd.NA)
        merged["main_net_ratio_5d"] = (
            merged["main_net_ratio"].rolling(5, min_periods=3).mean()
        )
        merged = merged.dropna(subset=["fwd_return"])
        for field in factor_rows:
            valid = merged.dropna(subset=[field])
            factor_rows[field].append(pd.DataFrame({
                "trade_date": valid["trade_date"], "symbol": symbol,
                "value": valid[field].to_numpy(),
            }))
        return_rows.append(pd.DataFrame({
            "trade_date": merged["trade_date"], "symbol": symbol,
            "value": merged["fwd_return"].to_numpy(),
        }))
        used += 1
    if used == 0:
        raise RuntimeError("没有任何标的拿到真实行情+资金流数据")
    rets = pd.concat(return_rows, ignore_index=True)
    forward_panel = rets.pivot_table(index="trade_date", columns="symbol", values="value")
    panels: dict[str, Any] = {"forward": forward_panel, "symbols": used}
    for field, rows in factor_rows.items():
        facts = pd.concat(rows, ignore_index=True)
        panels[field] = facts.pivot_table(index="trade_date", columns="symbol", values="value")
    return panels


def main() -> int:
    parser = argparse.ArgumentParser(description="真实数据验证资金流因子 IC/IR")
    parser.add_argument("--limit", type=int, default=30, help="沪深300成分股取前 N 只")
    parser.add_argument("--start", default="20250101")
    parser.add_argument("--end", default=time.strftime("%Y%m%d"))
    parser.add_argument("--cache-dir", default=".cache/flow_ic")
    parser.add_argument("--min-symbols", type=int, default=10,
                        help="每个截面至少 N 个有效标的才计入 IC")
    args = parser.parse_args()

    from app.data.evaluation import compute_factor_metrics

    start_iso = f"{args.start[:4]}-{args.start[4:6]}-{args.start[6:8]}"
    end_iso = f"{args.end[:4]}-{args.end[4:6]}-{args.end[6:8]}"
    cache_dir = Path(args.cache_dir)

    codes = load_universe(args.limit)
    panels = build_panels(codes, start_iso, end_iso, cache_dir)
    forward = panels["forward"]
    used = panels["symbols"]
    print(f"真实数据标的数: {used}, 交易日: {len(forward)}, "
          f"日期范围: {forward.index.min()} -> {forward.index.max()}")

    all_metrics: dict[str, Any] = {}
    for field in ("main_net", "main_net_ratio", "main_net_ratio_5d"):
        metrics = compute_factor_metrics(
            panels[field], forward,
            evaluated_on=f"eastmoney_{field}_vs_tencent_fwd1",
        )
        all_metrics[field] = {
            k: (str(v) if k == "evaluated_at" else v)
            for k, v in metrics.items() if k != "decay"
        }
    result = {
        "source": {
            "universe": "中证指数官网 沪深300成分 (ak.index_stock_cons_csindex)",
            "factor": "东方财富 个股主力净流入-净额 (ak.stock_fund_flow_individual_hist_em)",
            "forward_return": "腾讯证券 前复权日线 T+1 收益 (ak.stock_zh_a_hist_tx)",
        },
        "symbols": used,
        "sessions": len(forward),
        "date_range": [forward.index.min(), forward.index.max()],
        "metrics_by_variant": all_metrics,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
