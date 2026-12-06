"""W10 — 结果落库、快照绑定与重启后可读。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.api import deps as api_deps
from app.db.factories import reset_factories
from app.db.repositories import MemoryResultArchive, PgResultArchive
from app.db.session import configure_database, get_session_factory, init_db, reset_database
from app.orchestration import TaskService
from app.services.executor.sandbox import RESULT_MARKER, SandboxExecutor
from app.services.llm.provider import OfflineProvider


def _fake_runner(script_path, task_id, timeout):
    result = {
        "task_id": task_id, "status": "done",
        "metrics": {"annual_return": 0.1},
        "series": {"nav": [], "drawdown": [], "benchmark_nav": []},
    }
    return RESULT_MARKER + json.dumps(result) + "\n", "", 0, False


def test_pg_archive_roundtrip() -> None:
    configure_database("sqlite://")
    try:
        init_db()
        archive = PgResultArchive(get_session_factory())
        task = {"task_id": "task-1", "status": "succeeded", "intent": "测试",
                "spec": {}, "progress": 100, "created_at": "2024-01-02T00:00:00",
                "finished_at": "2024-01-02T00:01:00"}
        result = {"task_id": "task-1", "data_snapshot_id": "snap-1",
                  "backtest_integrity_version": "t1_open", "metrics": {}}
        archive.save(task, {"meta": {"name": "测试策略"}}, result)

        assert archive.get_task("task-1")["status"] == "succeeded"
        assert archive.get_result("task-1")["data_snapshot_id"] == "snap-1"
        assert len(archive.list_by_snapshot("snap-1")) == 1

        # 重启后 /strategies 依赖归档：列表、详情、收藏都要能读回
        strategies = archive.list_strategies()
        assert [s["name"] for s in strategies] == ["测试策略"]
        sid = strategies[0]["id"]
        assert archive.set_favorite(sid, True) is True
        assert archive.list_strategies(favorite_only=True)[0]["id"] == sid
        detail = archive.get_strategy(sid)
        assert detail is not None and detail["spec"]["meta"]["name"] == "测试策略"
    finally:
        reset_database()


def test_task_service_writes_archive() -> None:
    archive = MemoryResultArchive()
    svc = TaskService(
        provider=OfflineProvider(),
        executor=SandboxExecutor(runner="fake", fake_runner=_fake_runner),
        result_archive=archive,
    )
    task = svc.submit("沪深300动量Top20")
    svc.run(task["task_id"])

    stored = archive.get_result(task["task_id"])
    assert stored is not None
    assert "data_snapshot_id" in stored
    assert "backtest_integrity_version" in stored


def test_api_falls_back_to_archive_after_restart() -> None:
    reset_factories()
    archive = MemoryResultArchive()
    task = {"task_id": "task-old", "status": "succeeded", "intent": "旧任务",
            "spec": {}, "progress": 100}
    result = {"task_id": "task-old", "status": "done",
              "data_snapshot_id": "snap-old", "metrics": {}}
    archive.save(task, {}, result)

    from app.db import factories

    factories._memory_result_archive = archive  # 模拟进程内默认归档实例

    fresh = TaskService(
        provider=OfflineProvider(),
        executor=SandboxExecutor(runner="fake", fake_runner=_fake_runner),
        result_archive=archive,
    )
    api_deps.set_task_service(fresh)
    client = TestClient(create_app())

    assert client.get("/api/v1/tasks/task-old").json()["status"] == "succeeded"
    assert client.get("/api/v1/tasks/task-old/result").json()["data_snapshot_id"] == "snap-old"
    assert client.get("/api/v1/results/by-snapshot/snap-old").json()["total"] == 1

    # 内存仓储为空，但历史策略必须从归档里读回来
    listed = client.get("/api/v1/strategies").json()
    assert listed["total"] == 1
    archived_id = listed["items"][0]["id"]
    assert client.post(f"/api/v1/strategies/{archived_id}/favorite",
                       json={"favorite": True}).status_code == 200
    assert client.get("/api/v1/strategies",
                      params={"favorite_only": True}).json()["total"] == 1

    reset_factories()
