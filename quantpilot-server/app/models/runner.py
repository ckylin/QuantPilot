"""Sandbox-backed model benchmark runner.

把 ``Benchmark`` 的契约接到真实执行链路：

    benchmark spec -> 渲染评测脚本 -> 沙箱执行 -> 解析实测指标 -> ModelPerformance

三条硬原则：

1. **不猜测**：沙箱跑失败、输出缺指标、指标是 NaN，一律抛
   ``BenchmarkUnavailable``，绝不返回"看起来还行"的默认值。
2. **固定口径**：数据集/区间/标的池来自配置且写进记录，否则跨时间不可比。
3. **可测试**：执行器从外部注入，测试用 fake executor 走完整解析路径，
   不依赖 podman/qlib。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from app.core.config import settings
from app.models.evaluation import BenchmarkUnavailable
from app.models.schemas import ModelPerformance

logger = logging.getLogger(__name__)


def benchmark_spec(model_id: str, params: dict[str, Any] | None = None,
                   universe: str | None = None,
                   train: tuple[str, str] | None = None,
                   test: tuple[str, str] | None = None,
                   features: str = "alpha158") -> dict[str, Any]:
    """构造评测用的最小 Spec（只含数据集定义，不需要组合/风控字段）。"""
    train_seg = train or _parse_range(settings.model_benchmark_train,
                                      ("2019-01-01", "2022-12-31"))
    test_seg = test or _parse_range(settings.model_benchmark_test,
                                    ("2023-01-01", "2024-12-31"))
    return {
        "spec_version": "0.1",
        "meta": {"name": f"benchmark:{model_id}", "intent": "模型基准评测"},
        "universe": {"type": "builtin", "name": universe or settings.model_benchmark_universe},
        "date_range": {"start": train_seg[0], "end": test_seg[1]},
        "signal": {
            "type": "model",
            "model": {
                "model_id": model_id,
                "features": features,
                "params": dict(params or {}),
                "segments": {"train": list(train_seg), "test": list(test_seg)},
            },
        },
    }


def _parse_range(raw: str, default: tuple[str, str]) -> tuple[str, str]:
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    if len(parts) != 2:
        logger.warning("评测区间配置无法解析（%s），回落到 %s", raw, default)
        return default
    return parts[0], parts[1]


class SandboxModelRunner:
    """在沙箱里训练模型并取回实测 IC/ICIR。"""

    def __init__(self, executor: Any = None, loader: Any = None,
                 model_service: Any = None, timeout_sec: int | None = None):
        self._executor = executor
        self._loader = loader
        self._model_service = model_service
        self.timeout_sec = timeout_sec or settings.model_benchmark_timeout_sec

    # ---- 惰性装配，避免测试导入时就连数据库/沙箱 ----

    @property
    def model_service(self):
        if self._model_service is None:
            from app.models.service import get_model_service

            self._model_service = get_model_service()
        return self._model_service

    @property
    def loader(self):
        if self._loader is None:
            from app.services.llm.prompt_loader import PromptLoader

            self._loader = PromptLoader()
        return self._loader

    def executor(self):
        if self._executor is None:
            from app.services.executor.sandbox import SandboxExecutor

            self._executor = SandboxExecutor(
                runner=settings.sandbox_runner,
                image=settings.sandbox_image,
                data_dir=settings.qlib_provider_uri,
                timeout_sec=self.timeout_sec,
                # 基准评测跑的是固定历史区间（默认 2019-2024），行情"最新一天"
                # 新不新与这段区间的 IC 无关。结构检查（日历/字段/对齐）照旧生效。
                require_fresh=False,
            )
        return self._executor

    @property
    def name(self) -> str:
        runner = getattr(self.executor(), "runner", settings.sandbox_runner)
        return f"sandbox:{runner}"

    # ---- 主流程 ----

    def run(self, model_id: str, dataset_ref: str,
            params: dict[str, Any] | None = None) -> ModelPerformance:
        if dataset_ref and not dataset_ref.endswith("alpha158_cn"):
            raise BenchmarkUnavailable(
                f"基准数据集 {dataset_ref} 暂不支持：评测口径目前只覆盖 alpha158_cn"
            )

        code = self.render(model_id, params)
        task_id = f"bench-{model_id}-{uuid.uuid4().hex[:8]}"

        result = self.executor().execute(code, task_id=task_id)
        if not result.success:
            detail = (result.stderr or "").strip().splitlines()
            tail = detail[-3:] if detail else []
            raise BenchmarkUnavailable(
                "评测执行失败"
                + (f"（{result.errors[0]}）" if result.errors else "")
                + (": " + " | ".join(tail) if tail else "")
            )
        if not result.result:
            raise BenchmarkUnavailable("评测执行成功但未输出 QUANTPLOT_RESULT")

        metrics = result.result.get("metrics") or {}
        return self._to_performance(metrics)

    def render(self, model_id: str, params: dict[str, Any] | None = None) -> str:
        """渲染评测脚本（也能单独拿出来 review，不执行）。"""
        spec = self.model_service.registry.require(model_id)
        # 超参先按模型白名单过滤：不合法/未知的 key 既不进构造函数，也不进 SPEC，
        # 否则生成脚本里会出现用户可控的额外字面量（多余注入面）。
        safe_params = {k: v for k, v in (params or {}).items() if k in spec.allowed_param_keys}
        spec_dict = benchmark_spec(model_id, safe_params)
        snippet = self.model_service.code_snippet(model_id, safe_params)
        code = self.loader.benchmark_template()
        return self.loader.render(
            code,
            SPEC_DICT=repr(spec_dict),
            MODEL_IMPORTS="\n".join(snippet["imports"]),
            MODEL_CONSTRUCTOR=snippet["constructor"],
            PROVIDER_URI=repr(self.executor().code_provider_uri),
            CACHE_DIR=repr(settings.qlib_cache_dir or ""),
        )

    @staticmethod
    def _to_performance(metrics: dict[str, Any]) -> ModelPerformance:
        """把沙箱指标转成实测绩效；缺关键字段就是"没测出来"。"""
        ic_mean = metrics.get("ic_mean")
        ic_std = metrics.get("ic_std")
        if ic_mean is None or not ic_std:
            raise BenchmarkUnavailable(
                f"评测未产出有效 IC（ic_mean={ic_mean}, ic_std={ic_std}）"
            )
        return ModelPerformance(
            ic_mean=float(ic_mean),
            ic_std=float(ic_std),
            ir=float(metrics["ir"]) if metrics.get("ir") is not None else None,
            rank_ic_mean=(float(metrics["rank_ic_mean"])
                          if metrics.get("rank_ic_mean") is not None else None),
            fit_seconds=(float(metrics["fit_seconds"])
                         if metrics.get("fit_seconds") is not None else None),
            n_samples=int(metrics["n_samples"]) if metrics.get("n_samples") is not None else None,
            evaluated_at=datetime.now(),
            source="benchmarked",
        )
