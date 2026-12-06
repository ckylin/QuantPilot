"""本地 qlib 日更引擎：直接读 qlib 二进制行情，给观察期提供"当天行情 + 打分"。

为什么不用 qlib 包：服务端宿主机不装 qlib（qlib 只在沙箱镜像里），而观察期
每天只跑一次、只读少量标的，没必要为它起容器。这里按 qlib 的二进制格式
（float32 + 首元素起始日历索引）读取，行为与回测尽量对齐：

* 行情：开盘/收盘/成交量，停牌按 volume<=0 判定；
* 打分：只支持白名单表达式（Spec 已校验），用 pandas 复刻 Ref/Mean/Std/... 语义；
* 口径：与回测一致用 `$close` 原始价，信号不做未来函数（取到 run_date 收盘为止）。

明确不做的事：模型信号、全市场实时增量。前者抛 ``EngineUnavailable``，
后者等数据管道补齐——绝不拿假数据糊弄。
"""

from __future__ import annotations

import math
import re
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.data.market_status import limit_threshold_for
from app.data.snapshot import load_manifest
from app.tracking.engine import (
    Bar,
    DayContext,
    EngineUnavailable,
    SignalEngine,
)

FIELD_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_LOOKBACK_DAYS = 320


def _read_feature(path: Path, calendar_len: int) -> tuple[np.ndarray, int] | None:
    """读 qlib 二进制字段，返回 (values, start_index)。

    qlib 标准格式：首元素是起始日历索引，后面是值；本项目 ``export.py``
    写出的自定义字段没有首元素，长度正好等于日历长度。用"索引 + 长度能否
    落在日历内"区分：无头文件的第一个值通常是价格，不会像一个合法索引。
    """
    if not path.is_file():
        return None
    raw = np.fromfile(path, dtype="<f4")
    if raw.size == 0:
        return None
    first = float(raw[0])
    candidate = int(first) if math.isfinite(first) else -1
    if 0 <= candidate < calendar_len and candidate + raw.size - 1 <= calendar_len:
        return raw[1:].astype("float64"), candidate
    if raw.size == calendar_len:
        return raw.astype("float64"), 0
    return None


class QlibLocalEngine(SignalEngine):
    name = "qlib-local"

    def __init__(self, provider_uri: str | Path, snapshot_path: str | Path | None = None):
        self.provider = Path(provider_uri)
        calendar_path = self.provider / "calendars" / "day.txt"
        if not calendar_path.is_file():
            raise EngineUnavailable(f"找不到交易日历：{calendar_path}")
        self.calendar: list[date] = []
        for line in calendar_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            item = line.strip()[:10]
            if not item:
                continue
            try:
                self.calendar.append(date.fromisoformat(item))
            except ValueError:
                continue
        if not self.calendar:
            raise EngineUnavailable(f"交易日历为空：{calendar_path}")
        self.cal_index = {day: i for i, day in enumerate(self.calendar)}
        self.snapshot_path = snapshot_path
        self._cache: dict[tuple[str, str], tuple[np.ndarray, int] | None] = {}
        self._manifest_mtime: float | None = None
        self.data_snapshot_id = "unknown"
        self._refresh_manifest()

    # ---- 元数据 ---------------------------------------------------------
    def _manifest_file(self) -> Path:
        if self.snapshot_path:
            return Path(self.snapshot_path)
        return self.provider / "manifest.json"

    def _refresh_manifest(self) -> None:
        path = self._manifest_file()
        mtime = path.stat().st_mtime if path.is_file() else None
        if mtime == self._manifest_mtime:
            return
        self._manifest_mtime = mtime
        self._cache.clear()
        try:
            manifest = load_manifest(self.provider, self.snapshot_path)
            self.data_snapshot_id = str(manifest.get("snapshot_id", "unknown"))
        except (OSError, ValueError):
            self.data_snapshot_id = "unknown"

    def _field(self, symbol: str, field: str) -> tuple[np.ndarray, int] | None:
        key = (symbol, field)
        if key in self._cache:
            return self._cache[key]
        result = _read_feature(
            self.provider / "features" / symbol / f"{field}.day.bin",
            len(self.calendar),
        )
        self._cache[key] = result
        return result

    def _value_at(self, symbol: str, field: str, index: int) -> float | None:
        loaded = self._field(symbol, field)
        if loaded is None:
            return None
        values, start = loaded
        pos = index - start
        if pos < 0 or pos >= len(values):
            return None
        value = float(values[pos])
        return value if math.isfinite(value) else None

    def _last_close(self, symbol: str, index: int) -> float | None:
        for probe in range(index, max(-1, index - 40), -1):
            value = self._value_at(symbol, "close", probe)
            if value is not None and value > 0:
                return value
        return None

    # ---- 行情 -----------------------------------------------------------
    def _bar(self, symbol: str, index: int) -> Bar | None:
        close = self._value_at(symbol, "close", index)
        prev_close = self._last_close(symbol, index - 1) if index > 0 else None
        if close is None:
            close = prev_close
        if close is None or prev_close is None:
            return None
        open_price = self._value_at(symbol, "open", index)
        if open_price is None or open_price <= 0:
            open_price = close
        volume = self._value_at(symbol, "volume", index)
        suspended = volume is None or volume <= 0
        ratio = limit_threshold_for(symbol)
        return Bar(
            symbol=symbol,
            open=float(open_price),
            close=float(close),
            prev_close=float(prev_close),
            suspended=suspended,
            limit_up=float(prev_close) * (1 + ratio),
            limit_down=float(prev_close) * (1 - ratio),
        )

    def load_day(self, track: dict[str, Any], trade_date: date) -> DayContext:
        self._refresh_manifest()
        index = self.cal_index.get(trade_date)
        if index is None:
            first, last = self.calendar[0], self.calendar[-1]
            raise EngineUnavailable(
                f"{trade_date} 不是行情日历里的交易日（数据覆盖 {first} ~ {last}）"
            )
        symbols: set[str] = set()
        symbols.update(str(s) for s, q in (track.get("shares") or {}).items() if int(q) > 0)
        symbols.update(
            str(t.get("symbol")) for t in (track.get("pending_targets") or []) if t.get("symbol")
        )
        bars: dict[str, Bar] = {}
        for symbol in sorted(symbols):
            bar = self._bar(symbol, index)
            if bar is not None:
                bars[symbol] = bar
        bench = self._value_at("SH000300", "close", index)
        return DayContext(
            trade_date=trade_date,
            bars=bars,
            bench_close=bench,
            data_snapshot_id=self.data_snapshot_id,
        )

    # ---- 打分 -----------------------------------------------------------
    def _universe(self, spec: dict[str, Any], trade_date: date) -> list[str]:
        universe = spec.get("universe") or {}
        if universe.get("type") == "custom":
            return [str(s) for s in universe.get("custom_symbols") or []]
        name = str(universe.get("name") or "csi300")
        path = self.provider / "instruments" / f"{name}.txt"
        if not path.is_file():
            raise EngineUnavailable(f"找不到标的池文件：{path}")
        current = trade_date.isoformat()
        symbols: list[str] = []
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if not parts:
                continue
            if len(parts) >= 3 and not (parts[1] <= current <= parts[2]):
                continue
            symbols.append(parts[0])
        return symbols

    def _panels(self, symbols: list[str], fields: set[str],
                start_index: int, end_index: int) -> dict[str, pd.DataFrame]:
        dates = pd.DatetimeIndex([pd.Timestamp(day) for day in self.calendar[start_index:end_index + 1]])
        panels: dict[str, pd.DataFrame] = {}
        for field in sorted(fields):
            matrix = np.full((len(dates), len(symbols)), np.nan, dtype="float64")
            for column, symbol in enumerate(symbols):
                loaded = self._field(symbol, field)
                if loaded is None:
                    continue
                values, feature_start = loaded
                for row, global_index in enumerate(range(start_index, end_index + 1)):
                    pos = global_index - feature_start
                    if 0 <= pos < len(values):
                        matrix[row, column] = values[pos]
            panels[field] = pd.DataFrame(matrix, index=dates, columns=symbols)
        return panels

    @staticmethod
    def _operators() -> dict[str, Any]:
        def ref(frame, periods):
            return frame.shift(int(periods))

        def rolling(frame, window, method):
            return getattr(frame.rolling(int(window)), method)()

        return {
            "Ref": ref,
            "Mean": lambda x, n: rolling(x, n, "mean"),
            "Sum": lambda x, n: rolling(x, n, "sum"),
            "Std": lambda x, n: rolling(x, n, "std"),
            "Max": lambda x, n: rolling(x, n, "max"),
            "Min": lambda x, n: rolling(x, n, "min"),
            "Delta": lambda x, n: x.diff(int(n)),
            "Rank": lambda x: x.rank(axis=1, pct=True),
            "TsRank": lambda x, n: x.rolling(int(n)).rank(pct=True),
            "Correlation": lambda x, y, n: x.rolling(int(n)).corr(y),
            "Abs": abs,
            "Log": np.log,
            "Sign": np.sign,
            "Power": lambda x, n: np.power(x, n),
        }

    def _eval(self, expression: str, panels: dict[str, pd.DataFrame]) -> pd.Series | pd.DataFrame:
        code = FIELD_RE.sub(lambda match: f"F['{match.group(1)}']", expression)
        env = {**self._operators(), "F": panels}
        try:
            value = eval(code, {"__builtins__": {}}, env)  # noqa: S307 - 表达式已过白名单校验
        except Exception as exc:
            raise EngineUnavailable(f"表达式打分失败：{exc}") from exc
        if isinstance(value, pd.DataFrame):
            return value.iloc[-1]
        if isinstance(value, pd.Series):
            return value
        raise EngineUnavailable("表达式没有产出可打分的序列")

    def score(self, track: dict[str, Any], ctx: DayContext) -> dict[str, float]:
        spec = track.get("spec") or {}
        signal = spec.get("signal") or {}
        if signal.get("type") != "expression" or not signal.get("expression"):
            raise EngineUnavailable("观察期目前只支持表达式策略；模型策略请先回测，暂不接入日更打分")
        index = self.cal_index.get(ctx.trade_date)
        if index is None:
            raise EngineUnavailable(f"{ctx.trade_date} 不在行情日历里")
        symbols = self._universe(spec, ctx.trade_date)
        if not symbols:
            raise EngineUnavailable("标的池为空，无法打分")
        start_index = max(0, index - _LOOKBACK_DAYS + 1)
        fields = set(FIELD_RE.findall(signal["expression"]))
        if not fields:
            raise EngineUnavailable("表达式没有引用任何行情字段")
        panels = self._panels(symbols, fields, start_index, index)
        last = self._eval(signal["expression"], panels)
        scores = {
            str(symbol): float(value)
            for symbol, value in last.items()
            if value is not None and math.isfinite(float(value))
        }
        # filters 与回测模板一致：多个条件取并集（满足任一即保留）。
        filters = spec.get("filters") or []
        if filters and scores:
            kept: set[str] = set()
            for flt in filters:
                field_expr = str(flt.get("field") or "")
                flt_fields = set(FIELD_RE.findall(field_expr))
                if not flt_fields:
                    continue
                flt_panels = self._panels(sorted(scores), flt_fields, start_index, index)
                values = self._eval(field_expr, flt_panels)
                op = str(flt.get("op") or "gt")
                target = float(flt.get("value") or 0)
                compare = {
                    "gt": lambda s: s > target,
                    "gte": lambda s: s >= target,
                    "lt": lambda s: s < target,
                    "lte": lambda s: s <= target,
                    "eq": lambda s: s == target,
                    "ne": lambda s: s != target,
                }.get(op)
                if compare is None:
                    continue
                passed = compare(values)
                kept.update(str(k) for k, ok in passed.items() if bool(ok))
            if kept:
                scores = {k: v for k, v in scores.items() if k in kept}
        return scores


def build_local_engine(provider_uri: str | Path,
                       snapshot_path: str | Path | None = None) -> SignalEngine:
    try:
        return QlibLocalEngine(provider_uri, snapshot_path)
    except EngineUnavailable as exc:
        reason = str(exc)
    except Exception as exc:  # 数据目录损坏等
        reason = f"本地行情引擎初始化失败：{exc}"
    from app.tracking.engine import UnavailableEngine

    return UnavailableEngine(reason)
