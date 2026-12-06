"""TaskService — orchestrates the full pipeline: intent -> spec -> code -> sandbox -> result.

Uses the Repository abstractions for persistence and the state machine for
validated transitions. Runs synchronously here; the API layer submits it to a
background worker (Phase 1) so POST returns immediately.

Design decisions:
- Stage B uses deterministic template rendering as the primary path: the Spec is
  already fully structured, so the fixed runner needs no LLM invention. This is
  faster, safer and works offline. An LLM code path remains available in
  CodeGenerator.generate() for future use.
- Every stage writes progress back to the task repository so GET /tasks/{id}
  reflects real state.
- Failures set status=failed with an error message (no silent swallowing).
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from typing import Any

from app.core.config import settings
from app.repositories.base import StrategyRepository, TaskRepository
from app.repositories.memory import InMemoryStrategyRepository, InMemoryTaskRepository
from app.services.executor.sandbox import SandboxExecutor
from app.services.llm.ast_guard import check_code
from app.services.llm.codegen_service import CodeGenerator
from app.services.llm.prompt_loader import PromptLoader
from app.services.llm.provider import LLMProvider
from app.services.llm.provider_factory import get_provider
from app.services.llm.spec_service import SpecGenerator

from app.orchestration.state_machine import (
    TaskStatus,
    progress_for,
    transition,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _add_caveat(plan: dict[str, Any] | None, note: str) -> dict[str, Any]:
    """把一条"我替你做的决定"追加进 plan；没有 plan 时新建一个。"""
    if plan is None:
        return {"card": None, "assumptions": [], "caveats": [note]}
    plan.setdefault("caveats", []).append(note)
    return plan


class TaskService:
    def __init__(
        self,
        provider: LLMProvider | None = None,
        task_repo: TaskRepository | None = None,
        strategy_repo: StrategyRepository | None = None,
        executor: SandboxExecutor | None = None,
        result_archive: Any | None = None,
    ):
        self.provider = provider or get_provider()
        self.prompts = PromptLoader()
        self.task_repo = task_repo or InMemoryTaskRepository()
        self.strategy_repo = strategy_repo or InMemoryStrategyRepository()
        self.executor = executor or SandboxExecutor()
        self.result_archive = result_archive

    # ---- 提交 -------------------------------------------------------------

    def submit(
        self,
        intent: str,
        structured_params: dict[str, Any] | None = None,
        dataset_ref: str | None = None,
        model_id: str | None = None,
        client: dict[str, Any] | None = None,
        frame: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """创建任务并返回（不执行）。执行由 run() 或后台 worker 触发。

        ``frame`` 为引导式入口已确认的 IntentFrame；给了它就不再调用 LLM 猜意图。
        """
        task_id = f"task-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
        task = {
            "task_id": task_id,
            "status": "pending",
            "progress": 0,
            "stage": None,
            "intent": intent,
            "structured_params": structured_params or {},
            "dataset_ref": dataset_ref,
            "model_id": model_id,
            "client": client or {},
            "frame": frame,
            "error": None,
            "created_at": _now(),
            "finished_at": None,
            "result": None,
        }
        self.task_repo.save(task)
        return dict(task)

    # ---- 状态更新 ---------------------------------------------------------

    def _set_stage(self, task_id: str, target: TaskStatus, stage: str) -> None:
        task = self.task_repo.get(task_id)
        if not task:
            return
        current = task["status"]
        # 同一状态内仅更新 stage/progress，不算状态转移
        new_status = current if current == target else transition(current, target)  # type: ignore[arg-type]
        self.task_repo.update(task_id, {
            "status": new_status,
            "stage": stage,
            "progress": progress_for(stage),
        })

    def _fail(self, task_id: str, error: str) -> None:
        task = self.task_repo.get(task_id)
        if not task:
            return
        status = task["status"]
        # running/repairing 可直接 failed；其他状态按状态机推进
        try:
            new_status = transition(status, "failed")  # type: ignore[arg-type]
        except Exception:
            new_status = "failed"
        self.task_repo.update(task_id, {
            "status": new_status, "error": error, "finished_at": _now(),
        })

    # ---- 执行全流程 --------------------------------------------------------

    def run(self, task_id: str) -> dict[str, Any]:
        """同步执行任务全流程。返回最终 task（含 result 或 error）。"""
        task = self.task_repo.get(task_id)
        if not task:
            raise KeyError(f"任务不存在: {task_id}")

        try:
            # PENDING -> QUEUED -> RUNNING
            self._set_stage(task_id, "queued", "intent")
            self._set_stage(task_id, "running", "intent")

            # Stage A: 想法 -> Spec
            # 引导式入口（已确认 frame）走确定性编译，不消耗 LLM、不会理解跑偏；
            # 自由输入走 LLM 生成，失败时再退回规则解析。
            data_last = self._data_last()
            plan: dict[str, Any] | None = None
            if task.get("frame"):
                spec, plan = self._spec_from_frame(task)
            else:
                spec, _trace = SpecGenerator(self.provider, self.prompts).generate(
                    task["intent"], task.get("structured_params") or {},
                    data_last=data_last,
                )
            # 资产引用覆盖：数据工坊数据集 + 模型工坊模型
            self._apply_asset_refs(spec, task)
            # 等权组合下单票权重 = 1/topk；topk 太小时会突破单票上限。
            risk_note = self._apply_risk_limits(spec)
            if risk_note:
                if plan and plan.get("card"):
                    plan["card"]["买多少"] = f"{spec.portfolio.topk} 只，等权买入"
                plan = _add_caveat(plan, risk_note)
            # LLM 仍可能给出超出数据覆盖的区间（例如写死"今年年底"）。
            # 截断到行情末日再进沙箱，否则会被新鲜度门禁整条拦掉。
            clamp_note = self._clamp_spec_to_data_last(spec, data_last)
            if clamp_note:
                plan = _add_caveat(plan, clamp_note)
            self.task_repo.update(task_id, {"spec": spec.model_dump(mode="json")})
            self._set_stage(task_id, "running", "spec")

            # Stage B: Spec -> 代码（确定性渲染为主）
            code = CodeGenerator(self.provider, self.prompts).render_deterministic(
                spec, provider_uri=getattr(self.executor, "code_provider_uri", None)
            )
            extra = self._allowed_imports()
            passed, errors = check_code(code, self.prompts.code_template(spec.signal.type),
                                        extra_imports=extra)
            if not passed:
                raise RuntimeError(f"生成代码未通过 AST 检查: {errors}")
            self._set_stage(task_id, "running", "code")

            # 沙箱执行。新鲜度以回测区间末日为准：固定历史区间（如 2020-2024）
            # 只要数据覆盖到 end 就够用，不该拿墙上时钟误判为陈旧。
            self._set_stage(task_id, "running", "backtest")
            execution = self.executor.execute(
                code, task_id=task_id, as_of=spec.date_range.end
            )
            if not execution.success:
                raise RuntimeError(f"回测执行失败: {'; '.join(execution.errors)}")

            # 结果标准化 + 落库
            result = dict(execution.result or {})
            # 绑定数据快照与回测口径版本，保证结果可复现（W1）
            result["data_snapshot_id"] = self._snapshot_id()
            result["backtest_integrity_version"] = settings.backtest_integrity_version
            result.setdefault("strategy_type", spec.signal.type)
            # 结果必须携带完整 Spec（result-schema.md 契约）：前端用它显示
            # 策略名/类型/参数；执行器可能不返回 spec（如 demo runner），这里补全。
            result["spec"] = spec.model_dump(mode="json")
            result["task_id"] = task_id  # 执行器已注入，这里再确保
            # 止损触发是"我替你做的决定"，必须让用户看见，不能埋在执行器里。
            risk_control = result.get("risk_control") or {}
            if risk_control.get("triggered"):
                plan = _add_caveat(
                    plan,
                    f"回撤止损已触发（{risk_control.get('trigger_date')}）："
                    f"组合回撤达到 {risk_control.get('max_drawdown', 0):.0%} 后清仓并保持空仓，"
                    "之后不再交易；指标是止损后的结果。",
                )
            # 零代码入口：把"我替你做了哪些决定"带给前端展示
            if plan:
                result["plan"] = plan
            self._set_stage(task_id, "running", "result")

            strategy_id = self.strategy_repo.save({
                "id": f"STR-{task_id[-6:]}",
                "name": spec.meta.name,
                "intent": task["intent"],
                "spec": spec.model_dump(mode="json"),
                "result": result,
                "favorite": False,
                "created_at": _now(),
            })
            result["strategy_id"] = strategy_id

            # RUNNING -> SUCCEEDED
            task = self.task_repo.get(task_id)
            final_status = transition(task["status"], "succeeded")  # type: ignore[arg-type]
            self.task_repo.update(task_id, {
                "status": final_status,
                "result": result,
                "progress": 100,
                "finished_at": _now(),
            })
            if self.result_archive is not None:
                try:
                    self.result_archive.save(
                        self.task_repo.get(task_id),
                        spec.model_dump(mode="json"),
                        result,
                    )
                except Exception as exc:  # 归档失败不影响主流程成功
                    result["archive_error"] = str(exc)
        except Exception as exc:
            self._fail(task_id, str(exc))

        return self.get_task(task_id)

    # ---- 零代码入口 -------------------------------------------------------

    def _spec_from_frame(self, task: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        """IntentFrame → Spec（确定性）。返回 (spec, plan)。"""
        from app.services.intent import FrameCompiler, IntentFrame

        frame = IntentFrame.model_validate(task["frame"])
        # 回测末日封顶到数据末日：不能排到没有行情的将来日期。
        compiled = FrameCompiler().compile(
            frame, intent=task["intent"], data_last=self._data_last()
        )
        plan = {
            "card": compiled.card,
            "assumptions": compiled.assumptions,
            "caveats": compiled.caveats,
        }
        return compiled.spec, plan

    def _data_last(self):
        """行情末日（manifest 优先，缺失返回 None）。"""
        from app.data.snapshot import data_last_date

        data_dir = getattr(self.executor, "data_dir", None)
        return data_last_date(data_dir, settings.data_snapshot_path or None)

    @staticmethod
    def _apply_risk_limits(spec: Any) -> str | None:
        """单票上限落到 topk：等权时 1/topk 必须 ≤ 上限，否则加持仓数。

        回测模板只做等权，所以用"至少持有 ceil(1/cap) 只"来落实约束；
        如果标的池容量不够，按容量封顶并在说明里承认可能超限。
        """
        caps = [
            value for value in (
                spec.portfolio.max_single_weight,
                spec.risk.max_single_weight,
            ) if value
        ]
        if not caps:
            return None
        cap = min(caps)
        topk = int(spec.portfolio.topk)
        if topk <= 0 or (1.0 / topk) <= cap + 1e-12:
            return None

        from app.schemas.strategy_spec import UNIVERSE_CAPACITY

        need = math.ceil(1.0 / cap)
        if spec.universe.type == "builtin":
            capacity = UNIVERSE_CAPACITY.get(spec.universe.name or "", 0)
        else:
            capacity = len(spec.universe.custom_symbols or [])
        effective = min(need, capacity) if capacity else need
        if effective <= topk:
            return None

        spec.portfolio.topk = effective
        if spec.portfolio.n_drop is not None and spec.portfolio.n_drop > effective:
            spec.portfolio.n_drop = effective
        note = (
            f"单只权重上限 {cap:.0%} 要求至少持有 {need} 只，"
            f"已把持仓数由 {topk} 调整为 {effective}"
        )
        if capacity and effective < need:
            note += f"（{spec.universe.name} 容量只有 {capacity}，实际可能超过上限）"
        return note

    @staticmethod
    def _clamp_spec_to_data_last(spec: Any, last: Any) -> str | None:
        """把超出数据覆盖的日期截断到 ``last``，返回给用户看的说明。

        Stage A 的默认区间是"今年年底"，真实数据通常只到最近一个交易日；
        不截断就会在沙箱前被新鲜度门禁拦下（错误信息对用户也不可操作）。
        样本区间与模型训练/测试段一并截断，保持 Spec 自洽。
        """
        if last is None:
            return None
        dr = spec.date_range
        if dr.end <= last:
            return None
        requested = dr.end
        dr.end = last
        if dr.start > dr.end:
            dr.start = dr.end
        for span in (dr.in_sample, dr.out_sample):
            if span is None:
                continue
            if span.end > last:
                span.end = last
            if span.start > span.end:
                span.start = span.end
        if spec.signal.type == "model" and spec.signal.model:
            for name in ("train", "valid", "test"):
                span = getattr(spec.signal.model.segments, name)
                if not span:
                    continue
                start_d, end_d = span
                setattr(
                    spec.signal.model.segments, name,
                    (min(start_d, last), min(end_d, last)),
                )
        return (
            f"回测区间原定到 {requested.isoformat()}，但行情只覆盖到 "
            f"{last.isoformat()}，已按数据末日截断"
        )

    def _snapshot_id(self) -> str:
        """Best-effort snapshot id from the executor's data directory."""
        data_dir = getattr(self.executor, "data_dir", None)
        if not data_dir:
            return "unknown"
        try:
            from app.data.snapshot import load_manifest

            manifest = load_manifest(
                data_dir, settings.data_snapshot_path or None
            )
            return str(manifest.get("snapshot_id", "unknown"))
        except Exception:
            return "unknown"

    # ---- 资产引用 ---------------------------------------------------------

    def _apply_asset_refs(self, spec: Any, task: dict[str, Any]) -> None:
        """把 dataset_ref / model_id 覆盖进 Spec。"""
        dataset_ref = task.get("dataset_ref")
        model_id = task.get("model_id")
        if model_id and spec.signal.type == "model" and spec.signal.model:
            spec.signal.model.model_id = model_id
            spec.signal.model.type = model_id if self._is_known_model(model_id) else spec.signal.model.type
        if dataset_ref and spec.signal.type == "model" and spec.signal.model:
            if not settings.dataset_resolver_enabled:
                spec.signal.model.dataset_ref = dataset_ref
                return

            # W3: 让 DataFoundry 的数据集真正参与回测，而不是只记录一个字符串。
            from app.data.service import get_data_service
            from app.schemas.strategy_spec import ModelConfig

            patch = get_data_service().dataset_spec_patch(dataset_ref)
            merged = spec.signal.model.model_dump()
            merged.update(patch)
            spec.signal.model = ModelConfig.model_validate(merged)

    @staticmethod
    def _is_known_model(model_id: str) -> bool:
        try:
            from app.models import get_registry
            return get_registry().get(model_id) is not None
        except Exception:
            return False

    @staticmethod
    def _allowed_imports() -> set[str]:
        try:
            from app.models import get_model_service
            return get_model_service().allowed_imports()
        except Exception:
            return set()

    # ---- 查询 -------------------------------------------------------------

    def get_task(self, task_id: str) -> dict[str, Any]:
        t = self.task_repo.get(task_id)
        if not t:
            raise KeyError(f"任务不存在: {task_id}")
        # 结果不塞进任务查询（单独接口），避免响应过大
        view = {k: v for k, v in t.items() if k not in ("result", "spec")}
        return view

    def get_result(self, task_id: str) -> dict[str, Any] | None:
        t = self.task_repo.get(task_id)
        if not t:
            raise KeyError(f"任务不存在: {task_id}")
        return t.get("result")

    def list_strategies(self, favorite_only: bool = False) -> list[dict[str, Any]]:
        # 列表不返回大体积 result
        items = [
            {k: v for k, v in s.items() if k != "result"}
            for s in self.strategy_repo.list(favorite_only=favorite_only)
        ]
        # 进程重启后内存为空，策略历史仍在归档里；只返回内存会让
        # /strategies 变成"永远为空"，与持久化承诺矛盾。
        if self.result_archive is not None:
            try:
                archived = self.result_archive.list_strategies(
                    favorite_only=favorite_only
                )
            except Exception:  # 归档不可用不应拖垮目录接口
                archived = []
            seen = {str(s.get("id")) for s in items}
            items.extend(a for a in archived if str(a.get("id")) not in seen)
        if favorite_only:
            items = [s for s in items if s.get("favorite")]
        items.sort(key=lambda s: str(s.get("created_at") or ""), reverse=True)
        return items

    def set_favorite(self, strategy_id: str, favorite: bool) -> None:
        if self.strategy_repo.get(strategy_id) is not None:
            self.strategy_repo.set_favorite(strategy_id, favorite)
            return
        if self.result_archive is not None:
            try:
                if self.result_archive.set_favorite(strategy_id, favorite):
                    return
            except Exception:
                pass
        raise KeyError(strategy_id)

    def get_strategy(self, strategy_id: str) -> dict[str, Any] | None:
        """内存优先；重启后回落到持久化归档。"""
        strategy = self.strategy_repo.get(strategy_id)
        if strategy is not None:
            return strategy
        if self.result_archive is not None:
            try:
                return self.result_archive.get_strategy(strategy_id)
            except Exception:
                return None
        return None
