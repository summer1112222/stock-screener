#!/bin/sh
# 云托管/本地通用入口：写 crontab -> 起 cron 后台 -> exec uvicorn(容器 PID1 交给 uvicorn)
# REFRESH_CRON 环境变量可整体覆盖默认行(盘后 16:10 全量采集,交易日判断在服务内
# 由 data/calendar.py 自判,非交易日空跑幂等)。
# 本地 docker compose up 行为不变:entrypoint 对 uvicorn 透明,cron 静默后台运行。
set -e

REFRESH_CRON="${REFRESH_CRON:-10 16 * * * curl -s -X POST http://localhost:8000/api/refresh >/dev/null 2>&1}"

# 写 crontab(root 运行;镜像未设 USER,默认 root)
echo "$REFRESH_CRON" | crontab -

# cron 后台运行,日志走 syslog/容器日志便于排查
cron

exec uvicorn api.server:app --host 0.0.0.0 --port 8000
