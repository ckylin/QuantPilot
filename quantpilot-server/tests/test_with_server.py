"""``scripts/with_server.py`` 的控制流守卫。

回归背景：``--assert-backend`` 断言成功后曾直接 ``return 0``，
``--`` 后面的命令**从来不执行** —— 于是
``with_server.py --assert-backend sqlite -- acceptance_e2e.py``
会"通过"但一条验收都没跑过。这类假通过比失败更危险：它让人以为验过了。

测试不真起 uvicorn，把 wait_health / Popen / run 换掉，只验控制流。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "with_server.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("qp_with_server", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeProc:
    pid = 4321

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass


@pytest.fixture()
def harness(monkeypatch):
    module = _load_module()
    calls: list[list[str]] = []

    monkeypatch.setattr(module, "wait_health", lambda port, timeout: {
        "database": {"backend": "sqlite", "available": True},
    })
    monkeypatch.setattr(module.subprocess, "Popen", lambda *a, **k: _FakeProc())

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))

        class _Result:
            returncode = 0

        return _Result()

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    return module, calls


def _argv(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["with_server.py", *args])


def test_assert_backend_still_runs_command(harness, monkeypatch):
    """断言通过后必须继续执行 -- 后面的命令，不能提前返回。"""
    module, calls = harness
    _argv(monkeypatch, "--assert-backend", "sqlite", "--", "echo", "hi")

    assert module.main() == 0
    assert calls == [["echo", "hi"]], "断言通过后命令被吞掉了"


def test_assert_backend_only_is_allowed(harness, monkeypatch):
    """只做健康断言时不必带命令。"""
    module, calls = harness
    _argv(monkeypatch, "--assert-backend", "sqlite")

    assert module.main() == 0
    assert calls == []


def test_assert_backend_mismatch_skips_command(harness, monkeypatch):
    """后端不符时应当失败，且不执行子命令（避免在错的环境里跑验收）。"""
    module, calls = harness
    monkeypatch.setattr(module, "wait_health", lambda port, timeout: {
        "database": {"backend": "postgresql", "available": True},
    })
    _argv(monkeypatch, "--assert-backend", "sqlite", "--", "echo", "hi")

    assert module.main() == 1
    assert calls == []


def test_unavailable_database_fails_assertion(harness, monkeypatch):
    """库不可达时即使 backend 名字对也不算通过。"""
    module, calls = harness
    monkeypatch.setattr(module, "wait_health", lambda port, timeout: {
        "database": {"backend": "sqlite", "available": False},
    })
    _argv(monkeypatch, "--assert-backend", "sqlite", "--", "echo", "hi")

    assert module.main() == 1
    assert calls == []


def test_command_without_assert_backend_runs(harness, monkeypatch):
    """不带断言时也要能直接跑命令（原有行为不能丢）。"""
    module, calls = harness
    _argv(monkeypatch, "--", "python", "scripts/acceptance_e2e.py")

    assert module.main() == 0
    assert calls == [["python", "scripts/acceptance_e2e.py"]]
