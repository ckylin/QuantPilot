"""Tushare Pro financial statement adapter (P2-1)."""

from __future__ import annotations

import pandas as pd

from app.data.normalize import normalize_symbol

_STATEMENT_FIELDS = {
    "income": ["ts_code", "ann_date", "f_ann_date", "period", "report_type",
               "update_flag", "revenue", "oper_cost", "n_income", "n_income_attr_p"],
    "balancesheet": ["ts_code", "ann_date", "f_ann_date", "period", "report_type",
                     "update_flag", "total_assets", "total_liab", "total_hldr_eqy_exc_min_int"],
    "cashflow": ["ts_code", "ann_date", "f_ann_date", "period", "report_type",
                 "update_flag", "net_cashflow_act"],
}

_CANON = {
    "revenue": "revenue",
    "oper_cost": "op_cost",
    "n_income": "net_profit",
    "n_income_attr_p": "parent_net_profit",
    "total_assets": "total_assets",
    "total_liab": "total_liab",
    "total_hldr_eqy_exc_min_int": "total_equity",
    "net_cashflow_act": "ocf",
}


def _ts_code(symbol: str) -> str:
    symbol = normalize_symbol(symbol)
    return f"{symbol[2:]}.{symbol[:2]}"


def _compact(value) -> str:
    return str(value).replace("-", "")[:8] if value is not None else ""


class TushareFinancialSource:
    name = "tushare"

    def __init__(self, token: str):
        if not token:
            raise ValueError("使用 Tushare 财报源需要配置 QP_TUSHARE_TOKEN")
        self.token = token

    def _pro(self):
        import tushare as ts

        return ts.pro_api(self.token)

    def fetch_statements(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        pro = self._pro()
        ts_code = _ts_code(symbol)
        kwargs = {
            "ts_code": ts_code,
            "start_date": _compact(start),
            "end_date": _compact(end),
            "report_type": "1",
        }
        frames = []
        for api, fields in _STATEMENT_FIELDS.items():
            try:
                frame = pro.query(api, fields=",".join(fields), **kwargs)
            except Exception as exc:
                raise RuntimeError(f"Tushare {api} 拉取失败: {exc}") from exc
            if frame is not None and not frame.empty:
                frames.append(frame.rename(columns=_CANON))

        if not frames:
            return pd.DataFrame()
        merged = frames[0]
        for frame in frames[1:]:
            merged = merged.merge(frame, how="outer", on=[
                "ts_code", "ann_date", "f_ann_date", "period", "report_type", "update_flag"
            ])
        merged = merged.rename(columns={"period": "report_period"})
        merged["symbol"] = normalize_symbol(symbol)
        merged["ann_date"] = merged["ann_date"].map(_compact)
        merged["f_ann_date"] = merged["f_ann_date"].map(_compact)
        merged["report_period"] = merged["report_period"].map(_compact)
        merged["currency"] = "CNY"
        merged["source"] = "tushare"
        merged["source_row_id"] = (
            "tushare:" + merged["symbol"] + ":" + merged["report_period"]
            + ":" + merged["ann_date"] + ":" + merged["update_flag"].astype(str)
        )
        return merged

    def fetch_daily_basic(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        pro = self._pro()
        try:
            frame = pro.daily_basic(
                ts_code=_ts_code(symbol),
                start_date=_compact(start),
                end_date=_compact(end),
                fields="trade_date,ts_code,pe_ttm,pb,ps_ttm",
            )
        except Exception as exc:
            raise RuntimeError(f"Tushare daily_basic 拉取失败: {exc}") from exc
        if frame is None or frame.empty:
            return pd.DataFrame()
        frame = frame.rename(columns={"trade_date": "date", "ts_code": "symbol"})
        frame["symbol"] = frame["symbol"].map(normalize_symbol)
        return frame
