"""数据库后端抽象层（默认 SQLite，可切换 PostgreSQL）。

业务代码只通过 ``get_database()`` 拿后端，**不要**在别处判断 URL 前缀或方言。
所有与具体数据库相关的差异都收敛在这里：

- URL 归一化：``postgres://`` / ``postgresql://`` → ``postgresql+psycopg://``；
  SQLite 相对路径 → 项目根下的绝对路径（并自动建目录）
- 连接参数与连接池策略（SQLite StaticPool / PG 连接池 + 预检 + 回收）
- SQLite PRAGMA（WAL、busy_timeout、foreign_keys）
- 可达性探测与降级（``QP_DB_STRICT=true`` 时不再静默降级）

切换数据库只是改一行配置，不改代码：

    QP_DATABASE_URL=sqlite:///./.cache/quantpilot.db        # 默认，单文件
    QP_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/quantpilot
    QP_DATABASE_URL=none                                    # 显式关闭（走内存仓储）
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import PROJECT_ROOT, settings

logger = logging.getLogger(__name__)

# 这些取值表示"不要 SQL 存储"，回落到内存仓储。
DISABLED_VALUES = {"", "none", "null", "off", "disabled", "memory", "in-memory", "inmemory"}


class DatabaseConfigError(RuntimeError):
    """QP_DATABASE_URL 无法解析，或使用了不支持的方言/驱动。"""


class DatabaseUnavailable(RuntimeError):
    """严格模式（QP_DB_STRICT=true）下数据库不可达。"""


class DatabaseDialect(str, Enum):
    SQLITE = "sqlite"
    POSTGRESQL = "postgresql"


@dataclass(frozen=True)
class DatabaseTarget:
    """归一化后的数据库连接目标（不可变，可安全缓存）。"""

    url: URL
    dialect: DatabaseDialect
    driver: str
    is_memory: bool = False
    sqlite_path: Path | None = None

    @property
    def is_sqlite(self) -> bool:
        return self.dialect is DatabaseDialect.SQLITE

    @property
    def is_postgres(self) -> bool:
        return self.dialect is DatabaseDialect.POSTGRESQL

    @property
    def safe_url(self) -> str:
        """可安全写日志/终端展示的 URL（密码已打码，SQLite 路径不转义）。"""
        if self.is_sqlite:
            return "sqlite://" if self.is_memory else f"sqlite:///{self.sqlite_path.as_posix()}"
        return self.url.render_as_string(hide_password=True)

    @property
    def location(self) -> str:
        if self.is_sqlite:
            return ":memory:" if self.is_memory else str(self.sqlite_path)
        host = self.url.host or "localhost"
        return f"{host}:{self.url.port or 5432}/{self.url.database or ''}"

    @property
    def persistent(self) -> bool:
        """重启后数据是否还在。内存 SQLite 与显式禁用都不算持久。"""
        return not (self.is_sqlite and self.is_memory)

    @classmethod
    def parse(cls, raw: str | None) -> DatabaseTarget | None:
        """解析配置值；返回 ``None`` 表示关闭 SQL 存储。"""
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise DatabaseConfigError(f"QP_DATABASE_URL 必须是字符串，收到 {type(raw).__name__}")

        value = raw.strip()
        if value.lower() in DISABLED_VALUES:
            return None

        # 兼容 Heroku 风格的 postgres://；requirements 里只有 psycopg3，没有 psycopg2。
        if value.startswith("postgres://"):
            value = "postgresql+psycopg://" + value[len("postgres://") :]
        elif value.startswith("postgresql://"):
            value = "postgresql+psycopg://" + value[len("postgresql://") :]

        try:
            url = make_url(value)
        except Exception as exc:  # sqlalchemy 抛 ArgumentError
            raise DatabaseConfigError(f"无法解析 QP_DATABASE_URL：{value[:48]}（{exc}）") from exc

        backend = url.get_backend_name()
        if backend == "sqlite":
            return cls._for_sqlite(url)
        if backend == "postgresql":
            return cls(url=url, dialect=DatabaseDialect.POSTGRESQL, driver=url.get_driver_name())
        raise DatabaseConfigError(
            f"不支持的数据库方言 {backend!r}；当前支持 sqlite 与 postgresql+psycopg。"
        )

    @classmethod
    def _for_sqlite(cls, url: URL) -> DatabaseTarget:
        database = url.database
        if not database or database == ":memory:":
            return cls(
                url=url.set(database=":memory:"),
                dialect=DatabaseDialect.SQLITE,
                driver=url.get_driver_name(),
                is_memory=True,
            )
        path = Path(database)
        if not path.is_absolute():
            path = (PROJECT_ROOT / path).resolve()
        # 首次启动时 .cache/ 可能还不存在；连库前先建目录，报错信息才不会误导。
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(
            url=url.set(database=str(path)),
            dialect=DatabaseDialect.SQLITE,
            driver=url.get_driver_name(),
            sqlite_path=path,
        )


def engine_options(
    target: DatabaseTarget,
    *,
    echo: bool = False,
    pool_size: int = 5,
    pool_timeout: float = 3.0,
    connect_timeout: int = 3,
) -> dict[str, Any]:
    """把方言差异翻译成 ``create_engine`` 参数。"""
    if target.is_sqlite:
        # check_same_thread=False：uvicorn 在线程池里跑同步接口，连接会跨线程复用。
        # timeout：sqlite3 的 busy 等待（秒），避免写锁竞争时立刻抛 database is locked。
        options: dict[str, Any] = {
            "echo": echo,
            "future": True,
            "connect_args": {"check_same_thread": False, "timeout": 30.0},
        }
        if target.is_memory:
            # 内存库必须共享同一条连接，否则每个连接看到的是不同的空库。
            options["poolclass"] = StaticPool
        else:
            options.update(
                pool_size=max(1, pool_size),
                max_overflow=max(1, pool_size),
                pool_timeout=pool_timeout,
                pool_pre_ping=True,
            )
        return options

    # PostgreSQL：连不上时不能让整个 API 挂死（3 秒连接超时 + 3 秒取连接超时）。
    return {
        "echo": echo,
        "future": True,
        "pool_pre_ping": True,
        "pool_size": max(1, pool_size),
        "max_overflow": max(1, pool_size),
        "pool_timeout": pool_timeout,
        "pool_recycle": 1800,
        "connect_args": {
            "connect_timeout": connect_timeout,
            "application_name": "quantpilot",
        },
    }


def _install_sqlite_pragmas(engine: Engine, target: DatabaseTarget) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            if not target.is_memory:
                # WAL：读写不互相阻塞；NORMAL：耐久性与吞吐的折中。
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


def create_engine_for(target: DatabaseTarget, **overrides: Any) -> Engine:
    """按目标创建引擎；``overrides`` 透传给 ``engine_options``。"""
    options = engine_options(target, **overrides)
    engine = create_engine(target.url, **options)
    if target.is_sqlite:
        _install_sqlite_pragmas(engine, target)
    return engine


class DatabaseBackend:
    """一个已配置好的数据库后端：引擎、会话工厂、可达性与 schema。

    应用只依赖这个对象，不关心底层是 SQLite 还是 PostgreSQL。
    """

    def __init__(self, target: DatabaseTarget, *, echo: bool = False):
        self.target = target
        self.engine = create_engine_for(
            target,
            echo=echo,
            pool_size=settings.db_pool_size,
            pool_timeout=settings.db_pool_timeout,
            connect_timeout=settings.db_connect_timeout,
        )
        self.session_factory: sessionmaker[Session] = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False, future=True
        )
        self._lock = threading.Lock()
        self._available: bool | None = None
        self._failure = ""
        self._schema_version: int | None = None

    # ---- 可达性 ---------------------------------------------------------
    @property
    def failure(self) -> str:
        return self._failure

    def probe(self) -> tuple[bool, str]:
        """真实执行一次 ``SELECT 1``；不抛异常，返回 (是否可用, 失败原因)。"""
        try:
            with self.engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1")
            return True, "ok"
        except Exception as exc:  # noqa: BLE001 - 要把任何驱动异常转成可读状态
            return False, f"{type(exc).__name__}: {str(exc)[:240]}"

    def is_available(self) -> bool:
        """探测结果按后端缓存：运行中把库拉起来需要重启服务（有意的显式动作）。"""
        if self._available is not None:
            return self._available
        with self._lock:
            if self._available is None:
                ok, detail = self.probe()
                self._available = ok
                if not ok:
                    self._failure = detail
        return bool(self._available)

    # ---- schema ---------------------------------------------------------
    def ensure_schema(self) -> int:
        from app.db.schema import ensure_schema

        if self._schema_version is None:
            self._schema_version = ensure_schema(self.engine)
        return self._schema_version

    # ---- 会话 -----------------------------------------------------------
    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self.session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ---- 运维信息 -------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        return {
            "dialect": self.target.dialect.value,
            "driver": self.target.driver,
            "url": self.target.safe_url,
            "location": self.target.location,
            "persistent": self.target.persistent,
            "pool": type(self.engine.pool).__name__,
        }

    def status(self) -> dict[str, Any]:
        from app.db.schema import schema_version

        available = self.is_available()
        info = self.describe()
        info.update(
            {
                "available": available,
                "error": "" if available else self._failure,
                "schema_version": schema_version(self.engine) if available else None,
            }
        )
        return info

    def close(self) -> None:
        self.engine.dispose()


# ---------------------------------------------------------------------------
# 全局单例
# ---------------------------------------------------------------------------

_database: DatabaseBackend | None = None
_database_ready = False
_database_lock = threading.Lock()
_warned: set[str] = set()


def build_database(url: str | None, *, echo: bool | None = None) -> DatabaseBackend | None:
    """按 URL 构建后端；返回 ``None`` 表示该配置不使用 SQL 存储。"""
    target = DatabaseTarget.parse(url)
    if target is None:
        return None
    return DatabaseBackend(target, echo=settings.db_echo if echo is None else echo)


def get_database() -> DatabaseBackend | None:
    """进程级单例。返回 ``None`` 表示当前配置走内存仓储。"""
    global _database, _database_ready
    if not _database_ready:
        with _database_lock:
            if not _database_ready:
                _database = build_database(settings.database_url)
                _database_ready = True
    return _database


def set_database(backend: DatabaseBackend | None) -> None:
    """替换单例（测试与 ``configure_database`` 使用）。"""
    global _database, _database_ready
    with _database_lock:
        _database = backend
        _database_ready = True
        _warned.clear()


def reset_database_state() -> None:
    """释放引擎并清空单例；下一次 ``get_database()`` 重新按配置构建。"""
    global _database, _database_ready
    with _database_lock:
        if _database is not None:
            _database.close()
        _database = None
        _database_ready = False
        _warned.clear()


def database_available() -> bool:
    """SQL 存储是否可用。不可达时默认降级为内存，``QP_DB_STRICT=true`` 则直接报错。"""
    backend = get_database()
    if backend is None:
        return False
    if backend.is_available():
        return True
    if settings.db_strict:
        raise DatabaseUnavailable(
            f"数据库不可达（{backend.target.safe_url}）：{backend.failure}。"
            "已启用 QP_DB_STRICT，拒绝降级到内存仓储。"
        )
    if backend.target.safe_url not in _warned:
        _warned.add(backend.target.safe_url)
        logger.warning(
            "数据库不可达（%s：%s），已降级为内存仓储，重启后数据会丢失。",
            backend.target.safe_url,
            backend.failure,
        )
    return False
