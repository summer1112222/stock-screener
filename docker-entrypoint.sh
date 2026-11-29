#!/bin/sh
# 云托管/本地通用入口：写 crontab -> 起 cron 后台 -> exec uvicorn(容器 PID1 交给 uvicorn)
# REFRESH_CRON 环境变量可整体覆盖默认行(盘后 16:10 全量采集,交易日判断在服务内
# 由 data/calendar.py 自判,非交易日空跑幂等)。
# 本地 docker compose up 行为不变:entrypoint 对 uvicorn 透明,cron 静默后台运行。
set -e

REFRESH_CRON="${REFRESH_CRON:-10 16 * * * curl -s -X POST http://localhost:8000/api/refresh >>/proc/1/fd/1 2>>/proc/1/fd/2}"

# 首启恢复种子库(无 CFS 降级方案):/app/var/stock.db 空且镜像带种子时复制
# 发新版本=回种子快照,当天数据由启动 daemon(LHB 补采)+16:10 cron 补齐
if [ ! -s /app/var/stock.db ] && [ -f /app/seed/stock.db ]; then
  mkdir -p /app/var
  cp /app/seed/stock.db /app/var/stock.db
  echo "seed db restored to /app/var/stock.db" >&2
fi

# entrypoint 执行标记(/api/build-info 读,部署排障用)
date '+%Y-%m-%d %H:%M:%S' > /app/var/entrypoint_ran.txt 2>/dev/null || true

# 写 crontab;失败仅告警不退出——服务可用优先(spec:无 cron 时采集缺失但 API 活着,
# 勿让容器进崩溃循环)。REFRESH_CRON 须是合法 cron 行:勿整体加引号(控制台粘帖习惯,
# 会触发此告警路径);命令段避免 % —— vixie-cron 把 % 当换行/stdin 分隔符;值含多行
# 会展开成多条 root crontab 行(信任域内,知悉即可)。
# 默认行输出接 /proc/1/fd/1(PID1=uvicorn exec 后即容器 stdout):镜像无 syslog,
# 不接这里采集失败就完全不可见(docker logs 看不到 16:10 发生了什么)。
if echo "$REFRESH_CRON" | crontab - 2>/dev/null; then
  cron 2>/dev/null || echo "warn: cron 启动失败(平台无 cron 权限?),跳过定时采集" >&2
else
  echo "warn: crontab 写入失败(REFRESH_CRON 非法?),跳过定时采集" >&2
fi

exec uvicorn api.server:app --host 0.0.0.0 --port 8000
