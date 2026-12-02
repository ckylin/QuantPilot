"""ModelService — facade for model discovery, recommendation and code injection."""

from __future__ import annotations

import logging
from typing import Any

from app.models.registry import ModelRegistry, get_registry
from app.models.schemas import ModelCategory, ModelSpec

logger = logging.getLogger(__name__)


class ModelService:
    def __init__(self, registry: ModelRegistry | None = None):
        self.registry = registry or get_registry()

    def list_models(self, category: ModelCategory | None = None,
                    no_gpu: bool = True) -> list[ModelSpec]:
        items = self.registry.available()
        if category:
            items = [m for m in items if m.category == category]
        if no_gpu:
            items = [m for m in items if not m.requires_gpu]
        return items

    def recommend(self, intent: str = "", dataset_size: int | None = None,
                  no_gpu: bool = True, top: int = 3) -> list[ModelSpec]:
        return self.registry.recommend(intent, dataset_size, no_gpu, top)

    def auto_select(self, intent: str = "", dataset_size: int | None = None,
                    no_gpu: bool = True) -> ModelSpec:
        """自动选模：返回推荐榜首，无候选时回退 lgbm。"""
        recs = self.recommend(intent, dataset_size, no_gpu, top=1)
        if recs:
            return recs[0]
        fallback = self.registry.get("lgbm")
        if fallback:
            return fallback
        raise RuntimeError("模型注册表为空，无法选模")

    def prompt_catalog(self, no_gpu: bool = True) -> str:
        return self.registry.prompt_catalog(no_gpu)

    def code_snippet(self, model_id: str, user_params: dict[str, Any] | None = None) -> dict[str, Any]:
        """产出注入 GENERATED_BLOCK 的代码片段。

        返回 imports 与 constructor 表达式。模板/守卫都不需要认识具体模型。
        """
        m = self.registry.require(model_id)
        if m.status == "deprecated":
            raise ValueError(f"模型已废弃: {model_id}")
        return {
            "imports": list(m.imports),
            "constructor": m.build_constructor(user_params),
            "model_id": model_id,
            "category": m.category,
        }

    def allowed_imports(self) -> set[str]:
        return self.registry.allowed_imports()

    def required_packages(self, model_ids: list[str]) -> set[str]:
        return self.registry.required_pip_packages(model_ids)

    # ---- 基准评测：把先验换成实测的唯一入口 ---------------------------

    def benchmark(self, model_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """真跑一次基准评测，写库并覆盖注册表里的先验绩效。

        评测不可执行时抛 ``BenchmarkUnavailable``（API 层转 503），
        不返回任何"看起来还行"的兜底数值。
        """
        from app.core.config import settings
        from app.models.benchmark_store import get_benchmark_store
        from app.models.evaluation import Benchmark, PromotionRule
        from app.models.runner import SandboxModelRunner

        spec = self.registry.require(model_id)
        if spec.requires_gpu:
            raise ValueError(f"模型 {model_id} 需要 GPU，当前评测环境不支持")

        runner = SandboxModelRunner(model_service=self)
        rule = PromotionRule(
            min_ic=settings.model_benchmark_min_ic,
            min_ir=settings.model_benchmark_min_ir,
            max_fit_seconds=float(settings.model_benchmark_timeout_sec),
        )
        bench = Benchmark(
            self.registry, runner,
            dataset_ref=settings.model_benchmark_dataset,
            rule=rule,
            store=get_benchmark_store(),
            data_snapshot_id=_current_snapshot_id(),
            runner_name=runner.name,
        )
        passed, perf, reasons = bench.evaluate(model_id, params)
        return {
            "model_id": model_id,
            "passed": passed,
            "reasons": reasons,
            "performance": perf.model_dump(mode="json"),
            "status": self.registry.require(model_id).status,
        }


def _current_snapshot_id() -> str:
    """当前数据快照 id；取不到就记 unknown，绝不编一个。"""
    from app.core.config import settings

    try:
        from app.data.snapshot import load_manifest

        manifest = load_manifest(settings.qlib_provider_uri,
                                 settings.data_snapshot_path or None)
        return str(manifest.get("snapshot_id", "unknown"))
    except Exception:
        return "unknown"


_service: ModelService | None = None
_hydrated = False


def get_model_service() -> ModelService:
    """单例；首次取用时把历史实测绩效回填到注册表（覆盖手填先验）。

    回填失败不阻断服务：模型目录退回"全是先验"的诚实状态，比启动失败好。
    """
    global _service, _hydrated
    if _service is None:
        _service = ModelService()
    if not _hydrated:
        try:
            from app.models.benchmark_store import get_benchmark_store
            from app.models.evaluation import hydrate_registry

            applied = hydrate_registry(_service.registry, get_benchmark_store())
            if applied:
                logger.info("已回填 %d 个模型的实测绩效", applied)
            _hydrated = True
        except Exception as exc:  # noqa: BLE001 - 数据库不可达时必须能继续服务
            logger.warning("模型实测绩效回填失败（继续使用先验）: %s", exc)
    return _service


def set_model_service(service: ModelService) -> None:
    global _service, _hydrated
    _service = service
    _hydrated = False
