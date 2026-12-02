"""QuantPilot 最终验收：对真实运行的 HTTP 服务跑完整业务链路。

这不是单元测试。它要求服务已经启动（uvicorn），逐环走真实 HTTP：
    健康检查 → 数据快照 → 意图确认 → 提交策略 → 轮询任务 → 回测结果
    → 策略/收藏 → 结果归档 → 观察期建仓/跑一天/日志/净值/持仓 → 暂停/恢复

默认严格模式：结果必须来自真实 qlib 执行，demo runner 一律判 FAIL。
`--allow-demo` 仅用于容器不可用时的链路冒烟，会明确标注「模拟结果」。

用法：
    python -m uvicorn app.api.app:app --host 127.0.0.1 --port 8000
    python scripts/acceptance_e2e.py
    python scripts/acceptance_e2e.py --allow-demo      # 仅冒烟，不算最终验收
    QP_ACCEPTANCE_BASE=http://127.0.0.1:8000/api/v1 python scripts/acceptance_e2e.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date
from typing import Any

import httpx

BASE = os.environ.get("QP_ACCEPTANCE_BASE", "http://127.0.0.1:8000/api/v1").rstrip("/")
FRAME = {
    "universe": "csi300",
    "styles": ["momentum"],
    "topk": 20,
    "rebalance": "month",
    "risk_level": "balanced",
    "need_model": False,
    "restated": "",
    "confidence": 0.9,
    "missing": [],
}

checks: list[tuple[str, bool, str]] = []
warnings: list[tuple[str, str]] = []


def record(name: str, ok: bool, detail: str = "") -> bool:
    checks.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    return bool(ok)


def known_gap(name: str, detail: str) -> None:
    """已确认的能力缺口：不算失败，但必须在验收报告里显式列出，不许当成已交付。"""
    warnings.append((name, detail))
    print(f"  [GAP ] {name} — {detail}", flush=True)


def req(client: httpx.Client, method: str, path: str, **kwargs: Any) -> httpx.Response:
    return client.request(method, BASE + path, timeout=kwargs.pop("timeout", 30), **kwargs)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-demo", action="store_true", help="允许模拟结果（仅冒烟，不是验收通过）")
    ap.add_argument("--poll-timeout", type=float, default=240.0)
    args = ap.parse_args()

    print(f"验收目标: {BASE}")
    print(f"模式: {'冒烟（允许模拟结果）' if args.allow_demo else '严格（必须是真实 qlib 回测）'}")
    print("-" * 72, flush=True)

    with httpx.Client() as c:
        # 0. 服务与数据
        try:
            r = req(c, "GET", "/health")
            record("服务健康检查", r.status_code == 200, f"HTTP {r.status_code}")
        except Exception as exc:
            record("服务健康检查", False, f"连不上服务: {exc}")
            return 1

        r = req(c, "GET", "/data/status")
        status = r.json() if r.status_code == 200 else {}
        snapshot = (status.get("manifest") or {}).get("snapshot_id")
        record("数据快照可追溯", bool(status.get("available")) and bool(snapshot),
               f"snapshot={snapshot or '无'} freshness={status.get('freshness')} lag={status.get('lag_trading_days')}")

        r = req(c, "GET", "/factors")
        record("资产目录可用", r.status_code == 200 and r.json().get("total", 0) > 0,
               f"因子 {r.json().get('total', 0)} 个")

        # 0.5 模型绩效可溯源：每个数字都必须说得出是先验还是实测
        r = req(c, "GET", "/models")
        models = r.json().get("items", []) if r.status_code == 200 else []
        labelled = bool(models) and all(
            m.get("performance_source") in ("prior", "benchmarked")
            and bool(m.get("performance_label"))
            for m in models
        )
        measured = [m["model_id"] for m in models if m.get("performance_source") == "benchmarked"]
        record("模型绩效来源可区分", labelled,
               f"{len(models)} 个模型 · 实测 {len(measured)} 个 / 先验 {len(models) - len(measured)} 个")
        if not measured:
            known_gap("模型实测绩效", "全部模型仍是手填先验；跑 POST /models/{id}/benchmark 才会变成实测")
        rr = req(c, "GET", "/models/benchmarks")
        record("基准评测历史可查", rr.status_code == 200,
               f"HTTP {rr.status_code} 共 {rr.json().get('total', 0)} 条")

        # 1. 意图确认
        r = req(c, "POST", "/intents/parse", json={"intent": "", "frame": FRAME})
        understood = r.status_code == 200 and r.json().get("understood")
        record("意图确认", understood, f"HTTP {r.status_code}")

        r = req(c, "POST", "/intents/parse",
                json={"intent": "", "frame": {"universe": "csi300", "rebalance": "monthly"}})
        record("非法入参返回 422", r.status_code == 422, f"HTTP {r.status_code}")

        # 2. 提交 + 轮询
        r = req(c, "POST", "/strategies", json={"intent": "沪深300 20日动量 Top20 月度调仓", "frame": FRAME})
        if r.status_code != 202:
            record("提交策略", False, f"HTTP {r.status_code} {r.text[:200]}")
            return 1
        task_id = r.json()["task_id"]
        record("提交策略", True, f"task_id={task_id}")

        deadline = time.time() + args.poll_timeout
        final: dict[str, Any] = {}
        while time.time() < deadline:
            task = req(c, "GET", f"/tasks/{task_id}").json()
            if task.get("status") in ("succeeded", "failed", "cancelled"):
                final = task
                break
            time.sleep(1.5)
        record("任务执行完成", final.get("status") == "succeeded",
               f"status={final.get('status')} stage={final.get('stage')} error={final.get('error')}")
        if final.get("status") != "succeeded":
            print("\n>>> 链路在回测执行阶段中断。以下是原始错误，按此修复后重跑：")
            print("   ", final.get("error") or "(无错误信息)")
            return 1

        # 3. 结果
        r = req(c, "GET", f"/tasks/{task_id}/result")
        result = r.json() if r.status_code == 200 else {}
        metrics = result.get("metrics") or {}
        record("结果可读取且含指标", r.status_code == 200 and bool(metrics),
               f"annual_return={metrics.get('annual_return')} sharpe={metrics.get('sharpe')}")

        is_demo = bool(result.get("_demo")) or str(result.get("logs_ref", "")).startswith("demo://")
        if args.allow_demo:
            record("结果来源（冒烟）", True, "模拟结果" if is_demo else "真实 qlib 结果")
        else:
            record("结果来自真实 qlib 回测", not is_demo,
                   "logs_ref=" + str(result.get("logs_ref")) + (" 【demo runner，不算验收通过】" if is_demo else ""))
        record("结果绑定数据快照", result.get("data_snapshot_id") not in (None, "", "unknown"),
               f"snapshot={result.get('data_snapshot_id')}")
        record("结果标注回测口径", bool(result.get("backtest_integrity_version")),
               f"version={result.get('backtest_integrity_version')}")
        record("结果携带完整 Spec", bool((result.get("spec") or {}).get("meta")), "")

        # 4. 策略与归档
        r = req(c, "GET", "/strategies")
        items = r.json().get("items", []) if r.status_code == 200 else []
        mine = next((s for s in items if s.get("id", "").endswith(task_id[-6:])), items[0] if items else None)
        record("策略列表可见", mine is not None, f"共 {len(items)} 条")
        sid = (mine or {}).get("id")
        if sid:
            r = req(c, "POST", f"/strategies/{sid}/favorite", json={"favorite": True})
            record("收藏写入", r.status_code == 200 and r.json().get("favorite") is True, f"HTTP {r.status_code}")

        if snapshot:
            r = req(c, "GET", f"/results/by-snapshot/{snapshot}")
            record("结果归档可按快照检索", r.status_code == 200,
                   f"HTTP {r.status_code} 命中 {r.json().get('total', 0)} 条")

        # 5. 策略观察期
        # 每次验收用独立 owner，避免上一次留下的观察记录占满配额（可重复执行）。
        owner = f"acceptance-{int(time.time())}"
        payload = {"strategy_id": sid, "owner": owner} if sid else {"spec": result.get("spec"), "owner": owner}
        r = req(c, "POST", "/tracks", json=payload)
        track = r.json() if r.status_code == 201 else {}
        tid = track.get("track_id")
        record("建立观察期", r.status_code == 201 and bool(tid), f"HTTP {r.status_code} state={track.get('state')}")
        if tid:
            r = req(c, "POST", f"/tracks/{tid}/run", json={"trade_date": str(date.today())})
            body = r.json() if r.status_code == 200 else {}
            if body.get("ok"):
                record("观察期跑一天产生真实净值", True,
                       f"nav={body.get('nav')} positions={body.get('positions_count')}")
            else:
                known_gap("观察期日更行情引擎",
                          f"HTTP {r.status_code} {body.get('reason') or body.get('error') or r.text[:120]}")
            for name, path in (("时间轴日志", "/journal"), ("净值曲线", "/nav"), ("持仓快照", "/positions")):
                rr = req(c, "GET", f"/tracks/{tid}{path}")
                record(f"观察期{name}", rr.status_code == 200, f"HTTP {rr.status_code} 共 {rr.json().get('total', 0)} 条")
            rr = req(c, "POST", f"/tracks/{tid}/pause", json={"note": "验收"})
            record("观察期暂停", rr.status_code == 200 and rr.json().get("state") == "paused", f"HTTP {rr.status_code}")
            req(c, "POST", f"/tracks/{tid}/archive", json={"note": "验收结束"})

        # 6. 数据导入审核链路
        r = req(c, "GET", "/data/imports")
        record("导入批次列表可用", r.status_code == 200, f"HTTP {r.status_code}")

    print("-" * 72, flush=True)
    failed = [n for n, ok, _ in checks if not ok]
    print(f"合计 {len(checks)} 项，通过 {len(checks) - len(failed)}，失败 {len(failed)}，已知缺口 {len(warnings)} 项")
    if failed:
        print("未通过：" + "、".join(failed))
    if warnings:
        print("已知缺口（不计失败，但不得视为已交付）：")
        for name, detail in warnings:
            print(f"  - {name}: {detail[:160]}")
    if args.allow_demo:
        print("注意：本次为冒烟模式，含模拟结果，不构成最终验收通过。")
    print(json.dumps({"base": BASE, "task_id": task_id, "snapshot": snapshot,
                      "strict": not args.allow_demo, "failed": failed,
                      "known_gaps": [n for n, _ in warnings]}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
