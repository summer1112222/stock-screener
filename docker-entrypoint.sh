#!/bin/sh
# 云托管/本地通用入口：时区对齐(尽力) -> 写 crontab(三行) -> 起 cron 后台 -> exec uvicorn(PID1 交给 uvicorn)
# 三条默认行均为"北京时间语义"(16:10 全量采集 / 17:00 每日清单落库 / 周日 21:00 周报),
# REFRESH_CRON/TRACK_CRON/WEEKLY_CRON 各自覆盖对应行(逐行覆盖,非整体覆盖——REFRESH_CRON
# 覆盖时 track/weekly 默认行仍写入);交易日判断在服务内由 data/calendar.py 自判+脚本内
# 自判,非交易日空跑幂等。
# 本地 docker compose up 行为不变:entrypoint 对 uvicorn 透明,cron 静默后台运行。
set -e

# 时区对齐(尽力,失败不崩):镜像带 zoneinfo 时把 cron/date 对齐北京时区,默认行的北京
# 时间语义字面生效;无 zoneinfo(UTC 容器)退化时实际触发 +8h,由脚本层自愈——daily_track
# 按 CST 判交易日+当日判重跳过(重复调用零样本污染),weekly_diagnosis 的 as_of 按 CST
# 归 ISO 周(UTC 周日凌晨跑不归错周)。实例时区与预期不符时经 TRACK_CRON/WEEKLY_CRON 调整。
if [ -f /usr/share/zoneinfo/Asia/Shanghai ]; then
  ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime 2>/dev/null || true
  echo "Asia/Shanghai" > /etc/timezone 2>/dev/null || true
fi

REFRESH_CRON="${REFRESH_CRON:-10 16 * * * curl -s -X POST http://localhost:8000/api/refresh >>/proc/1/fd/1 2>>/proc/1/fd/2}"
# python 行必须 cd /app && 绝对路径(2026-12-24 云端实测坑):cron 作业环境 PATH 不含
# /usr/local/bin(python 装在那,裸 python 报 not found)且 cwd=/root 非 /app(-m scripts
# 找不到模块)——不加这两层,daily_track/weekly_diagnosis 每天静默失败,docker logs 只有
# 一行 "/bin/sh: 1: python: not found"。
TRACK_CRON="${TRACK_CRON:-0 17 * * * cd /app && /usr/local/bin/python -m scripts.daily_track >>/proc/1/fd/1 2>>/proc/1/fd/2}"
WEEKLY_CRON="${WEEKLY_CRON:-0 21 * * 0 cd /app && /usr/local/bin/python -m scripts.weekly_diagnosis --out-dir /app/var/diagnosis >>/proc/1/fd/1 2>>/proc/1/fd/2}"

# 首启恢复种子库(无 CFS 降级方案):/app/var/stock.db 空且镜像带种子时复制
# 发新版本=回种子快照,当天数据由启动 daemon(LHB 补采)+16:10 cron 补齐;
# 云端攒的 list_track 样本发版前须经 /api/track/export 拉回本地再并入种子(勿裸丢)。
if [ ! -s /app/var/stock.db ] && [ -f /app/seed/stock.db ]; then
  mkdir -p /app/var
  cp /app/seed/stock.db /app/var/stock.db
  echo "seed db restored to /app/var/stock.db" >&2
fi

# entrypoint 执行标记(/api/build-info 读,部署排障用)
date '+%Y-%m-%d %H:%M:%S' > /app/var/entrypoint_ran.txt 2>/dev/null || true

# 写 crontab(三行);失败仅告警不退出——服务可用优先(spec:无 cron 时采集缺失但 API 活着,
# 勿让容器进崩溃循环)。各 env 须是合法 cron 行:勿整体加引号(控制台粘帖习惯,
# 会触发此告警路径);命令段避免 % —— vixie-cron 把 % 当换行/stdin 分隔符;值含多行
# 会展开成多条 root crontab 行(信任域内,知悉即可)。
# 所有行输出接 /proc/1/fd/1(PID1=uvicorn exec 后即容器 stdout):镜像无 syslog,
# 不接这里采集/落库/周报失败就完全不可见(docker logs 看不到发生了什么)。
_CRON_TAB="$(printf '%s\n%s\n%s\n' "$REFRESH_CRON" "$TRACK_CRON" "$WEEKLY_CRON")"
if echo "$_CRON_TAB" | crontab - 2>/dev/null; then
  cron 2>/dev/null || echo "warn: cron 启动失败(平台无 cron 权限?),跳过定时采集" >&2
else
  echo "warn: crontab 写入失败(REFRESH/TRACK/WEEKLY_CRON 非法?),跳过定时采集" >&2
fi

exec uvicorn api.server:app --host 0.0.0.0 --port 8000
