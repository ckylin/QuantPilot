"""Seed assets — bootstrap the catalog with qlib public data + common factors.

These are the "免费公共数据" layer. Users/operators layer proprietary assets on
top. Performance numbers are illustrative priors meant to be replaced by real
evaluation (see FactorPerformance.evaluated_on).
"""

from __future__ import annotations

from datetime import date

from app.data.schemas import (
    DataSegment,
    DataSource,
    DatasetDef,
    Factor,
    SourceKind,
    UniverseAsset,
)
from app.data.service import DataService

LEGACY_LABEL = "Ref($close,-2)/Ref($close,-1)-1"
ADJUSTED_LABEL = "Ref($adjclose,-2)/Ref($adjclose,-1)-1"


def seed_catalog(service: DataService) -> None:
    """注册预置资产。幂等：已有资产跳过。"""
    existing = {a.asset_id for a in service.catalog.list()}

    def add(asset, derive_from=None):
        if asset.asset_id not in existing:
            service.register(asset, derive_from=derive_from)

    # ---- 数据源 ----
    qlib_src = DataSource(
        asset_id="ds:qlib_cn",
        name="qlib A股公共行情",
        kind=SourceKind.QLIB_PUBLIC,
        description="日频 OHLCV，覆盖沪深全市场，2000 年至今。公共数据，无前视问题。",
        fields=["$open", "$high", "$low", "$close", "$volume", "$vwap"],
        coverage_start=date(2000, 1, 1),
        coverage_end=date(2026, 12, 31),
        point_in_time=True,
        tags=["行情", "公共", "日频"],
    )
    add(qlib_src)

    fin_src = DataSource(
        asset_id="ds:fin_cn",
        name="A股财报 PIT 数据",
        kind=SourceKind.API_EXTERNAL,
        description="三大报表与派生指标；按 actual 公告日次日生效，只追加不改写。",
        fields=["revenue", "net_profit", "ocf", "total_assets", "total_equity",
                "roe_ttm", "revenue_yoy", "net_profit_yoy",
                "ocf_to_net_profit", "gross_margin", "debt_to_assets"],
        coverage_start=date(2000, 1, 1),
        point_in_time=True,
        available_date_field="available_at",
        refresh="daily",
        tags=["财报", "PIT"],
        status="draft",
    )
    add(fin_src)

    flow_src = DataSource(
        asset_id="ds:capital_flow_cn",
        name="A股资金流快照",
        kind=SourceKind.API_EXTERNAL,
        description="北向净流入、主力净流入、融资余额；按交易日生效。",
        fields=["north_net", "main_net", "margin_balance"],
        coverage_start=date(2020, 1, 1),
        point_in_time=True,
        available_date_field="trade_date",
        refresh="daily",
        tags=["资金流", "PIT"],
        status="draft",
    )
    add(flow_src)

    sentiment_src = DataSource(
        asset_id="ds:sentiment_cn",
        name="A股公告与舆情情绪",
        kind=SourceKind.LLM_DERIVED,
        description="公告/新闻元数据 + LLM 情绪评分，按发布后下一交易日生效。",
        fields=["sentiment_score"],
        coverage_start=date(2020, 1, 1),
        point_in_time=True,
        available_date_field="published_at",
        refresh="daily",
        tags=["舆情", "PIT"],
        status="draft",
    )
    add(sentiment_src)

    # ---- 股票池 ----
    for name, cname in [("csi300", "沪深300"), ("csi500", "中证500"), ("csi1000", "中证1000")]:
        add(UniverseAsset(
            asset_id=f"univ:{name}", name=cname, mode="builtin", builtin_name=name,
            description=f"{cname} 指数成分股", source_refs=[qlib_src.asset_id],
            tags=["宽基", "公共"],
        ), derive_from=[qlib_src.asset_id])

    # ---- 因子（预置常见因子，绩效留空，由 P2-6 真实评测填充）----
    # (id, 名称, 表达式, 方向, 标签)
    factor_specs = [
        ("momentum_20d", "20日动量", "$close/Ref($close,20)-1", "desc", ["动量", "量价"]),
        ("momentum_60d", "60日动量", "$close/Ref($close,60)-1", "desc", ["动量", "量价"]),
        ("reversal_5d", "5日反转", "-$close/Ref($close,5)+1", "desc", ["反转", "量价"]),
        ("volatility_20d", "20日波动率", "Std($close/Ref($close,1)-1,20)", "asc", ["低波", "风险"]),
        ("volume_ratio", "量比", "$volume/Mean($volume,20)", "desc", ["成交量", "量价"]),
        # 注意：真估值（$pb / $pe）需要财务数据，这里用"价格相对一年均价的位置"
        # 作为低位代理，名称与标签都必须如实。
        ("low_position_1y", "一年价格低位", "Mean($close,250)/$close-1", "desc", ["低位", "量价"]),
    ]
    for fid, name, expr, direction, tags in factor_specs:
        add(Factor(
            asset_id=f"factor:{fid}", name=name, kind="QLIB_EXPR",
            expression=expr, direction=direction,
            description=f"预置因子：{name}",
            source_refs=[qlib_src.asset_id], tags=tags,
        ), derive_from=[qlib_src.asset_id])

    # W4: 后复权变体。旧因子保留原样，避免历史结果语义漂移；
    # 绩效留空，等真实评测（P2-6）填充。
    adjusted_specs = [
        ("momentum_20d_adj", "20日动量（后复权）", "$adjclose/Ref($adjclose,20)-1", "desc"),
        ("momentum_60d_adj", "60日动量（后复权）", "$adjclose/Ref($adjclose,60)-1", "desc"),
        ("reversal_5d_adj", "5日反转（后复权）", "-$adjclose/Ref($adjclose,5)+1", "desc"),
        ("volatility_20d_adj", "20日波动率（后复权）",
         "Std($adjclose/Ref($adjclose,1)-1,20)", "asc"),
    ]
    for fid, name, expr, direction in adjusted_specs:
        add(Factor(
            asset_id=f"factor:{fid}", name=name, kind="QLIB_EXPR",
            expression=expr, direction=direction,
            description=f"后复权口径因子：{name}",
            source_refs=[qlib_src.asset_id],
            tags=["复权", "量价"],
        ), derive_from=[qlib_src.asset_id])

    # P2-1: 财报表列因子。绩效留空，等 P2-6 真实 IC/IR 评测。
    fin_factor_names = {
        "roe_ttm": "ROE（TTM）",
        "revenue_yoy": "营收同比（TTM）",
        "net_profit_yoy": "归母净利同比（TTM）",
        "ocf_to_net_profit": "经营现金流/归母净利",
        "gross_margin": "毛利率（TTM）",
        "debt_to_assets": "资产负债率",
    }
    for fid, label in fin_factor_names.items():
        add(Factor(
            asset_id=f"factor:{fid}", name=label, kind="TABLE_COL",
            table_ref=fin_src.asset_id, column=fid,
            description=f"财报 PIT 因子：{label}",
            source_refs=[fin_src.asset_id], tags=["财报", "PIT"],
        ), derive_from=[fin_src.asset_id])

    # P2-2: 资金流表列因子
    for fid, label in {
        "north_net": "北向净流入",
        "main_net": "主力净流入",
        "margin_balance": "融资余额",
    }.items():
        add(Factor(
            asset_id=f"factor:{fid}", name=label, kind="TABLE_COL",
            table_ref=flow_src.asset_id, column=fid,
            description=f"资金流因子：{label}",
            source_refs=[flow_src.asset_id], tags=["资金流", "PIT"],
        ), derive_from=[flow_src.asset_id])

    # P2-3: LLM 派生情绪因子
    add(Factor(
        asset_id="factor:sentiment_score", name="公告舆情情绪", kind="LLM_DERIVED",
        table_ref=sentiment_src.asset_id, column="sentiment_score",
        description="公告/新闻情绪分，发布后下一交易日生效",
        source_refs=[sentiment_src.asset_id], tags=["舆情", "PIT"],
    ), derive_from=[sentiment_src.asset_id])

    # ---- 预置数据集 ----
    add(DatasetDef(
        asset_id="dataset:alpha158_cn",
        name="Alpha158 全因子集",
        description="qlib 内置 Alpha158 因子集，适用于监督学习预测模型。",
        universe_ref="univ:csi300", factor_refs=[], handler="alpha158",
        label=LEGACY_LABEL,  # 旧数据集显式保留旧口径
        segments=DataSegment(
            train=(date(2008, 1, 1), date(2020, 12, 31)),
            valid=(date(2021, 1, 1), date(2022, 12, 31)),
            test=(date(2023, 1, 1), date(2024, 12, 31)),
        ),
        tags=["监督学习", "公共", "Alpha158"],
    ), derive_from=["univ:csi300"])

    add(DatasetDef(
        asset_id="dataset:momentum_cn",
        name="动量因子精选集",
        description="动量+反转+量比精选因子，适合快速实验。",
        universe_ref="univ:csi300",
        factor_refs=["@factor:momentum_20d@1.0", "@factor:reversal_5d@1.0", "@factor:volume_ratio@1.0"],
        handler="custom",
        label=LEGACY_LABEL,  # 旧数据集显式保留旧口径
        segments=DataSegment(
            train=(date(2015, 1, 1), date(2020, 12, 31)),
            test=(date(2021, 1, 1), date(2024, 12, 31)),
        ),
        tags=["动量", "精选", "轻量"],
    ), derive_from=["univ:csi300", "factor:momentum_20d", "factor:reversal_5d", "factor:volume_ratio"])
