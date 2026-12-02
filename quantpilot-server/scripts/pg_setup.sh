#!/usr/bin/env bash
# QuantPilot · PostgreSQL 对接执行器
# 对应 docs/database-abstraction.md §4 的 Step 0-7，逐步可单独执行。
#
# 用法：
#   ./scripts/pg_setup.sh                      Step 0-4：检查 → 起库 → 写配置 → 建表 → 验证
#   ./scripts/pg_setup.sh --migrate            追加 Step 5：迁移 SQLite 存量数据
#   ./scripts/pg_setup.sh --migrate --truncate 同上，目标库已有数据时覆盖
#   ./scripts/pg_setup.sh --regress            追加 Step 6：全量测试 + 端到端验收
#   ./scripts/pg_setup.sh --rollback           Step 7：切回 SQLite
#   ./scripts/pg_setup.sh --only 3 --only 4    只跑指定步骤
#   ./scripts/pg_setup.sh --url "postgresql+psycopg://u:p@host:5432/qp"   用已有 PG，跳过起库
#   ./scripts/pg_setup.sh --dry-run            只打印计划
#
# 约定：.env 是唯一的配置真相。运行 python 子进程时会先清掉外部 QP_DATABASE_URL 等
# 环境变量，避免 shell 里的残留值盖过 .env。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$SERVER_DIR" || exit 1

PY="${QP_PYTHON:-python}"
ENV_FILE="$SERVER_DIR/.env"
# 相对路径：脚本已 cd 到 SERVER_DIR；也不能用 MSYS 的 /c/... 形式，
# Windows 上的 Python 把它当相对路径 \c\... 解析，会判定文件不存在。
SQLITE_DB=".cache/quantpilot.db"
DEFAULT_SQLITE_URL="sqlite:///./.cache/quantpilot.db"

PG_PORT="${QP_PG_PORT:-5432}"
PG_USER="${QP_PG_USER:-quantpilot}"
PG_PASS="${QP_PG_PASSWORD:-quantpilot_dev}"
PG_DB="${QP_PG_DB:-quantpilot}"

EXTERNAL_URL=""
STRICT="true"
DO_MIGRATE=0
DO_TRUNCATE=0
DO_REGRESS=0
DO_ROLLBACK=0
DRY_RUN=0
ONLY=""
CONFIG_WRITTEN=0

info() { printf '\033[36m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m  ok\033[0m %s\n' "$*"; }
warn() { printf '\033[33m  !!\033[0m %s\n' "$*"; }
die()  { printf '\033[31m error\033[0m %s\n' "$*" >&2; exit 1; }
note() { printf '\033[90m  --\033[0m %s\n' "$*"; }

usage() { sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
    case "$1" in
        --url)        EXTERNAL_URL="${2:-}"; [ -n "$EXTERNAL_URL" ] || die "--url 需要连接串"; shift 2 ;;
        --env-file)   ENV_FILE="${2:-}"; shift 2 ;;
        --sqlite)     SQLITE_DB="${2:-}"; shift 2 ;;
        --port)       PG_PORT="${2:-}"; shift 2 ;;
        --strict)     STRICT="${2:-true}"; shift 2 ;;
        --migrate)    DO_MIGRATE=1; shift ;;
        --truncate)   DO_MIGRATE=1; DO_TRUNCATE=1; shift ;;
        --regress)    DO_REGRESS=1; shift ;;
        --rollback)   DO_ROLLBACK=1; shift ;;
        --only)       ONLY="$ONLY ${2:-}"; shift 2 ;;
        --dry-run)    DRY_RUN=1; shift ;;
        -h|--help)    usage; exit 0 ;;
        *)            die "未知参数：$1（--help 看用法）" ;;
    esac
done

# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
DSN=""

build_dsn() {
    [ -n "$EXTERNAL_URL" ] && { printf '%s' "$EXTERNAL_URL"; return; }
    "$PY" - "$PG_USER" "$PG_PASS" "$PG_PORT" "$PG_DB" <<'PY'
import sys
from urllib.parse import quote
user, password, port, db = sys.argv[1:5]
print(f"postgresql+psycopg://{quote(user, safe='')}:{quote(password, safe='')}"
      f"@127.0.0.1:{port}/{quote(db, safe='')}")
PY
}

# MSYS 路径（/c/Users/...）转成 Windows 路径给 Python 用
py_path() {
    if command -v cygpath >/dev/null 2>&1; then
        cygpath -w "$1" 2>/dev/null || printf '%s' "$1"
    else
        printf '%s' "$1"
    fi
}

# 清掉可能盖过 .env 的环境变量，让 .env 成为唯一真相
run_clean() {
    ( unset QP_DATABASE_URL QP_DB_STRICT QP_DB_ECHO QP_DB_POOL_SIZE \
            QP_DB_POOL_TIMEOUT QP_DB_CONNECT_TIMEOUT
      "$@" )
}

write_env_values() {  # 参数形如 KEY=value；一次备份、一次写入
    "$PY" - "$ENV_FILE" "$@" <<'PY'
import datetime, pathlib, re, shutil, sys

path = pathlib.Path(sys.argv[1])
pairs = [arg.split("=", 1) for arg in sys.argv[2:]]
if not path.exists():
    sys.exit(f"配置文件不存在：{path}（先 cp .env.example .env）")

raw = path.read_bytes().decode("utf-8-sig")
nl = "\r\n" if "\r\n" in raw else "\n"
lines = raw.splitlines()
changed = []

for key, value in pairs:
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    for i, line in enumerate(lines):
        if pattern.match(line):
            if line.split("=", 1)[1].strip() != value:
                lines[i] = f"{key}={value}"
                changed.append(key)
            break
    else:
        lines.append(f"{key}={value}")
        changed.append(key)

if not changed:
    print("unchanged " + ", ".join(k for k, _ in pairs))
    sys.exit(0)

backup = path.with_name(
    path.name + "." + datetime.datetime.now().strftime("%Y%m%d-%H%M%S%f") + ".bak"
)
shutil.copy2(path, backup)
path.write_bytes((nl.join(lines) + nl).encode("utf-8"))
print(f"updated {', '.join(changed)} (backup: {backup.name})")
PY
}

# ---------------------------------------------------------------------------
# Step 0 · 前置检查
# ---------------------------------------------------------------------------
step0_preflight() {
    info "Step 0 · 前置检查"
    command -v "$PY" >/dev/null 2>&1 || die "找不到 $PY，用 QP_PYTHON 指定解释器"
    ok "$("$PY" --version 2>&1)"

    if [ "$DRY_RUN" = "1" ]; then note "[dry-run] 将检查 psycopg >= 3.1 与 podman 状态"; return 0; fi

    "$PY" - <<'PY' || exit 1
import re, sys
try:
    import psycopg
except ImportError:
    sys.exit("缺少 psycopg（psycopg3）：pip install 'psycopg[binary]>=3.1'")
m = re.match(r"(\d+)\.(\d+)", psycopg.__version__)
if not m or (int(m.group(1)), int(m.group(2))) < (3, 1):
    sys.exit(f"psycopg 版本过低：{psycopg.__version__}，需要 >= 3.1")
print(f"  ok psycopg {psycopg.__version__}")
PY

    [ -f "$ENV_FILE" ] || die "缺少 $ENV_FILE（先 cp .env.example .env）"
    ok "配置文件 $ENV_FILE"

    if [ -n "$EXTERNAL_URL" ]; then
        ok "使用外部数据库，跳过 podman 检查"
        return 0
    fi
    if command -v podman >/dev/null 2>&1; then
        if podman info >/dev/null 2>&1; then
            ok "podman 可用（$(podman --version 2>/dev/null)）"
        else
            warn "podman 装了但容器引擎没在跑。Windows 上先在自己的终端执行：podman machine start"
        fi
    else
        warn "未找到 podman。若用外部数据库，加 --url；否则先装 podman"
    fi
}

# ---------------------------------------------------------------------------
# Step 1 · 起库
# ---------------------------------------------------------------------------
step1_start_db() {
    info "Step 1 · 起库"
    if [ -n "$EXTERNAL_URL" ]; then
        note "已指定 --url，跳过本地起库"
        return 0
    fi
    if [ "$DRY_RUN" = "1" ]; then note "[dry-run] 将执行：QP_PG_PORT=$PG_PORT ./scripts/pg.sh up"; return 0; fi

    QP_PG_PORT="$PG_PORT" bash "$SCRIPT_DIR/pg.sh" up || die "起库失败。Windows 上先 podman machine start，再重跑本脚本"
}

# ---------------------------------------------------------------------------
# Step 2 · 写配置
# ---------------------------------------------------------------------------
step2_write_env() {
    info "Step 2 · 写配置（$ENV_FILE）"
    DSN="$(build_dsn)" || die "构造连接串失败"
    [ -n "$DSN" ] || die "连接串为空"
    if [ "$DRY_RUN" = "1" ]; then
        note "[dry-run] QP_DATABASE_URL=$DSN"
        note "[dry-run] QP_DB_STRICT=$STRICT"
        return 0
    fi
    write_env_values "QP_DATABASE_URL=$DSN" "QP_DB_STRICT=$STRICT" || die "写入配置失败"
    CONFIG_WRITTEN=1
    ok "已指向 PostgreSQL（strict=$STRICT）"
}

# ---------------------------------------------------------------------------
# Step 3 · 建表
# ---------------------------------------------------------------------------
step3_init_schema() {
    info "Step 3 · 建表（幂等，只建缺失的表，不搬数据）"
    if [ "$DRY_RUN" = "1" ]; then note "[dry-run] 将执行：python -m app.db.cli init-db --seed"; return 0; fi
    run_clean "$PY" -m app.db.cli init-db --seed || die "建表失败"
}

# ---------------------------------------------------------------------------
# Step 4 · 验证
# ---------------------------------------------------------------------------
step4_verify() {
    info "Step 4 · 验证连接与结构"
    if [ "$DRY_RUN" = "1" ]; then
        note "[dry-run] 将执行：python -m app.db.cli status（断言 dialect/可达/schema/表数）"
        note "[dry-run] 将执行：python scripts/with_server.py --assert-backend postgresql"
        return 0
    fi

    local out tables dialect rc
    out="$(run_clean "$PY" -m app.db.cli status 2>&1)"; rc=$?
    printf '%s\n' "$out" | sed 's/^/    /'
    [ "$rc" -eq 0 ] || die "数据库不可达（status 退出码 $rc）"

    dialect="$(printf '%s\n' "$out" | sed -n 's/^方言 *: *\([a-z]*\).*/\1/p')"
    tables="$(printf '%s\n' "$out" | sed -n 's/^表数量 *: *\([0-9]*\).*/\1/p')"
    printf '%s\n' "$out" | grep -q '可达 *: *是' || die "status 显示不可达"
    [ "$dialect" = "postgresql" ] || die "方言是 $dialect，不是 postgresql —— .env 没生效？"
    [ -n "$tables" ] && [ "$tables" -ge 13 ] || die "表数量 $tables < 13，建表不完整"
    ok "结构正确（$tables 张表）"

    run_clean "$PY" scripts/with_server.py --assert-backend postgresql --timeout 90 \
        || die "HTTP 健康检查未确认后端为 postgresql"
    ok "/api/v1/health 确认为 postgresql"
}

# ---------------------------------------------------------------------------
# Step 5 · 存量迁移
# ---------------------------------------------------------------------------
step5_migrate() {
    info "Step 5 · 存量数据迁移"
    if [ -f "$SQLITE_DB" ]; then
        note "源库 $SQLITE_DB"
    else
        warn "源库不存在（$SQLITE_DB），视作空库，跳过迁移"
        return 0
    fi
    if [ "$DRY_RUN" = "1" ]; then
        local extra=""; [ "$DO_TRUNCATE" = "1" ] && extra=" --truncate --yes"
        note "[dry-run] 将执行：python scripts/pg_migrate.py --source \"$SQLITE_DB\" --target <DSN>$extra"
        return 0
    fi
    [ -n "$DSN" ] || DSN="$(build_dsn)"

    local args=(scripts/pg_migrate.py --source "$(py_path "$SQLITE_DB")" --target "$DSN")
    [ "$DO_TRUNCATE" = "1" ] && args+=(--truncate --yes)
    run_clean "$PY" "${args[@]}" || die "迁移失败（见上方输出）"
}

# ---------------------------------------------------------------------------
# Step 6 · 回归验收
# ---------------------------------------------------------------------------
step6_regress() {
    info "Step 6 · 回归验收"
    if [ "$DRY_RUN" = "1" ]; then
        note "[dry-run] 将执行：python -m pytest tests/ -q"
        note "[dry-run] 将执行：python scripts/with_server.py -- python scripts/acceptance_e2e.py --allow-demo"
        return 0
    fi

    note "单元测试不连 .env 里的库：conftest.py 强制 QP_DATABASE_URL=none，隔离生产数据"
    run_clean "$PY" -m pytest tests/ -q --disable-warnings || die "单元测试未通过"

    # 沙箱可用就跑真回测；不可用则降级 demo，但必须说清这不构成真实验收
    local configured runner
    configured="$(sed -n 's/^QP_SANDBOX_RUNNER *= *//p' "$ENV_FILE" | tail -1 | tr -d '\r')"
    runner="demo"
    if [ "$configured" = "podman" ] && command -v podman >/dev/null 2>&1 && podman info >/dev/null 2>&1; then
        runner="podman"
        note "沙箱可用：端到端将执行真实 qlib 回测（耗时较长）"
    else
        warn "沙箱不可用（runner=${configured:-未设置}），端到端降级为 demo：只验链路，不构成真实回测验收"
    fi

    note "端到端验收对临时服务执行（随机端口，不占用 8000）"
    ( unset QP_DATABASE_URL QP_DB_STRICT QP_DB_ECHO QP_DB_POOL_SIZE QP_DB_POOL_TIMEOUT QP_DB_CONNECT_TIMEOUT
      QP_SANDBOX_RUNNER="$runner" "$PY" scripts/with_server.py --timeout 90 \
          -- "$PY" scripts/acceptance_e2e.py --allow-demo ) || die "端到端验收未通过"

    if [ "$runner" = "podman" ]; then
        ok "含真实 qlib 回测"
    else
        warn "本次为冒烟模式（含模拟回测）。真实验收：podman machine start 后重跑本步。"
    fi
}

# ---------------------------------------------------------------------------
# Step 7 · 回滚
# ---------------------------------------------------------------------------
step7_rollback() {
    info "Step 7 · 回滚到 SQLite"
    if [ "$DRY_RUN" = "1" ]; then
        note "[dry-run] 将把 QP_DATABASE_URL 改回 $DEFAULT_SQLITE_URL"
        return 0
    fi
    write_env_values "QP_DATABASE_URL=$DEFAULT_SQLITE_URL" "QP_DB_STRICT=false" || die "回滚失败"
    CONFIG_WRITTEN=1
    ok "已切回 SQLite；PG 容器与数据卷保留，可随时再切回来"
    note "若在 PG 上产生了新数据，反向导一次：python scripts/pg_migrate.py --source <PG_DSN> --target .cache/quantpilot.db"
}

# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
[ "$DO_REGRESS" = "1" ] && [ "$DO_ROLLBACK" = "1" ] && die "--regress 与 --rollback 不能同时用"

if [ "$DO_ROLLBACK" = "1" ]; then
    step7_rollback
    exit $?
fi

if [ -z "${ONLY// /}" ]; then
    step0_preflight
    step1_start_db
    step2_write_env
    step3_init_schema
    step4_verify
    if [ "$DO_MIGRATE" = "1" ]; then step5_migrate; fi
    if [ "$DO_REGRESS" = "1" ]; then step6_regress; fi
else
    for s in $ONLY; do
        case "$s" in
            0) step0_preflight ;;
            1) step1_start_db ;;
            2) step2_write_env ;;
            3) step3_init_schema ;;
            4) step4_verify ;;
            5) step5_migrate ;;
            6) step6_regress ;;
            7) step7_rollback ;;
            *) die "步骤编号只能是 0-7，收到：$s" ;;
        esac || exit $?
    done
fi

echo
if [ "$DRY_RUN" = "1" ]; then
    info "dry-run 结束：未改动任何文件、未启动任何服务。"
elif [ "$CONFIG_WRITTEN" = "1" ]; then
    info "完成。配置已写入 $ENV_FILE —— 改动需重启 uvicorn 才生效。"
else
    info "完成（本次未改动配置）。"
fi
