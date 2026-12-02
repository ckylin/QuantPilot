#!/usr/bin/env python
"""在临时端口起一个 uvicorn，跑命令或检查健康，然后确保收摊。

用于"必须对着真实 HTTP 服务验证"的场景，避免手工开两个终端：

    python scripts/with_server.py --assert-backend postgresql
    python scripts/with_server.py -- python scripts/acceptance_e2e.py --allow-demo

选项：
  --port N              指定端口（默认挑一个空闲端口）
  --timeout S           等待 /health 就绪的秒数（默认 60）
  --assert-backend X    启动后校验 /api/v1/health 的 database.backend == X
  --keep                退出时保留服务进程（仅调试用，会打印 PID 与端口）

子进程会拿到 `QP_ACCEPTANCE_BASE=http://127.0.0.1:<port>/api/v1`（若原环境未设置），
这样 acceptance_e2e.py 无需额外参数就能打到这个临时服务。

退出码：子命令的退出码；健康断言失败为 1；启动超时为 4。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def health_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/api/v1/health"


def wait_health(port: int, timeout: float) -> dict:
    deadline = time.time() + timeout
    last = "未尝试"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(health_url(port), timeout=2) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
            time.sleep(0.4)
    raise TimeoutError(last)


def tail(path: Path, lines: int = 25) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return "(无法读取服务日志)"
    return "\n".join(data[-lines:]) if data else "(服务无输出)"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="临时起一个 uvicorn 做健康检查或跑验收命令",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--port", type=int, default=0, help="监听端口（默认随机空闲端口）")
    ap.add_argument("--timeout", type=float, default=60.0, help="等待就绪秒数")
    ap.add_argument("--assert-backend", default=None,
                    help="校验 health.database.backend 等于该值（如 postgresql）")
    ap.add_argument("--keep", action="store_true", help="退出时不杀服务（调试）")
    ap.add_argument("command", nargs=argparse.REMAINDER, help="-- 之后是要执行的命令")
    args = ap.parse_args()

    command = [c for c in args.command if c != "--"]
    if not args.assert_backend and not command:
        return fail("需要 --assert-backend 或 `-- <命令>` 之一")

    port = args.port or free_port()
    env = dict(os.environ)
    env.setdefault("QP_ACCEPTANCE_BASE", f"http://127.0.0.1:{port}/api/v1")

    log = tempfile.NamedTemporaryFile(
        prefix="qp-uvicorn-", suffix=".log", delete=False, mode="w+", encoding="utf-8"
    )
    log_path = Path(log.name)

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.api.app:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(SERVER_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    print(f"[with_server] uvicorn :{port} pid={proc.pid}", flush=True)

    try:
        try:
            health = wait_health(port, args.timeout)
        except TimeoutError as exc:
            print(f"[with_server] 服务未就绪：{exc}", file=sys.stderr)
            print(tail(log_path), file=sys.stderr)
            return 4

        print(f"[with_server] health: {json.dumps(health, ensure_ascii=False)}", flush=True)

        if args.assert_backend:
            db = health.get("database") or {}
            expected = args.assert_backend
            actual = db.get("backend")
            if actual != expected or not db.get("available"):
                print(
                    f"[with_server] 断言失败：期望 backend={expected} 且 available=true，"
                    f"实际 backend={actual} available={db.get('available')}",
                    file=sys.stderr,
                )
                return 1
            print(f"[with_server] 后端断言通过：{expected}", flush=True)

        if not command:
            return 0

        print(f"[with_server] 执行：{' '.join(command)}", flush=True)
        return subprocess.run(command, cwd=str(SERVER_DIR), env=env).returncode
    finally:
        if args.keep:
            print(f"[with_server] --keep：服务仍在 :{port} pid={proc.pid}", flush=True)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            log.close()
            try:
                log_path.unlink()
            except OSError:
                pass


def fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
