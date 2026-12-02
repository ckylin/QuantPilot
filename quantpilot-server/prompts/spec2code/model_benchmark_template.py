# ============ GENERATED_BLOCK (START) — 由模型注册表注入 ============
# 基准评测任务：只看模型本身的预测能力（rank IC / ICIR / 训练耗时），
# 不做组合回测。模型工厂来自注册表，模板不感知具体模型。
SPEC = {{SPEC_DICT}}
PROVIDER_URI = {{PROVIDER_URI}}
CACHE_DIR = {{CACHE_DIR}}
{{MODEL_IMPORTS}}

def build_model():
    return {{MODEL_CONSTRUCTOR}}
# ============ GENERATED_BLOCK (END) ====================================

# ============ 固定 runner — 任何预测模型共用，禁止修改 =================
# 输出只有实测指标：ic_mean / ic_std / ir / rank_ic_mean / n_samples / fit_seconds。
# 任何一步失败都直接抛异常（服务端据此判定"评测不可用"），绝不打印兜底数值。
import json
import math
import time

import pandas as pd
import qlib
from qlib.constant import REG_CN
from qlib.data.dataset import DatasetH
from qlib.data.dataset.handler import DataHandlerLP
from qlib.contrib.data.handler import Alpha158

MIN_NAMES_PER_DAY = 5


def _json_safe(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def _init_qlib():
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


def _build_dataset(spec):
    model_cfg = spec["signal"]["model"]
    dr = spec["date_range"]
    seg = model_cfg["segments"]
    instruments = (
        spec["universe"]["name"]
        if spec["universe"]["type"] == "builtin"
        else spec["universe"]["custom_symbols"]
    )
    features = model_cfg.get("features", "alpha158")
    if features != "alpha158":
        raise ValueError("基准评测当前只支持 alpha158 特征，收到: %s" % features)

    handler = Alpha158(
        instruments=instruments,
        start_time=dr["start"],
        end_time=dr["end"],
        fit_start_time=seg["train"][0],
        fit_end_time=seg["train"][1],
    )
    segments = {"train": [seg["train"][0], seg["train"][1]],
                "test": [seg["test"][0], seg["test"][1]]}
    if seg.get("valid"):
        segments["valid"] = [seg["valid"][0], seg["valid"][1]]
    return DatasetH(handler=handler, segments=segments), segments


def _to_score_frame(pred):
    if isinstance(pred, pd.Series):
        frame = pred.to_frame("score")
    else:
        frame = pd.DataFrame(pred)
        frame = frame.iloc[:, [0]]
        frame.columns = ["score"]
    if not isinstance(frame.index, pd.MultiIndex) or frame.index.nlevels != 2:
        raise ValueError("模型预测结果的索引必须是 (datetime, instrument) 两级")
    frame.index = frame.index.set_names(["datetime", "instrument"])
    return frame


def _rank_ic(pred_score, label_df):
    """逐日横截面 rank IC（Spearman = rank + Pearson）。

    口径与 app/data/evaluation.py 的因子评测一致：单日样本 < 5 或分数无差异
    的截面跳过，std 用样本标准差（ddof=1）。
    """
    label = label_df.iloc[:, 0].rename("label")
    joined = pd.concat([pred_score["score"], label], axis=1, join="inner").dropna()

    ics = []
    for _, day in joined.groupby(level="datetime"):
        if len(day) < MIN_NAMES_PER_DAY or day["score"].nunique() < 2:
            continue
        corr = day["score"].rank().corr(day["label"].rank())
        if pd.notna(corr):
            ics.append(float(corr))

    series = pd.Series(ics, dtype=float)
    if series.empty:
        raise ValueError("没有任何截面能算出 IC：检查预测段标签是否为空/全 NaN")
    ic_mean = float(series.mean())
    ic_std = float(series.std()) if len(series) > 1 else 0.0
    return {
        "ic_mean": ic_mean,
        "ic_std": ic_std,
        "ir": (ic_mean / ic_std) if ic_std else 0.0,
        "rank_ic_mean": ic_mean,
        "n_samples": int(len(series)),
        "ic_positive_ratio": float((series > 0).mean()),
    }


def run():
    _init_qlib()
    spec = SPEC
    dataset, segments = _build_dataset(spec)

    model = build_model()
    started = time.time()
    model.fit(dataset)
    fit_seconds = float(time.time() - started)

    pred = model.predict(dataset)
    pred_frame = _to_score_frame(pred)

    # 用 learn 段的标签对齐：Alpha158 的标签是下一期收益，与模型预测目标同源。
    # 逐日横截面归一化是单调变换，不影响 rank IC。
    label_df = dataset.prepare("test", col_set=["label"], data_key=DataHandlerLP.DK_L)
    metrics = _rank_ic(pred_frame, label_df)
    metrics["fit_seconds"] = fit_seconds

    result = {
        "status": "done",
        "model_type": spec["signal"]["model"].get("model_id", ""),
        "feature_set": spec["signal"]["model"].get("features", "alpha158"),
        "universe": spec["universe"],
        "segments": segments,
        "metrics": metrics,
    }
    print("QUANTPLOT_RESULT:" + json.dumps(_json_safe(result), ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    run()
