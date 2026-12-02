"""W8 — 版本化 qlib 路径与缓存配置。"""

from __future__ import annotations

from app.core.config import settings
from app.data.versions import prune_old_versions, resolve_active
from app.schemas import StrategySpec
from app.services.llm.ast_guard import check_code
from app.services.llm.codegen_service import CodeGenerator
from app.services.llm.prompt_loader import PromptLoader


def test_generated_code_has_no_hardcoded_provider(base_spec, monkeypatch) -> None:
    monkeypatch.setattr(settings, "qlib_provider_uri", "/custom/qlib")
    monkeypatch.setattr(settings, "qlib_cache_dir", "/custom/cache")

    code = CodeGenerator(None, PromptLoader()).render_deterministic(
        StrategySpec.model_validate(base_spec)
    )

    assert "/data/qlib" not in code
    assert "PROVIDER_URI = '/custom/qlib'" in code
    assert "CACHE_DIR = '/custom/cache'" in code
    assert "def _init_qlib()" in code
    assert "DiskExpressionCache" in code
    passed, errors = check_code(code, PromptLoader().code_template("expression"))
    assert passed, errors


def test_prune_old_versions_keeps_recent(tmp_path) -> None:
    active = tmp_path / "cn_data"
    active.mkdir()
    for index in range(4):
        (tmp_path / f".cn_data-staging-v{index}").mkdir()

    removed = prune_old_versions(active, keep=2)

    assert len(removed) == 2
    assert active.is_dir()
    remaining = list(tmp_path.glob(".cn_data-staging-*"))
    assert len(remaining) == 2
    assert resolve_active(active) == active.resolve()
