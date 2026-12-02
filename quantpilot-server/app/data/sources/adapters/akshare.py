"""AKShare (Sina) financial statement adapter — free fallback for bootstrap."""

from __future__ import annotations

import pandas as pd

from app.data.normalize import normalize_symbol

_STATEMENTS = {"利润表", "资产负债表", "现金流量表"}

_CANON = {
    "营业总收入": "revenue",
    "营业收入": "revenue",
    "营业成本": "op_cost",
    "净利润": "net_profit",
    "归属于母公司股东的净利润": "parent_net_profit",
    "经营活动产生的现金流量净额": "ocf",
    "资产总计": "total_assets",
    "负债合计": "total_liab",
    "所有者权益合计": "total_equity",
    "股东权益合计": "total_equity",
    "总股本": "total_shares",
}


def _pick(data: pd.DataFrame, names: tuple[str, ...]):
    for name in names:
        if name in data.columns:
            return data[name]
    for name in names:
        for column in data.columns:
            if name in str(column):
                return data[column]
    return pd.Series([None] * len(data), index=data.index)


class AkshareFinancialSource:
    name = "akshare"

    def fetch_statements(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        import akshare as ak

        symbol = normalize_symbol(symbol)
        sina_code = symbol.lower()
        output: dict[str, pd.Series] = {}
        report = None
        for statement in _STATEMENTS:
            try:
                frame = ak.stock_financial_report_sina(stock=sina_code, symbol=statement)
            except Exception as exc:
                raise RuntimeError(f"AKShare {statement} 拉取失败: {exc}") from exc
            if frame is None or frame.empty:
                continue
            if report is None:
                report = pd.DataFrame(index=frame.index)
            for cn_name, canon in _CANON.items():
                if canon not in output and cn_name in frame.columns:
                    output[canon] = frame[cn_name]
            if "报告日" in frame.columns:
                report["report_period"] = frame["报告日"].astype(str).str.replace("-", "").str[:8]
            if "公告日期" in frame.columns:
                report["ann_date"] = frame["公告日期"].astype(str).str.replace("-", "").str[:8]
            if "类型" in frame.columns:
                report["_type"] = frame["类型"].astype(str)

        if report is None:
            return pd.DataFrame()
        for name, series in output.items():
            report[name] = series
        report = report[report.get("_type", pd.Series("合并", index=report.index)).str.contains("合并")]
        report = report.rename(columns={"ann_date": "f_ann_date"})
        report["ann_date"] = report["f_ann_date"]
        report["report_type"] = "1"
        report["update_flag"] = "1"
        report["currency"] = "CNY"
        report["source"] = "akshare"
        report["symbol"] = symbol
        report["source_row_id"] = (
            "akshare:" + symbol + ":" + report["report_period"].astype(str)
            + ":" + report["f_ann_date"].astype(str)
        )
        report = report.drop(columns=["_type"], errors="ignore")
        avail = pd.to_datetime(report["f_ann_date"], format="%Y%m%d", errors="coerce")
        report = report[(avail >= str(start).replace("-", "")) &
                        (avail <= str(end).replace("-", ""))]
        return report.reset_index(drop=True)

    def fetch_daily_basic(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        return pd.DataFrame(columns=["date", "symbol", "pe_ttm", "pb", "ps_ttm"])
