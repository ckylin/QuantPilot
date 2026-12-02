"""Runtime settings for the QuantPilot server.

All settings can be overridden via environment variables prefixed with ``QP_``
(e.g. ``QP_LLM_API_KEY``) or a ``.env`` file at the project root.
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# quantpilot-server/  (app/core/config.py -> app/core -> app -> quantpilot-server)
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 容器内 qlib 数据的固定挂载点。宿主机路径（QP_QLIB_PROVIDER_URI）只用于
# 挂载与数据门禁，绝不能注入生成代码——代码是在容器里执行的。
CONTAINER_QLIB_PROVIDER_URI = "/data/qlib"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="QP_",
        extra="ignore",
    )

    # --- LLM: 统一接口，默认 DeepSeek，其他供应商可切换 ---
    # provider: deepseek | openai | qwen | custom（均为 OpenAI 兼容 /chat/completions）
    llm_provider: str = "deepseek"
    # 默认模型 deepseek-flash（可用 QP_LLM_MODEL 覆盖，如 deepseek-chat / deepseek-reasoner）
    llm_model: str = "deepseek-flash"
    llm_small_model: str = "deepseek-flash"
    llm_large_model: str = "deepseek-flash"
    # apikey 通过环境变量 QP_LLM_API_KEY 预留；不填时自动降级为 MockProvider（离线可跑）
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com/v1"
    request_timeout: float = 120.0

    # --- Generation control ---
    spec_max_retries: int = 1  # Stage A: extra attempts after validation failure
    code_max_retries: int = 1  # Stage B: extra attempts after AST rejection
    repair_max_rounds: int = 2  # Stage C: max repair rounds after exec error

    # --- Paths ---
    prompts_dir: Path = PROJECT_ROOT / "prompts"

    # --- Storage ---
    # 默认 SQLite 单文件：零运维，前期够用；切 PostgreSQL 只改这一行，代码不动。
    #   默认：sqlite:///./.cache/quantpilot.db（相对路径按项目根解析）
    #   切库：postgresql+psycopg://quantpilot:secret@localhost:5432/quantpilot
    #   关闭：none（走内存仓储，重启即丢，仅用于测试/离线演示）
    database_url: str = "sqlite:///./.cache/quantpilot.db"
    db_echo: bool = False
    # 数据库不可达时是否禁止降级。true = 直接报错（生产建议），false = 降级内存并告警。
    db_strict: bool = False
    db_pool_size: int = 5
    db_pool_timeout: float = 3.0
    db_connect_timeout: int = 3
    import_max_bytes: int = 10 * 1024 * 1024  # CSV 上传上限

    # --- 策略观察期（Track）---
    # 同时观察上限。不是算力限制，是注意力限制：同时盯 20 个等于没盯。
    track_active_limit: int = 3

    # --- API server ---
    host: str = "0.0.0.0"
    port: int = 8000
    # CORS 不再默认 "*"（跨站凭证裸奔）。逗号分隔的精确来源白名单；
    # H5 本地预览与页面不同源，由 cors_allow_localhost 放行本机任意端口。
    # 生产部署请设 cors_allow_localhost=false 并只填自己的域名。
    cors_origins: str = "http://localhost:8000,http://127.0.0.1:8000"
    cors_allow_localhost: bool = True
    # 可选 Bearer Token 鉴权：默认关闭以保持离线 demo/测试可用。
    # 开启后除 health 探针外所有 /api/v1/* 都要求 Authorization: Bearer <token>。
    auth_enabled: bool = False
    auth_token: str = ""  # 仅通过 QP_AUTH_TOKEN 注入，绝不写入代码或文档
    sandbox_runner: str = "podman"  # podman | local | demo
    podman_bin: str = ""            # 可选：podman.exe 绝对路径（PATH 未刷新时）

    # --- qlib sandbox (Phase 0 reference) ---
    qlib_provider_uri: str = "/data/qlib"
    sandbox_image: str = "localhost/quantpilot/sandbox:0.1"
    qlib_region: str = "cn"

    # --- 数据持续完善（W0：先定义开关，具体消费在 W1-W11 接入）---
    # 快照 manifest 路径；留空时取 qlib_provider_uri/manifest.json。
    data_snapshot_path: str = ""
    # 数据新鲜度阈值（交易日）。基准是回测区间末日而非墙上时钟：固定历史
    # 回测只要数据覆盖到区间末日就够，不该因"落后今天 N 天"被误挡。
    # warn 只告警，block 会阻断回测。
    stale_days_warn: int = 1
    stale_days_block: int = 3
    # 执行前是否跑 qlib 数据门禁；仅调试时可关闭。
    qlib_preflight_enabled: bool = True
    # 是否把 DataFoundry 的 dataset_ref 解析进 Spec。
    dataset_resolver_enabled: bool = True
    # 回测口径版本：legacy 为旧行为，t1_open 为修正偷价后的口径。
    backtest_integrity_version: str = "legacy"
    # qlib 表达式/数据集缓存目录；留空使用进程内默认行为。
    qlib_cache_dir: str = ""
    # 版本化 qlib 数据目录保留份数。
    data_versions_keep: int = 5

    # --- 模型基准评测（把"先验绩效"换成实测绩效的唯一通道）---
    # 默认关闭：评测要真训练，属于按需运维动作，不该被随手触发。
    model_benchmark_enabled: bool = False
    # 评测数据集与区间：固定口径，否则不同时间的两次评测不可比。
    model_benchmark_dataset: str = "dataset://alpha158_cn"
    model_benchmark_universe: str = "csi300"
    model_benchmark_train: str = "2019-01-01,2022-12-31"
    model_benchmark_test: str = "2023-01-01,2024-12-31"
    # 单次评测的训练超时（秒）。深度模型冷启动慢，留足余量。
    model_benchmark_timeout_sec: int = 1800
    # 评测通过门槛（与 app/models/evaluation.py 的 PromotionRule 对齐）
    model_benchmark_min_ic: float = 0.01
    model_benchmark_min_ir: float = 0.25

    # --- 财报 / 基本面（P2-1）---
    # tushare | akshare | mock；mock 供离线测试。
    financial_source: str = "mock"
    tushare_token: str = ""  # 仅通过环境变量注入，绝不写入代码或文档
    fin_universes: str = "csi300,csi500"  # 首批回灌范围，逗号分隔


settings = Settings()
