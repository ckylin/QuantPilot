#!/usr/bin/env bash
# Linux cron 入口：交易日 15:30 后执行一次数据更新。
# crontab 示例：30 15 * * 1-5 /path/to/quantpilot-server/scripts/cron/quantpilot-data.sh >> /var/log/quantpilot-data.log 2>&1
set -euo pipefail

SERVER_DIR="$(cd "$(dirname "$0")/../.." && pwd)"

if [ "$(date +%u)" -gt 5 ]; then
    echo "周末跳过数据更新"
    exit 0
fi

PYTHONPATH="$SERVER_DIR${PYTHONPATH:+:$PYTHONPATH}" \
    python -m app.data.jobs.daily_update "$@"
