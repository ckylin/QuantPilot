"""P2-2 job: fetch capital flow snapshots into L0 partitions."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from app.data.lake import DEFAULT_LAKE_ROOT, merge_facts_partition, write_partition
from app.data.sources.capital_flow import CapitalFlowSource, get_capital_flow_source

REQUIRED = {"trade_date", "symbol", "north_net", "main_net", "margin_balance"}
FACT_FIELDS = ("north_net", "main_net", "margin_balance")


def run_capital_flow_update(
    lake_root: str | Path = DEFAULT_LAKE_ROOT,
    symbols: list[str] | None = None,
    start: str = "2020-01-01",
    end: str | None = None,
    source: CapitalFlowSource | None = None,
) -> dict[str, Any]:
    source = source or get_capital_flow_source()
    symbols = symbols or ["SH600000"]
    end = end or date.today().isoformat()

    frames: list[pd.DataFrame] = []
    for symbol in symbols:
        frame = source.fetch(symbol, start, end)
        if frame is None or frame.empty:
            continue
        missing = REQUIRED - set(frame.columns)
        if missing:
            return {"success": False, "error": f"{symbol} 缺少字段: {sorted(missing)}"}
        frames.append(frame)

    if not frames:
        return {"success": False, "error": "没有取到资金流数据"}

    all_data = pd.concat(frames, ignore_index=True)
    written = 0
    fact_rows = 0
    for trade_date, group in all_data.groupby("trade_date"):
        write_partition(
            lake_root, "capital_flow", trade_date,
            group.drop(columns=["trade_date"]),
        )
        written += 1

        # 资金流按交易日当日生效；同时写入统一 facts 长表，
        # 否则 P2-5 导出 / P2-6 评估都看不到这些因子。
        source_values = (
            group["source"] if "source" in group.columns
            else pd.Series(source.name, index=group.index)
        ).fillna(source.name).to_numpy()
        long_frames: list[pd.DataFrame] = []
        for field in FACT_FIELDS:
            if field not in group.columns:
                continue
            values = pd.to_numeric(group[field], errors="coerce")
            # 真实源可能拿不到北向/融资余额等字段，整列为空时不写入 facts，
            # 不编造数值。
            if values.notna().sum() == 0:
                continue
            part = pd.DataFrame({
                "symbol": group["symbol"].to_numpy(),
                "value": values.to_numpy(),
            })
            part["field"] = field
            part["available_at"] = trade_date
            part["source"] = source_values
            long_frames.append(part)
        if not long_frames:
            continue
        facts = pd.concat(long_frames, ignore_index=True)
        merge_facts_partition(lake_root, trade_date, facts)
        fact_rows += len(facts)

    return {
        "success": True,
        "source": source.name,
        "symbols": len(symbols),
        "rows": len(all_data),
        "partitions": written,
        "fact_rows": fact_rows,
    }
