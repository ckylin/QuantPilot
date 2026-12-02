# 数据库层抽象与 PostgreSQL 对接

> 最后更新：2026-12-02 ｜ 对应代码：`quantpilot-server/app/db/*` ｜ 默认后端：SQLite

这份文档回答两件事：**数据库层是怎么抽象的**（业务代码为什么不感知方言），以及**怎么从
SQLite 切到 PostgreSQL**（含存量数据迁移、验收与回滚）。

---

## 0. 结论先行

- 业务代码只认 `get_database()` / `session_scope()`，**不判断数据库类型、不读连接串**。
- 默认 SQLite 单文件（零运维）；切 PostgreSQL **只改 `QP_DATABASE_URL` 一行**，模型与业务代码不动。
- 结构变更不做自动迁移：`SCHEMA_VERSION` 必须递增，版本不匹配直接报错，避免静默改表毁数据。
  唯一例外是**纯新增表**：登记到 `schema.ADDITIVE_MIGRATIONS` 后启动会自动补齐（`create_all` 幂等），
  加列/改类型/删表仍然必须人工迁移。当前 `SCHEMA_VERSION=2`（v1→v2 新增 `qp_model_benchmarks`）。

---

## 1. 抽象边界

### 1.1 分层

| 模块 | 职责 | 什么时候需要改 |
|---|---|---|
| `app/db/backend.py` | **唯一方言层**：URL 归一化、方言识别、引擎/连接池、SQLite PRAGMA、可达性探测、降级策略 | 加新数据库（如 MySQL）、调连接参数 |
| `app/db/schema.py` | 建表、`qp_schema_meta` 版本戳、版本校验 | 每次表结构变更 |
| `app/db/models.py` | 模型定义；`json_type()` 在 PG 上自动用 `JSONB` | 加表/加字段 |
| `app/db/session.py` | 兼容门面（`configure_database` / `session_scope` / `init_db`） | 基本不动 |
| `app/db/factories.py` | 按后端装配仓储：可用走 SQL，不可用降级内存 | 加新仓储时 |
| `app/db/repositories.py`、`catalog.py` | 纯 SQLAlchemy 读写，无方言分支 | 加查询时 |

调用链：

```
API / 任务编排 / 观察期服务
        │  只用下面两个入口
        ▼
get_database() ──────────────► DatabaseBackend
        │                        ├─ engine        （方言 / 连接池 / 超时）
        │                        ├─ session_factory
        │                        └─ ensure_schema()（建表 + 版本校验）
        ▼
repositories / catalog         （纯 SQLAlchemy，不出现 if sqlite/postgres）
```

### 1.2 代码契约（改代码时的硬约束）

| 允许 | 禁止 |
|---|---|
| `session_scope()`、`DatabaseBackend.session()` | 在业务层 `create_engine()` 或直连驱动 |
| ORM / Core 表达式（`select`、`insert`） | 写 `ON CONFLICT`、`RETURNING`、`->>` 等方言专属语法 |
| `json_type()` 声明 JSON 列 | `mapped_column(JSONB)` 直接绑死 PG |
| 读 `settings.database_url`（仅限 backend/CLI） | 在仓储、服务、API 层判断 URL 前缀 |
| `backend.describe()` / `status()` 做展示 | 把密码、完整连接串写日志或返回给前端 |

需要方言特性时，做法是**在 backend 里加分支**，而不是在业务层散落 `if is_postgres`。

### 1.3 同一套模型如何兼容两种库

- **JSON**：`json_type()` = `JSON().with_variant(JSONB(), "postgresql")`。
  SQLite 存 TEXT，PG 用 JSONB（可建 GIN 索引、按键去重），代码侧拿到的都是 `dict/list`。
- **主键**：业务主键全为字符串（`asset_id`、`task_id`、`track_id` 等），不依赖自增；
  唯一自增列是 `qp_lineage_edges.id`（血缘边，只追加）。
- **时间**：统一 `DateTime`（**naive**，本地时间 `datetime.now()`），PG 上落在
  `timestamp without time zone`。跨时区部署前需统一改为 UTC（见 §7）。
- **约束命名**：`Base.metadata` 配了 naming convention，索引/主键名跨库一致，便于以后接 alembic。
- **二进制**：CSV 原文用 `LargeBinary`，SQLite → BLOB，PG → BYTEA，SQLAlchemy 自动转换。

---

## 2. 配置项

| 变量 | 默认值 | 说明 |
|---|---|---|
| `QP_DATABASE_URL` | `sqlite:///./.cache/quantpilot.db` | 存储地址；`none` / 空 = 关闭 SQL，走内存仓储 |
| `QP_DB_STRICT` | `false` | `true`：库不可达直接报错（请求返回 503）；`false`：降级内存并告警一次 |
| `QP_DB_ECHO` | `false` | 打印 SQL（调试用，生产会刷屏） |
| `QP_DB_POOL_SIZE` | `5` | 连接池大小；`max_overflow` 取同值 |
| `QP_DB_POOL_TIMEOUT` | `3` | 取连接超时（秒） |
| `QP_DB_CONNECT_TIMEOUT` | `3` | 建立连接超时（秒），只对 PG 生效 |

支持的 URL 形式：

```env
sqlite:///./.cache/quantpilot.db                 # 相对路径按 quantpilot-server/ 解析
sqlite:///:memory:                               # 内存库（测试）
postgresql+psycopg://user:pass@host:5432/db       # 推荐写法
postgresql://user:pass@host:5432/db               # 自动改写成 +psycopg
postgres://user:pass@host:5432/db                 # Heroku 风格，同样自动改写
none                                              # 关闭 SQL（也可写空字符串）
```

驱动只装了 **psycopg3**（`psycopg[binary]>=3.1`），不要写成 `+psycopg2`。

---

## 3. 默认 SQLite 的行为

- 首次启动自动创建 `.cache/` 与库文件，并灌入 29 个预置资产（20 因子 + 2 数据集 + 4 数据源 + 3 股票池）。
- 已开启 `journal_mode=WAL`、`busy_timeout=30s`、`foreign_keys=ON`、`synchronous=NORMAL`；
  文件库用 `QueuePool`，内存库用 `StaticPool`（保证共享同一连接）。
- 备份 = 复制文件：停服务后拷 `.cache/quantpilot.db`（运行中拷贝需连同 `-wal` / `-shm`，
  或用 `sqlite3 .cache/quantpilot.db ".backup backup.db"`）。
- **建议单 worker**（`uvicorn` 默认）。SQLite 是单写者，多进程并发写会锁等待/超时。

什么时候该切 PostgreSQL：多实例部署、多写者、需要在线备份/时间点恢复、数据量到 GB 级、
需要按 JSON 字段做索引查询。

---

## 4. PostgreSQL 对接步骤

> **这 7 步已封装成脚本，不必手工敲。** `scripts/pg_setup.sh` 就是本节的执行器：
>
> ```bash
> cd quantpilot-server
> ./scripts/pg_setup.sh                       # Step 0-4：检查 → 起库 → 写配置 → 建表 → 验证
> ./scripts/pg_setup.sh --migrate             # 追加 Step 5：迁移 SQLite 存量数据
> ./scripts/pg_setup.sh --migrate --truncate  # 同上，目标库已有数据时覆盖（需二次确认）
> ./scripts/pg_setup.sh --regress             # 追加 Step 6：全量测试 + 端到端验收
> ./scripts/pg_setup.sh --rollback            # Step 7：切回 SQLite
> ./scripts/pg_setup.sh --only 3 --only 4     # 只跑指定步骤（0-7，可重复）
> ./scripts/pg_setup.sh --url "postgresql+psycopg://u:p@host:5432/qp"   # 用已有 PG，跳过起库
> ./scripts/pg_setup.sh --dry-run             # 只打印计划，不改文件、不启服务
> ```
>
> - 配置以 `.env` 为唯一真相；脚本执行 Python 前会清掉 shell 里残留的 `QP_DATABASE_*`，
>   避免环境变量悄悄盖过文件。每次改配置前自动备份为 `.env.<时间戳>.bak`。
> - Step 4 不只打印 status，还会硬断言「方言 = postgresql、可达、schema v1、表数 ≥ 13」，
>   并在随机端口起一次真实 uvicorn 校验 `/api/v1/health` 的 `database.backend`。
> - Step 6 发现沙箱不可用时自动降级 demo，并**明确标注这不构成真实回测验收**。
> - 下文的命令块是脚本内部的等价动作，手工执行与脚本执行结果一致。

### Step 0 · 前置检查

```bash
cd quantpilot-server
python -c "import psycopg; print(psycopg.__version__)"   # 需要 >= 3.1
podman machine list                                       # Windows 上 machine 必须是 Running
```

> Windows 上 `podman` 依赖 WSL 虚拟机。machine 没启动时所有命令都会报 **退出码 125**
> （连不上 socket），先在**自己的终端**执行 `podman machine start`。

### Step 1 · 起库

```bash
./scripts/pg.sh up        # 幂等：已有容器只 start
./scripts/pg.sh status    # 容器 / 端口 / 表数量
./scripts/pg.sh psql      # 交互终端（可选）
```

默认参数（均可用同名环境变量覆盖）：端口 `QP_PG_PORT=5432`、用户 `quantpilot`、
密码 `quantpilot_dev`、库名 `quantpilot`、数据卷 `quantpilot-pgdata`、镜像 `postgres:16-alpine`。

设计取舍：用命名卷而非绑定 Windows 目录（PG 初始化要 `chmod 700`，virtiofs 不认 POSIX 权限）；
locale 固定 `C` / `UTF8`，避免跨机器排序行为漂移。

### Step 2 · 改配置（唯一需要动的代码外配置）

```env
# quantpilot-server/.env
QP_DATABASE_URL=postgresql+psycopg://quantpilot:quantpilot_dev@127.0.0.1:5432/quantpilot
QP_DB_STRICT=true
```

`QP_DB_STRICT=true` 是生产建议：库挂了让请求明确失败（HTTP 503），而不是悄悄写进内存、
重启后数据消失。开发期想"库挂了也能点开页面"就保持 `false`。

### Step 3 · 建表

```bash
python -m app.db.cli init-db --seed
```

输出会打印生效地址与 schema 版本。**这一步只建缺失的表，不搬数据。**
新建空库会自动建 14 张表并写入 `qp_schema_meta` 版本戳。

### Step 4 · 验证连接与结构

```bash
python -m app.db.cli status
```

期望输出：

```
方言    : postgresql（驱动 psycopg）
地址    : postgresql+psycopg://quantpilot:***@127.0.0.1:5432/quantpilot
持久化  : 是
连接池  : QueuePool
可达    : 是
schema  : v1（代码要求 v1）
表数量  : 13
```

再验一次 HTTP：

```bash
uvicorn app.api.app:app --port 8000
curl -s http://127.0.0.1:8000/api/v1/health
# {"status":"ok","version":"0.1.0","database":{"backend":"postgresql","persistent":true,"available":true}}
```

### Step 5 · 存量数据迁移（从 SQLite 迁过来才需要）

见 §5。空库直接跳过。

### Step 6 · 回归验收

```bash
python -m pytest tests/ -q                     # 239 个用例
python scripts/acceptance_e2e.py --allow-demo  # 21 项链路（冒烟）
```

生产验收请用严格模式（不带 `--allow-demo`），它会拒绝任何模拟结果。

### Step 7 · 回滚

改回 SQLite 一行即可，PG 数据卷保留，随时可再切回来：

```env
QP_DATABASE_URL=sqlite:///./.cache/quantpilot.db
```

回滚前若在 PG 上产生了新数据，需要反向导一次（同样的复制逻辑，源/目标对调）。

---

## 5. 存量数据迁移（SQLite → PostgreSQL）

原则：**先停写，再复制，最后核对行数**。`init-db` 只建表，两个库之间不共享任何状态。

### 5.1 停服务并留底

```bash
# 停掉 uvicorn；SQLite 侧留一份冷备
sqlite3 .cache/quantpilot.db ".backup .cache/quantpilot-backup.db"
# 没装 sqlite3 命令行工具时，停服务后直接复制 .cache/quantpilot.db 亦可
```

### 5.2 逐表复制（已实现为 `scripts/pg_migrate.py`）

脚本比下面的示例多做三件事：目标非空时**默认拒绝**（防主键冲突）、复制后**自动修 PG 序列**、
结束前**逐表核对行数**（不一致退出码 3）。等价调用：

```bash
python scripts/pg_migrate.py --source .cache/quantpilot.db \
    --target "postgresql+psycopg://user:pass@host:5432/quantpilot"
python scripts/pg_migrate.py --target ... --verify-only   # 只核对
python scripts/pg_migrate.py --target ... --dry-run       # 只看计划
```

下面是手工版本，逻辑一致：

```python
"""SQLite → PostgreSQL 逐表复制。用法：
    python migrate_copy.py "postgresql+psycopg://user:pass@host:5432/quantpilot"
建议在服务停止时执行；重复执行前先清空目标库业务表，否则主键冲突。
"""
import sys
from sqlalchemy import create_engine, insert, select
from app.db.models import Base
from app.db.schema import ensure_schema
import app.tracking.models  # noqa: F401  注册 Track 表（否则漏 6 张）

SRC = "sqlite:///./.cache/quantpilot.db"
DST = sys.argv[1]
SKIP = {"qp_schema_meta"}  # 目标库自己的版本戳，不能被源库覆盖

src, dst = create_engine(SRC), create_engine(DST)
ensure_schema(dst)                      # 幂等：缺表就建，版本已由 init-db 写过

with src.connect() as s, dst.begin() as d:
    for table in Base.metadata.sorted_tables:     # sorted_tables 保证依赖顺序
        if table.name in SKIP:
            continue
        copied = 0
        for chunk in s.execute(select(table)).partitions(500):  # 分批，避免大表撑爆内存
            rows = [dict(r._mapping) for r in chunk]
            if rows:
                d.execute(insert(table), rows)
                copied += len(rows)
        print(f"{table.name:24s} {copied}")
```

要点：

- **必须跳过 `qp_schema_meta`**：目标库建表时已写入版本戳，复制会导致主键冲突。
- 用 `Base.metadata.sorted_tables` 而不是手写表名，新增表不会漏。
- `JSON` / `LargeBinary` 由 SQLAlchemy 按目标方言转换，`dict` 进 PG 仍是 `dict`（JSONB），
  不需要手工序列化。

### 5.3 修复自增序列（PG 必做）

`qp_lineage_edges.id` 是唯一自增列。显式插入 ID 不会推进 PG 的序列，不修就会在下次插入时撞主键。
`pg_migrate.py` 会自动扫描所有整数单列主键并修复，逻辑是：**空表** `setval(seq, 1, false)`，
**非空表** `setval(seq, MAX(id))`（`is_called=true`，下一个值即 `MAX+1`）。手工等价写法：

```sql
SELECT setval(
  pg_get_serial_sequence('qp_lineage_edges', 'id'),
  COALESCE((SELECT MAX(id) FROM qp_lineage_edges), 1)
);
```

### 5.4 核对行数

```python
from sqlalchemy import create_engine, func, select
from app.db.models import Base
import app.tracking.models  # noqa: F401

src = create_engine("sqlite:///./.cache/quantpilot.db")
dst = create_engine("postgresql+psycopg://user:pass@host:5432/quantpilot")
with src.connect() as s, dst.connect() as d:
    for t in Base.metadata.sorted_tables:
        if t.name == "qp_schema_meta":
            continue
        a = s.execute(select(func.count()).select_from(t)).scalar()
        b = d.execute(select(func.count()).select_from(t)).scalar()
        print(("OK " if a == b else "BAD"), f"{t.name:24s}", a, b)
```

全部 `OK` 后再启动服务。

---

## 6. 表清单（13 张）

| 分组 | 表 | 内容 |
|---|---|---|
| 数据工坊 | `qp_assets` | 资产（数据源/股票池/因子/数据集），payload 为 JSON |
| | `qp_quality_reports` | 每个资产的最新质量报告 |
| | `qp_lineage_edges` | 血缘边（唯一自增主键表） |
| | `qp_import_batches` | CSV 导入批次与审核流水（含原始/归一化字节） |
| | `qp_tasks` | 任务状态（重启不丢） |
| | `qp_strategy_results` | 回测结果，绑定 `data_snapshot_id` + 口径版本 |
| 观察期 | `qp_tracks` | 观察实例（热状态在行内 JSON） |
| | `qp_track_signals` | 每日信号（只追加） |
| | `qp_track_positions` | 每日持仓快照 |
| | `qp_track_navs` | 每日净值 |
| | `qp_track_events` | 时间轴事件（journal 数据源） |
| | `qp_track_checkpoints` | 断点，用于重放/续跑 |
| 模型评测 | `qp_model_benchmarks` | 模型基准评测的实测记录（append-only，带数据集/参数/快照 id） |
| 元数据 | `qp_schema_meta` | schema 版本戳（单行 `id=1`） |

---

## 7. 方言差异与已知坑

| 主题 | SQLite | PostgreSQL | 本项目处理 |
|---|---|---|---|
| JSON 列 | TEXT | JSONB | `json_type()` 自动切换；查询仍走应用层过滤 |
| 自增主键 | `INTEGER PRIMARY KEY` | `SERIAL` / identity | 业务表不用自增；迁移后需 `setval`（§5.3） |
| 时间类型 | TEXT 存 ISO 串 | `timestamp`（naive） | 统一 `datetime.now()`，跨时区部署前改 UTC |
| 大小写 | 标识符不敏感 | 未加引号会折叠为小写 | 表/列全小写 + 下划线，无冲突 |
| 二进制 | BLOB | BYTEA | `LargeBinary`，驱动自动转换 |
| 并发写 | 单写者，写锁 | MVCC，多写者 | SQLite 建议单 worker；PG 可多 worker |
| DDL | 弱约束、`ALTER` 能力有限 | 强约束、事务性 DDL | 结构变更必须递增 `SCHEMA_VERSION` 并提供迁移 |
| 连接超时 | 本地文件，无网络 | 网络抖动会挂住 | 3s 连接/取连接超时 + `pool_pre_ping` |

**版本不匹配的两种报错**（都是故意的）：

- 库里版本 **低于** 代码：`数据库 schema 版本 1 低于代码要求的 2` → 需要执行迁移。
- 库里版本 **高于** 代码：`高于代码支持的 1` → 用旧代码连新库，必须升级代码，不能降级库。

---

## 8. 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| `podman` 退出码 125 | machine 未启动 | `podman machine start`（本机终端执行） |
| `dialect "postgresql" is not supported` / `No module named 'psycopg'` | 连接串写成了 `+psycopg2`，或未装驱动 | 用 `postgresql+psycopg://`；`pip install "psycopg[binary]>=3.1"` |
| `connection timeout expired` | 库没起、端口不对、防火墙 | `pg_isready -h 127.0.0.1 -p 5432`；核对 `QP_DB_CONNECT_TIMEOUT` |
| `password authentication failed` | 用户/密码/库名不符 | 与 `scripts/pg.sh` 的 `QP_PG_*` 对齐 |
| 请求返回 **503** 且提示"数据库不可达" | `QP_DB_STRICT=true` 且库不可达 | 起库后**重启服务**（可达性结果按进程缓存） |
| 接口"正常"但重启后数据没了 | `QP_DB_STRICT=false` 静默降级到内存 | 看启动日志告警；生产置 `true` |
| `UNIQUE constraint failed: qp_schema_meta.id` | 迁移时复制了版本戳表 | 复制脚本跳过 `qp_schema_meta`（§5.2） |
| 迁移后插入血缘报主键冲突 | PG 序列没推进 | 执行 §5.3 的 `setval` |
| `SchemaVersionError` | 库结构版本与代码不一致 | 按提示升级代码或执行迁移；先备份 |
| SQLite 报 `database is locked` | 多 worker 并发写 | 单 worker 运行，或切 PostgreSQL |

---

## 9. 验收清单

- [ ] `python -m app.db.cli status`：方言 `postgresql`、可达 `是`、schema 版本一致、表数 13
- [ ] `/api/v1/health` 返回 `database.backend=postgresql`、`available=true`
- [ ] `pytest tests/ -q` 全绿
- [ ] `acceptance_e2e.py --allow-demo` 无 FAIL（GAP 项单独记录）
- [ ] 严格模式验收（不带 `--allow-demo`）跑通一条真实回测
- [ ] 重启服务后策略/任务/观察期数据仍在
- [ ] 迁移场景：13 张表行数与源库一致，`qp_lineage_edges` 序列已修
- [ ] `QP_DB_STRICT=true` 已生效（故意停库，确认返回 503 而不是静默降级）
- [ ] `pg_dump` 定时备份已配置

---

## 10. 后续演进

1. **接 alembic**：`ensure_schema` 是唯一插入点，替换为 `command.upgrade("head")` 即可，
   业务代码与 CLI 无感；`Base.metadata` 的命名约定已为此准备。
2. **凭证管理**：`.env` 只用于本地；生产用容器 secret / K8s Secret 注入 `QP_DATABASE_URL`。
3. **连接池估算**：PG 连接总数 ≈ `worker 数 × (pool_size + max_overflow)`，不要超过
   `max_connections` 的 80%。
4. **备份**：`pg_dump -Fc` + 定期恢复演练；SQLite 阶段用文件冷备。
5. **读写分离**：查询密集时可加只读副本，在 backend 里提供 `read_engine`，业务层仍不感知。
6. **可观测**：把 `backend.status()` 接到指标（连接数、探测失败次数、慢查询）。
