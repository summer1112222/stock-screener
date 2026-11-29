# A股板块/ETF 筛选器 —— 本地/Docker Desktop 镜像
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    SCREENER_DB=/app/var/stock.db \
    TZ=Asia/Shanghai

WORKDIR /app

# 先装依赖(利用层缓存)；国内镜像加速，失败自动回退官方源
COPY requirements.txt .
RUN pip install --no-cache-dir \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    --trusted-host pypi.tuna.tsinghua.edu.cn \
    -r requirements.txt \
 || pip install --no-cache-dir \
    -i https://mirrors.aliyun.com/pypi/simple/ \
    --trusted-host mirrors.aliyun.com \
    -r requirements.txt \
 || pip install --no-cache-dir -r requirements.txt

# 系统依赖：cron(定时采集) + curl(容器内自调 API) + tzdata(ZoneInfo 判盘中)；
# /etc/localtime 软链让 cron 调度本身按北京时间走(仅 ENV TZ 不影响 vixie-cron)
RUN apt-get update && apt-get install -y --no-install-recommends cron curl tzdata \
    && ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo "Asia/Shanghai" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# 复制代码
COPY . .
RUN mkdir -p /app/var

# 种子库(裁剪后 ~60MB):无 CFS 部署的数据底座,entrypoint 首启空 /app/var 时恢复
COPY seed /app/seed

COPY docker-entrypoint.sh .
RUN chmod +x docker-entrypoint.sh

EXPOSE 8000

# FastAPI 同源托管 /api/* 与 /web/*；访问 http://localhost:8000/web/index.html
# entrypoint: 写 crontab(REFRESH_CRON 可覆盖) -> cron 后台 -> exec uvicorn
ENTRYPOINT ["sh", "docker-entrypoint.sh"]
