"""Benchmark evaluation contract — the objective arbiter of "good model".

A model is only promoted to `active` after passing the benchmark on a shared
dataset. Real training runs in the sandbox; this module defines the contract,
scoring and promotion rules so the pipeline is testable without qlib/GPU.

关键约束：**评测失败绝不产生绩效**。拿不到 IC 就抛 ``BenchmarkUnavailable``，
既不改注册表也不落库——宁可没有数字，也不要一个看起来像实测的假数字。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from app.models.benchmark_store import BenchmarkRecord, BenchmarkStore, apply_records
from app.models.registry import ModelRegistry
from app.models.schemas import ModelPerformance, ModelStatus

logger = logging.getLogger(__name__)


class BenchmarkUnavailable(RuntimeError):
    """评测无法执行（沙箱不可用、数据不达标、训练失败等）。

    独立异常类型是为了让 API 层区分"模型不行"（评测通过与否）与
    "现在没法评测"（环境问题）——两者都返回一个 IC=0 是最糟的处理方式。
    """


class ModelRunner(Protocol):
    """Sandbox adapter: train a model on a dataset and emit performance.

    Implemented by ``app.models.runner.SandboxModelRunner`` (real training) and
    by fakes in tests. Must raise ``BenchmarkUnavailable`` when it cannot
    produce a real measurement instead of returning placeholder numbers.
    """

    def run(self, model_id: str, dataset_ref: str,
            params: dict[str, Any] | None = None) -> ModelPerformance: ...


@dataclass
class PromotionRule:
    """Threshold a model must clear to be promoted to `active`."""

    min_ic: float = 0.01
    min_ir: float = 0.25
    max_fit_seconds: float = 300.0
    min_samples: int = 20          # IC 观测截面数下限：样本太少的 IC 不可信
    require_test_segment: bool = True


DEFAULT_RULE = PromotionRule()


class Benchmark:
    def __init__(self, registry: ModelRegistry, runner: ModelRunner,
                 dataset_ref: str = "dataset://alpha158_cn",
                 rule: PromotionRule = DEFAULT_RULE,
                 store: BenchmarkStore | None = None,
                 data_snapshot_id: str = "unknown",
                 runner_name: str = ""):
        self.registry = registry
        self.runner = runner
        self.dataset_ref = dataset_ref
        self.rule = rule
        self.store = store
        self.data_snapshot_id = data_snapshot_id
        self.runner_name = runner_name or type(runner).__name__
        # 入库失败不丢掉本次测量，但必须可查：进程退出后这些数字就没了，
        # 静默 warning 会让"已实测"变成错觉（重启后又回到先验）。
        self.persist_errors: list[str] = []

    def evaluate(self, model_id: str,
                 params: dict[str, Any] | None = None) -> tuple[bool, ModelPerformance, list[str]]:
        """跑基准评测，返回 (是否过关, 绩效, 未通过原因)。

        ``BenchmarkUnavailable`` 会原样抛出：环境问题不能被记成"模型不行"。
        """
        spec = self.registry.require(model_id)
        raw = self.runner.run(model_id, self.dataset_ref, params)

        # 归一化成"实测"语义并重新校验：跑失败/空指标的绩效在这里被挡下，
        # 不会以 benchmarked 的身份流进注册表和 prompt。
        perf = ModelPerformance.model_validate({
            **raw.model_dump(),
            "source": "benchmarked",
            "benchmark": self.dataset_ref,
            "evaluated_at": raw.evaluated_at or datetime.now(),
        })

        reasons: list[str] = []
        if perf.ic_mean is None or perf.ic_mean < self.rule.min_ic:
            reasons.append(f"IC {perf.ic_mean} < {self.rule.min_ic}")
        if perf.ir is None or perf.ir < self.rule.min_ir:
            reasons.append(f"ICIR {perf.ir} < {self.rule.min_ir}")
        if perf.fit_seconds is not None and perf.fit_seconds > self.rule.max_fit_seconds:
            reasons.append(f"训练耗时 {perf.fit_seconds}s > {self.rule.max_fit_seconds}s")
        if perf.n_samples is None or perf.n_samples < self.rule.min_samples:
            reasons.append(f"IC 观测截面 {perf.n_samples} < {self.rule.min_samples}")

        passed = not reasons

        # 先落库再改注册表：历史记录是判断"绩效是否退化"的唯一依据。
        self._persist(model_id, params or {}, perf, passed, reasons)

        status: ModelStatus = spec.status
        if passed and status == "beta":
            status = "active"
        elif not passed and status == "active":
            status = "deprecated"  # 回退：已上架但再评测不达标 → 下架
        if status != spec.status:
            self.registry.register(spec.model_copy(update={"status": status}))
        self.registry.apply_benchmark(model_id, perf)
        return passed, perf, reasons

    def _persist(self, model_id: str, params: dict[str, Any],
                 perf: ModelPerformance, passed: bool, reasons: list[str]) -> bool:
        """落库一次评测。返回是否真的写进去了。

        失败不抛异常（测量结果本身是有效的），但会记进 ``persist_errors``，
        由调用方决定是报错退出还是继续——绝不让"没存下来"静默通过。
        """
        if self.store is None:
            self.persist_errors.append(f"{model_id}: 未配置存储（仅进程内）")
            return False
        record = BenchmarkRecord(
            model_id=model_id,
            performance=perf,
            dataset_ref=self.dataset_ref,
            params=params,
            passed=passed,
            reasons=reasons,
            runner=self.runner_name,
            data_snapshot_id=self.data_snapshot_id,
        )
        try:
            self.store.save(record)
            return True
        except Exception as exc:  # noqa: BLE001 - 记录失败不该丢掉本次测量结果
            logger.warning("基准评测结果入库失败（结果仍会应用）: %s", exc)
            self.persist_errors.append(f"{model_id}: {exc}")
            return False

    def rank(self) -> list[tuple[str, float]]:
        """模型榜：按 ICIR 排序，供 H5/文档展示。"""
        scored = []
        for m in self.registry.list():
            ir = m.performance.ir or 0.0
            scored.append((m.model_id, ir))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored


def hydrate_registry(registry: ModelRegistry, store: BenchmarkStore) -> int:
    """启动时把历史实测绩效回填到注册表，覆盖手填先验。

    只覆盖 performance，不改 status：上架与否是产品决策，重启不该悄悄改变它。
    """
    return apply_records(registry, store.latest_all())
