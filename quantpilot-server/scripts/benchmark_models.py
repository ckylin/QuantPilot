#!/usr/bin/env python
"""模型基准评测 CLI：把注册表里的手填先验换成实测绩效。

    # 先看会执行什么代码（不训练、不碰数据库）
    python scripts/benchmark_models.py --all --dry-run

    # 真跑（需要 podman machine 已启动 + 行情不滞后）
    python scripts/benchmark_models.py --all
    python scripts/benchmark_models.py --model lgbm --model linear
    python scripts/benchmark_models.py --model lgbm --params '{"num_leaves": 63}'

结果写入 ``qp_model_benchmarks``（append-only），并立即覆盖注册表里的先验。
评测跑不起来时**不写任何数字**，只在报告里标明原因——这是这个脚本唯一的底线。

Windows 注意：``python`` 常指向系统解释器（如 3.14）而非项目 venv，
会报 ``No module named 'pydantic_settings'``。用项目的 venv 跑：
``.venv\\Scripts\\python.exe scripts\\benchmark_models.py ...``
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from app.core.config import settings
    from app.models import (
        Benchmark,
        BenchmarkUnavailable,
        ModelRegistry,
        PromotionRule,
        SandboxModelRunner,
        get_benchmark_store,
        get_registry,
        hydrate_registry,
    )
except ModuleNotFoundError as exc:  # 解释器不对最常见：系统 python 而非项目 venv
    _venv = Path(__file__).resolve().parents[1] / ".venv" / "Scripts" / "python.exe"
    print(f"[FATAL] 缺少依赖 {exc.name}，当前解释器：{sys.executable}", file=sys.stderr)
    if _venv.exists():
        print(f"        项目 venv 在：{_venv}", file=sys.stderr)
        print(f'        改用：「{_venv}」 scripts/benchmark_models.py --all --dry-run', file=sys.stderr)
    else:
        print("        先建环境：python -m venv .venv && "
              ".venv\\Scripts\\python.exe -m pip install -r requirements.txt", file=sys.stderr)
    sys.exit(2)


def _targets(registry: ModelRegistry, args: argparse.Namespace) -> list[str]:
    if args.model:
        return args.model
    items = registry.available()
    if not args.include_gpu:
        items = [m for m in items if not m.requires_gpu]
    return [m.model_id for m in items]


def main() -> int:
    ap = argparse.ArgumentParser(description="跑模型基准评测，用实测绩效覆盖先验")
    ap.add_argument("--model", action="append", help="模型 id，可重复；缺省配合 --all")
    ap.add_argument("--all", action="store_true", help="评测全部可生成模型")
    ap.add_argument("--include-gpu", action="store_true", help="把需 GPU 的模型也算进 --all（会失败）")
    ap.add_argument("--params", default="{}", help="超参覆盖 JSON，仅白名单 key 生效")
    ap.add_argument("--dataset", default=settings.model_benchmark_dataset)
    ap.add_argument("--dry-run", action="store_true", help="只渲染要执行的脚本，不训练")
    ap.add_argument("--no-persist", action="store_true",
                    help="即使有库也不落库（结果仅本次进程有效，重启退回先验）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args()

    try:
        overrides = json.loads(args.params or "{}")
    except json.JSONDecodeError as exc:
        print(f"--params 不是合法 JSON: {exc}", file=sys.stderr)
        return 2

    registry = get_registry()
    targets = _targets(registry, args)
    if not targets:
        print("没有可评测的模型：用 --model 指定，或加 --all", file=sys.stderr)
        return 2

    runner = SandboxModelRunner()

    if args.dry_run:
        # 干跑不碰数据库：连不上库也不该挡住"看代码"这个动作。
        for model_id in targets:
            try:
                spec = runner.model_service.registry.require(model_id)
            except KeyError:
                print(f"[skip] 未注册: {model_id}")
                continue
            print(f"===== {model_id} [{spec.name}] 评测脚本 =====")
            print(runner.render(model_id, overrides))
        return 0

    store = None
    if args.no_persist:
        print("[warn] --no-persist：结果只在本次进程内生效，重启后仍显示先验",
              file=sys.stderr)
    else:
        try:
            store = get_benchmark_store()
            # 先把历史实测值回填，报告里的"评测前"才是真实起点（而不是永远显示先验）。
            hydrate_registry(registry, store)
        except Exception as exc:  # noqa: BLE001
            print(f"[FATAL] 连不上评测结果库：{exc}", file=sys.stderr)
            print("        不落库的评测等于白跑——重启后 /models 又回到先验。", file=sys.stderr)
            print("        确实只想跑一次不留痕，加 --no-persist。", file=sys.stderr)
            return 2

    rule = PromotionRule(
        min_ic=settings.model_benchmark_min_ic,
        min_ir=settings.model_benchmark_min_ir,
        max_fit_seconds=float(settings.model_benchmark_timeout_sec),
    )
    bench = Benchmark(registry, runner, dataset_ref=args.dataset, rule=rule,
                      store=store, runner_name=runner.name)

    report = []
    failed = 0
    for model_id in targets:
        spec = registry.get(model_id)
        if spec is None:
            report.append({"model_id": model_id, "error": "未注册"})
            failed += 1
            continue
        before = spec.performance
        try:
            passed, perf, reasons = bench.evaluate(model_id, overrides)
        except BenchmarkUnavailable as exc:
            report.append({"model_id": model_id, "error": f"评测不可用: {exc}",
                           "before": before.model_dump(mode="json")})
            failed += 1
            continue
        except ValueError as exc:  # 如需 GPU、超参非法等
            report.append({"model_id": model_id, "error": str(exc)})
            failed += 1
            continue

        report.append({
            "model_id": model_id,
            "passed": passed,
            "reasons": reasons,
            "before": before.model_dump(mode="json"),
            "after": perf.model_dump(mode="json"),
            "status": registry.require(model_id).status,
        })

    if args.json:
        print(json.dumps({"dataset": args.dataset, "items": report}, ensure_ascii=False, indent=2))
    else:
        print(f"评测数据集: {args.dataset} · 门槛 IC>={rule.min_ic} ICIR>={rule.min_ir}")
        print("-" * 78)
        for row in report:
            if "error" in row:
                print(f"  [SKIP] {row['model_id']:<16} {row['error'][:90]}")
                continue
            flag = "PASS" if row["passed"] else "FAIL"
            before = row["before"]
            after = row["after"]
            print(f"  [{flag}] {row['model_id']:<16} "
                  f"IC {before.get('ic_mean')} -> {after.get('ic_mean'):+.4f} · "
                  f"ICIR {before.get('ir')} -> {after.get('ir'):.2f} · "
                  f"N={after.get('n_samples')} · {after.get('fit_seconds'):.1f}s · "
                  f"status={row['status']}")
            for reason in row["reasons"]:
                print(f"          未过关: {reason}")
        print("-" * 78)
        ok = sum(1 for r in report if r.get("passed"))
        print(f"合计 {len(report)} 个：过关 {ok}，未过关 "
              f"{sum(1 for r in report if 'passed' in r and not r['passed'])}，"
              f"评测不可用 {sum(1 for r in report if 'error' in r)}")

    failed += len(bench.persist_errors)
    if bench.persist_errors and not args.no_persist:
        print("-" * 78)
        print(f"[FATAL] {len(bench.persist_errors)} 条结果没能入库，重启后会退回先验：",
              file=sys.stderr)
        for err in bench.persist_errors:
            print(f"        {err}", file=sys.stderr)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
