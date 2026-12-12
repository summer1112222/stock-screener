# -*- coding: utf-8 -*-
"""B1' 每日清单落库轨道(业务版图 v2,云端/本地通用)。

交易日盘后依次调三清单路由(默认参数→tracker 落 list_track)+ /api/track/fill 幂等
回填前视收益;非交易日零调用退出;当日已有默认组记录的模块跳过——防 cron 时区漂移
或重试造成的重复样本。纯调用编排,不改任何排序/筛选行为。

cron 接线见 docker-entrypoint.sh 的 TRACK_CRON 默认行(北京时间 17:00,UTC 容器
漂移到次日 01:00 时本脚本的交易日判定+判重仍自愈)。

合规:机械追踪统计编排,历史统计事实非预测非荐股,盈亏自负。
"""
from __future__ import annotations

import json
from datetime import date, datetime

try:
    from zoneinfo import ZoneInfo

    _CST: "ZoneInfo | None" = ZoneInfo("Asia/Shanghai")
except Exception:  # 无 tzdata(系统+pip 均无)→退 naive 不崩
    _CST = None

#: (module, 路由, 超时秒)——quality/nextday 冷缓存实测 45-67s,留 3 倍余量;
#: smart-money/today 秒级(THS 采集已由 refresh 完成)。
_ROUTES: list[tuple[str, str, int]] = [
    ("quality", "/api/quality", 180),
    ("nextday", "/api/nextday-strong", 180),
    ("smart_money", "/api/smart-money/today", 120),
]

_FILL_URL = "/api/track/fill"
_FILL_TIMEOUT = 300  # fill 全表回填可能分钟级


def _now_cst() -> datetime:
    if _CST is not None:
        return datetime.now(_CST)
    return datetime.now()


def _cst_date(now: datetime) -> date:
    """UTC 容器的 aware now 折算北京日期;naive(无 tzdata)直接取日期。"""
    if now.tzinfo is not None and _CST is not None:
        return now.astimezone(_CST).date()
    return now.date()


def _track_date(d: date) -> str:
    """与 server._track_date 同口径:非交易日回落上一交易日。"""
    try:
        from data.calendar import latest_trading_day

        return latest_trading_day(d)
    except Exception:
        return d.isoformat()


def _already_recorded(module: str, tdate: str) -> bool:
    """当日该模块已有默认组(mode 不带 :custom)记录 → 跳过。读库失败诚实返 False(照常调用)。"""
    try:
        from data import db

        rows = db.query_rows(
            "list_track", where="module=? AND date=?", params=(module, tdate), limit=5)
        return any(
            not str(r.get("mode") or "").endswith(":custom") for r in rows)
    except Exception:
        return False


def _default_get(url: str, timeout: int):
    import requests

    return requests.get(url, timeout=timeout)


def run_track_day(base_url: str = "http://localhost:8000",
                  now: datetime | None = None,
                  get=None,
                  recorded=None) -> dict:
    """执行一日轨道。依赖全注入可测;返回结构化结果(cron 日志可见)。

    get: callable(url, timeout) -> response(.ok 属性);失败一次重试一次。
    recorded: callable(module, track_date) -> bool,默认读 list_track 判重。
    """
    now = now or _now_cst()
    d = _cst_date(now)
    try:
        from data.calendar import is_trading_day

        trading = is_trading_day(d)
    except Exception:
        trading = d.weekday() < 5  # 退化为纯周末判定,不崩

    if not trading:
        return {"skipped": True, "reason": "non-trading-day",
                "date": d.isoformat(), "modules": {}, "fill": None}

    tdate = _track_date(d)
    if get is None:
        get = _default_get
    if recorded is None:
        recorded = _already_recorded

    modules: dict[str, str] = {}
    for module, path, timeout in _ROUTES:
        if recorded(module, tdate):
            modules[module] = "skipped"
            continue
        status = "err"
        for _attempt in (1, 2):  # 失败重试一次(网络抖动)
            try:
                r = get(base_url + path, timeout=timeout)
                if getattr(r, "ok", False):
                    status = "ok"
                    break
            except Exception:
                continue
        modules[module] = status

    fill = "err"
    try:  # fill 幂等,失败下次 cron 自补,不重试
        r = get(base_url + _FILL_URL, timeout=_FILL_TIMEOUT)
        fill = "ok" if getattr(r, "ok", False) else "err"
    except Exception:
        pass

    return {"skipped": False, "date": tdate, "modules": modules, "fill": fill}


def main(argv: list | None = None) -> int:
    out = run_track_day()
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
