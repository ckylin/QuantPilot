"""模型绩效的真伪：先验 vs 实测，以及"测不出来就不许写数字"。

这一组用例守的是同一个底线：任何出现在 API / prompt / 排序里的绩效数字，
都必须能说出它是先验还是实测、实测是在什么口径下测的。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.models import Base
from app.models import (
    Benchmark,
    BenchmarkUnavailable,
    MemoryBenchmarkStore,
    ModelPerformance,
    ModelRegistry,
    SandboxModelRunner,
    SqlBenchmarkStore,
    hydrate_registry,
    seed_models,
)
from app.models.benchmark_store import BenchmarkRecord
from app.models.evaluation import Benchmark as _B  # noqa: F401  (import 顺序守卫)
from app.models.schemas import ModelSpec
from app.services.executor.sandbox import ExecutionResult


@pytest.fixture()
def registry() -> ModelRegistry:
    r = ModelRegistry()
    seed_models(r)
    return r


def bench_perf(ic=0.03, icstd=0.06, n=60) -> ModelPerformance:
    return ModelPerformance(
        ic_mean=ic, ic_std=icstd, n_samples=n, fit_seconds=12.0,
        evaluated_at=datetime.now(), source="benchmarked",
    )


# ---- 先验必须自我声明 ------------------------------------------------------


def test_seeded_priors_are_labelled_prior(registry):
    for model_id in ("lgbm", "xgboost", "catboost", "linear", "double_ensemble"):
        perf = registry.require(model_id).performance
        assert perf.source == "prior", model_id
        assert not perf.measured
        # 先验没有评测口径，不能挂一个数据集引用冒充"测过"
        assert perf.benchmark is None
        assert perf.evaluated_at is None


def test_seeded_priors_are_coarse_not_fake_precision(registry):
    """先验只保留两位有效数字；三位小数会让人误以为是实测值。"""
    for spec in registry.list():
        ic = spec.performance.ic_mean
        if ic is not None:
            assert abs(ic * 100 - round(ic * 100)) < 1e-9, f"{spec.model_id} 先验精度过高: {ic}"


def test_unmeasured_models_have_no_numbers(registry):
    for model_id in ("lstm", "transformer"):
        assert registry.require(model_id).performance.ic_mean is None
        assert registry.require(model_id).performance.label == "待评测"


def test_prompt_catalog_marks_priors(registry):
    text_ = registry.prompt_catalog()
    assert "先验" in text_
    assert "未跑过基准评测" in text_
    # 不能再出现 IC=+0.041 这种"实测口吻"的三位小数
    assert "+0.041" not in text_
    assert "IC≈" in text_


# ---- 契约：标 benchmarked 就必须带数字 -------------------------------------


def test_benchmarked_requires_ic_and_std():
    with pytest.raises(ValueError):
        ModelPerformance(source="benchmarked", evaluated_at=datetime.now())
    with pytest.raises(ValueError):
        ModelPerformance(source="benchmarked", ic_mean=0.03, ic_std=0.0,
                         evaluated_at=datetime.now())
    with pytest.raises(ValueError):
        ModelPerformance(source="benchmarked", ic_mean=0.03, ic_std=0.06)


def test_apply_benchmark_rejects_prior(registry):
    with pytest.raises(ValueError):
        registry.apply_benchmark("lgbm", ModelPerformance(ic_mean=0.04, ic_std=0.08))


def test_apply_benchmark_overrides_prior_without_touching_status(registry):
    before = registry.require("lgbm")
    registry.apply_benchmark("lgbm", bench_perf(ic=0.031, icstd=0.05, n=200))
    after = registry.require("lgbm")
    assert after.status == before.status
    assert after.performance.source == "benchmarked"
    assert after.performance.n_samples == 200
    assert "实测" in after.performance.label


# ---- Benchmark：实测落库 + 覆盖注册表 --------------------------------------


class StubRunner:
    def __init__(self, perf: ModelPerformance | None = None, error: str | None = None):
        self.perf = perf
        self.error = error
        self.calls: list[tuple[str, str, dict | None]] = []

    def run(self, model_id, dataset_ref, params=None):
        self.calls.append((model_id, dataset_ref, params))
        if self.error:
            raise BenchmarkUnavailable(self.error)
        assert self.perf is not None
        return self.perf


def test_benchmark_records_measurement(registry):
    store = MemoryBenchmarkStore()
    b = Benchmark(registry, StubRunner(bench_perf(ic=0.032, icstd=0.05)),
                  store=store, runner_name="stub")
    ok, perf, reasons = b.evaluate("catboost")

    assert ok, reasons
    assert perf.source == "benchmarked"
    assert perf.benchmark == "dataset://alpha158_cn"
    assert perf.evaluated_at is not None
    assert registry.require("catboost").status == "active"
    assert registry.require("catboost").performance.measured

    rec = store.latest("catboost")
    assert rec is not None and rec.passed and rec.runner == "stub"


def test_benchmark_rejects_under_sampled_ic(registry):
    """10 个截面的 IC 再高也不可信：样本不足要拦下来。"""
    store = MemoryBenchmarkStore()
    b = Benchmark(registry, StubRunner(bench_perf(n=10)), store=store)
    ok, _, reasons = b.evaluate("catboost")
    assert not ok
    assert any("观测截面" in r for r in reasons)


def test_benchmark_unavailable_propagates_and_changes_nothing(registry):
    """环境跑不起来 ≠ 模型不行：不能写 IC=0，也不能改状态。"""
    store = MemoryBenchmarkStore()
    before = registry.require("catboost").performance.model_dump()
    b = Benchmark(registry, StubRunner(error="podman 未启动"), store=store)

    with pytest.raises(BenchmarkUnavailable):
        b.evaluate("catboost")

    assert registry.require("catboost").status == "beta"
    assert registry.require("catboost").performance.model_dump() == before
    assert store.latest("catboost") is None


def test_benchmark_forces_benchmarked_source(registry):
    """runner 忘了标 source 也不能让实测值退化成先验。"""
    lazy = ModelPerformance(ic_mean=0.05, ic_std=0.1, n_samples=60)
    assert lazy.source == "prior"
    ok, perf, _ = Benchmark(registry, StubRunner(lazy)).evaluate("linear")
    assert ok and perf.source == "benchmarked"


# ---- 持久化：重启后实测值仍在 ---------------------------------------------


@pytest.fixture()
def sql_store(tmp_path) -> SqlBenchmarkStore:
    engine = create_engine(f"sqlite:///{tmp_path / 'bench.db'}", future=True)
    Base.metadata.create_all(bind=engine)
    return SqlBenchmarkStore(sessionmaker(bind=engine, expire_on_commit=False, future=True))


def test_sql_store_roundtrip(sql_store):
    rec = BenchmarkRecord(
        model_id="lgbm", performance=bench_perf(ic=0.028, icstd=0.06, n=120),
        dataset_ref="dataset://alpha158_cn", params={"num_leaves": 63},
        passed=True, runner="sandbox:podman", data_snapshot_id="2024-12-31-abcd1234",
    )
    benchmark_id = sql_store.save(rec)
    assert benchmark_id

    loaded = sql_store.latest("lgbm")
    assert loaded is not None
    assert loaded.model_id == "lgbm"
    assert loaded.performance.source == "benchmarked"
    assert loaded.performance.ic_mean == pytest.approx(0.028)
    assert loaded.performance.n_samples == 120
    assert loaded.data_snapshot_id == "2024-12-31-abcd1234"
    assert loaded.params == {"num_leaves": 63}


def test_sql_store_keeps_history_and_latest_wins(sql_store):
    old = bench_perf(ic=0.01, icstd=0.08, n=100)
    new = bench_perf(ic=0.05, icstd=0.05, n=150)
    sql_store.save(BenchmarkRecord(model_id="lgbm", performance=old,
                                   created_at=datetime(2025, 1, 1)))
    sql_store.save(BenchmarkRecord(model_id="lgbm", performance=new,
                                   created_at=datetime(2026, 1, 1)))

    history = sql_store.history("lgbm")
    assert len(history) == 2
    assert sql_store.latest("lgbm").performance.ic_mean == pytest.approx(0.05)


def test_hydrate_overrides_prior_from_store(registry, sql_store):
    sql_store.save(BenchmarkRecord(model_id="xgboost", performance=bench_perf(ic=0.02, icstd=0.09)))
    assert registry.require("xgboost").performance.source == "prior"

    assert hydrate_registry(registry, sql_store) == 1
    assert registry.require("xgboost").performance.source == "benchmarked"
    # 回填不改上架状态
    assert registry.require("xgboost").status == "active"


def test_hydrate_skips_unknown_models(sql_store):
    sql_store.save(BenchmarkRecord(model_id="ghost_model", performance=bench_perf()))
    empty = ModelRegistry()
    assert hydrate_registry(empty, sql_store) == 0


# ---- 真实 runner：解析沙箱输出，缺指标就报不可用 ---------------------------


class FakeExecutor:
    def __init__(self, stdout: str = "", success: bool = True, stderr: str = ""):
        self.stdout, self.success, self.stderr = stdout, success, stderr
        self.code = ""
        self.runner = "fake"

    @property
    def code_provider_uri(self) -> str:
        return "/data/qlib"

    def execute(self, code, task_id=None):
        self.code = code
        payload = None
        if self.success:
            payload = {"status": "done", "metrics": json.loads(self.stdout)}
        return ExecutionResult(success=self.success, result=payload,
                               stderr=self.stderr, returncode=0 if self.success else 1,
                               task_id=task_id or "")


def test_runner_maps_sandbox_metrics(registry):
    metrics = {"ic_mean": 0.0341, "ic_std": 0.0771, "ir": 0.4423,
               "rank_ic_mean": 0.0341, "n_samples": 243, "fit_seconds": 11.7}
    executor = FakeExecutor(stdout=json.dumps(metrics))
    runner = SandboxModelRunner(executor=executor, model_service=_service(registry))

    perf = runner.run("lgbm", "dataset://alpha158_cn")
    assert perf.source == "benchmarked"
    assert perf.ic_mean == pytest.approx(0.0341)
    assert perf.ir == pytest.approx(0.4423)
    assert perf.n_samples == 243
    assert perf.evaluated_at is not None
    # 生成代码必须是注册表声明的构造器，而不是硬编码模型
    assert "LGBModel(" in executor.code
    assert "def build_model" in executor.code


def test_runner_refuses_missing_metrics(registry):
    executor = FakeExecutor(stdout=json.dumps({"fit_seconds": 9.0}))
    runner = SandboxModelRunner(executor=executor, model_service=_service(registry))
    with pytest.raises(BenchmarkUnavailable):
        runner.run("lgbm", "dataset://alpha158_cn")


def test_runner_refuses_failed_execution(registry):
    executor = FakeExecutor(success=False, stderr="qlib 数据门禁未通过: 日历断裂")
    runner = SandboxModelRunner(executor=executor, model_service=_service(registry))
    with pytest.raises(BenchmarkUnavailable) as ei:
        runner.run("lgbm", "dataset://alpha158_cn")
    assert "门禁" in str(ei.value)


def test_runner_rejects_unsupported_dataset(registry):
    runner = SandboxModelRunner(executor=FakeExecutor(stdout="{}"),
                                model_service=_service(registry))
    with pytest.raises(BenchmarkUnavailable):
        runner.run("lgbm", "dataset://my_own_dataset")


def test_runner_spec_is_fixed_and_reproducible(registry):
    from app.models.runner import benchmark_spec

    spec = benchmark_spec("lgbm", {"num_leaves": 63}, universe="csi300",
                          train=("2019-01-01", "2022-12-31"),
                          test=("2023-01-01", "2024-12-31"))
    model_cfg = spec["signal"]["model"]
    assert model_cfg["segments"]["train"] == ["2019-01-01", "2022-12-31"]
    assert spec["universe"]["name"] == "csi300"
    assert spec["date_range"] == {"start": "2019-01-01", "end": "2024-12-31"}


def test_gpu_model_is_refused(registry):
    from app.models.service import ModelService

    svc = ModelService(registry)
    with pytest.raises(ValueError):
        svc.benchmark("lstm")


# ---- 沙箱内 IC 口径必须与因子评测一致 -------------------------------------


def _load_template_rank_ic():
    """从评测模板里取出 _rank_ic 纯函数（模板顶层 import qlib，不能直接导入）。"""
    import ast

    import pandas as pd

    src = (Path(__file__).resolve().parents[1] / "prompts" / "spec2code"
           / "model_benchmark_template.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "_rank_ic")
    module = ast.Module(body=[fn], type_ignores=[])
    ns: dict = {"pd": pd, "MIN_NAMES_PER_DAY": 5}
    exec(compile(module, "<benchmark_template>", "exec"), ns)  # noqa: S102 - 只执行纯函数
    return ns["_rank_ic"]


def test_benchmark_ic_matches_factor_evaluation():
    """两份 IC 实现口径必须一致，否则模型榜和因子榜的数字互相矛盾。"""
    import numpy as np
    import pandas as pd

    from app.data.evaluation import compute_factor_metrics

    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2024-01-01", periods=40)
    symbols = [f"SH{600000 + i}" for i in range(30)]

    scores = pd.DataFrame(rng.normal(size=(len(dates), len(symbols))),
                          index=dates, columns=symbols)
    returns = scores * 0.02 + pd.DataFrame(
        rng.normal(scale=0.01, size=(len(dates), len(symbols))),
        index=dates, columns=symbols,
    )

    # 因子侧：宽表
    factor_metrics = compute_factor_metrics(scores, returns)

    # 模型侧：长表 + 单列 label（模拟 dataset.prepare 的输出）
    pred_long = scores.stack().to_frame("score")
    pred_long.index = pred_long.index.set_names(["datetime", "instrument"])
    label_df = pd.DataFrame(
        {"label": returns.stack()}, index=pred_long.index
    )

    template_rank_ic = _load_template_rank_ic()
    model_metrics = template_rank_ic(pred_long, label_df)

    assert model_metrics["n_samples"] == 40
    assert model_metrics["ic_mean"] == pytest.approx(factor_metrics["ic_mean"], abs=1e-12)
    assert model_metrics["ic_std"] == pytest.approx(factor_metrics["ic_std"], abs=1e-12)
    assert model_metrics["ir"] == pytest.approx(factor_metrics["ir"], abs=1e-12)


def test_benchmark_ic_skips_thin_cross_sections():
    """单日标的不足 5 个的截面必须跳过，不能拉低/抬高 IC。"""
    import pandas as pd

    template_rank_ic = _load_template_rank_ic()
    idx = pd.MultiIndex.from_tuples(
        [("2024-01-02", "A"), ("2024-01-02", "B")], names=["datetime", "instrument"]
    )
    pred = pd.DataFrame({"score": [0.1, 0.2]}, index=idx)
    label = pd.DataFrame({"label": [0.01, 0.02]}, index=idx)

    with pytest.raises(ValueError, match="没有任何截面"):
        template_rank_ic(pred, label)


class _ServiceStub:
    """Minimal ModelService stand-in so runner tests don't need a registry singleton."""

    def __init__(self, registry: ModelRegistry):
        self.registry = registry

    def code_snippet(self, model_id, params=None):
        m = self.registry.require(model_id)
        return {
            "imports": list(m.imports),
            "constructor": m.build_constructor(params),
            "model_id": model_id,
            "category": m.category,
        }


def _service(registry: ModelRegistry) -> _ServiceStub:
    return _ServiceStub(registry)


# ---- API：前端必须能看出"这是先验" --------------------------------------


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.api import create_app

    return TestClient(create_app())


def test_models_api_exposes_provenance(client):
    resp = client.get("/api/v1/models")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert items
    for item in items:
        assert item["performance_source"] in {"prior", "benchmarked"}
        assert "performance_label" in item
        if item["performance_source"] == "prior" and item["performance"]["ic_mean"] is not None:
            assert "先验" in item["performance_label"]


def test_benchmark_endpoint_disabled_by_default(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "model_benchmark_enabled", False)
    resp = client.post("/api/v1/models/lgbm/benchmark", json={})
    assert resp.status_code == 403
    assert "未启用" in resp.json()["detail"]


def test_benchmark_endpoint_maps_unavailable_to_503(client, monkeypatch):
    from app.core.config import settings
    from app.models import runner as runner_mod

    class Boom:
        name = "sandbox:fake"

        def __init__(self, *a, **kw):
            pass

        def run(self, model_id, dataset_ref, params=None):
            raise BenchmarkUnavailable("podman machine 未启动")

    monkeypatch.setattr(settings, "model_benchmark_enabled", True)
    monkeypatch.setattr(runner_mod, "SandboxModelRunner", Boom)
    resp = client.post("/api/v1/models/lgbm/benchmark", json={})
    assert resp.status_code == 503
    assert "评测暂不可用" in resp.json()["detail"]


def test_benchmark_endpoint_unknown_model_404(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "model_benchmark_enabled", True)
    resp = client.post("/api/v1/models/no_such_model/benchmark", json={})
    assert resp.status_code == 404


def test_benchmark_endpoint_persists_and_flips_source(client, monkeypatch):
    """完整闭环：POST 评测 → 落库 → /models 立刻显示为实测。"""
    from app.core.config import settings
    from app.models import runner as runner_mod
    from app.models.schemas import ModelPerformance
    from app.models.service import get_model_service

    class StubRunner:
        name = "sandbox:stub"

        def __init__(self, *a, **kw):
            pass

        def run(self, model_id, dataset_ref, params=None):
            return ModelPerformance(ic_mean=0.026, ic_std=0.061,
                                    n_samples=240, fit_seconds=9.0)

    svc = get_model_service()
    before = svc.registry.require("linear")
    monkeypatch.setattr(settings, "model_benchmark_enabled", True)
    monkeypatch.setattr(runner_mod, "SandboxModelRunner", StubRunner)
    try:
        resp = client.post("/api/v1/models/linear/benchmark", json={"params": {}})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["passed"] is True
        assert body["performance"]["source"] == "benchmarked"
        assert body["performance"]["n_samples"] == 240

        items = client.get("/api/v1/models").json()["items"]
        linear = next(m for m in items if m["model_id"] == "linear")
        assert linear["performance_source"] == "benchmarked"
        assert "实测" in linear["performance_label"]

        history = client.get("/api/v1/models/benchmarks").json()
        assert any(i["model_id"] == "linear" for i in history["items"])
    finally:
        svc.registry.register(before)
