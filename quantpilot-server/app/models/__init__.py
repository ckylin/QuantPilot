"""QuantPilot Model Zoo — pluggable prediction models.

A model is a first-class asset (like factors in DataFoundry): declare it in the
registry once, and it becomes generatable, AST-allowed and recommendable with
no changes to the code template, AST guard or sandbox image.

绩效分两层：``source="prior"`` 是手填先验，``source="benchmarked"`` 是本机基准
评测的实测值。只有后者可以直接当结论引用。
"""

from app.models.benchmark_store import (
    BenchmarkRecord,
    BenchmarkStore,
    MemoryBenchmarkStore,
    SqlBenchmarkStore,
    get_benchmark_store,
)
from app.models.evaluation import (
    Benchmark,
    BenchmarkUnavailable,
    PromotionRule,
    hydrate_registry,
)
from app.models.registry import ModelRegistry, get_registry, seed_models, set_registry
from app.models.runner import SandboxModelRunner, benchmark_spec
from app.models.schemas import ModelPerformance, ModelSpec
from app.models.service import ModelService, get_model_service, set_model_service

__all__ = [
    "ModelRegistry",
    "get_registry",
    "set_registry",
    "seed_models",
    "ModelSpec",
    "ModelPerformance",
    "ModelService",
    "get_model_service",
    "set_model_service",
    "Benchmark",
    "BenchmarkUnavailable",
    "PromotionRule",
    "hydrate_registry",
    "BenchmarkRecord",
    "BenchmarkStore",
    "MemoryBenchmarkStore",
    "SqlBenchmarkStore",
    "get_benchmark_store",
    "SandboxModelRunner",
    "benchmark_spec",
]
