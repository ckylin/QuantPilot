"""依赖清单与代码的一致性守卫。

起因：``app/data/imports.py`` 等 23 个模块在模块级 ``import pandas``，
``requirements.txt`` 里却没有 pandas。服务端启动会 import ``app.db`` →
``app.data`` → pandas，于是**照 requirements 干净安装的环境根本起不来**。
这个缺陷长期没被发现，是因为开发机上恰好全局装了 pandas。

静态检查：``app/`` 下所有模块级第三方 import，必须能在 requirements.txt 里
找到对应发行包。宁可比对粗糙，也不要再让"能跑只是因为我机器上刚好有"混过去。
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
REQUIREMENTS = ROOT / "requirements.txt"

# import 名与发行包名不一致的情况
IMPORT_TO_DIST = {
    "yaml": "pyyaml",
    "pil": "pillow",
    "pydantic_settings": "pydantic_settings",
    "python_multipart": "python_multipart",
    "multipart": "python_multipart",
    "cv2": "opencv_python",
    "sklearn": "scikit_learn",
}

# 本项目自身的包，不需要写进 requirements
LOCAL_ROOTS = {"app", "tests", "scripts"}


def _normalize(name: str) -> str:
    return name.strip().lower().replace("-", "_").replace(".", "_")


def _declared_distributions() -> set[str]:
    names: set[str] = set()
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        # psycopg[binary]>=3.1 -> psycopg
        base = re.split(r"[<>=!~;\[\s]", line, maxsplit=1)[0]
        if base:
            names.add(_normalize(base))
    return names


def _module_level_imports(path: Path) -> set[str]:
    """只看模块顶层（含 if TYPE_CHECKING 块内）的 import。

    函数体内的延迟 import 不强制进 requirements —— 那是可选能力
    （例如 qlib 只在沙箱里用）。
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:  # 语法坏掉由别的测试负责
        return set()

    found: set[str] = set()

    def walk(nodes: list[ast.stmt]) -> None:
        for node in nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # 相对 import，属于本包
                    continue
                if node.module:
                    found.add(node.module.split(".")[0])
            elif isinstance(node, ast.If):
                walk(node.body)
                walk(node.orelse)
            elif isinstance(node, ast.Try):
                walk(node.body)
                for handler in node.handlers:
                    walk(handler.body)
                walk(node.orelse)

    walk(tree.body)
    return found


def test_requirements_cover_all_module_level_imports() -> None:
    declared = _declared_distributions()
    stdlib = set(sys.stdlib_module_names)
    builtin_extra = {"__future__"}

    missing: dict[str, list[str]] = {}
    for path in sorted(APP_DIR.rglob("*.py")):
        for name in _module_level_imports(path):
            if name in stdlib or name in builtin_extra or name in LOCAL_ROOTS:
                continue
            dist = IMPORT_TO_DIST.get(name.lower(), name.lower())
            if _normalize(dist) in declared:
                continue
            missing.setdefault(name, []).append(str(path.relative_to(ROOT)))

    assert not missing, (
        "以下第三方包在代码里模块级导入，但 requirements.txt 未声明：\n"
        + "\n".join(f"  - {name}: {', '.join(files[:3])}"
                     + (" …" if len(files) > 3 else "")
                     for name, files in sorted(missing.items()))
        + "\n补 requirements.txt，或把该 import 下沉到函数内部（确实可选时）。"
    )


def test_requirements_declares_pandas_and_numpy() -> None:
    """历史上漏过这两个：数据层几乎每个模块都要，属于硬依赖。"""
    declared = _declared_distributions()
    assert "pandas" in declared
    assert "numpy" in declared
