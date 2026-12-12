# -*- coding: utf-8 -*-
"""B1' 每日清单落库轨道(scripts/daily_track.py)测试:不触网,依赖全注入。"""
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import daily_track  # noqa: E402

CST = ZoneInfo("Asia/Shanghai")


class _Resp:
    def __init__(self, ok=True, status=200):
        self.ok = ok
        self.status_code = status


def test_non_trading_day_exits_without_calls():
    """周日/节假日零调用直接退出(幂等空跑,不产重复样本)。"""
    calls = []

    def get(url, timeout=0):
        calls.append(url)
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 13, 17, 0, tzinfo=CST),  # 周日
        get=get, recorded=lambda m, d: False)
    assert out["skipped"] is True
    assert calls == []


def test_trading_day_calls_routes_in_order():
    """交易日按序调三清单路由(默认参数)+track/fill。"""
    calls = []

    def get(url, timeout=0):
        calls.append(url)
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 14, 17, 0, tzinfo=CST),  # 周一
        get=get, recorded=lambda m, d: False)
    assert out["skipped"] is False
    assert calls == [
        "http://localhost:8000/api/quality",
        "http://localhost:8000/api/nextday-strong",
        "http://localhost:8000/api/smart-money/today",
        "http://localhost:8000/api/track/fill",
    ]
    assert out["modules"] == {"quality": "ok", "nextday": "ok", "smart_money": "ok"}
    assert out["fill"] == "ok"


def test_already_recorded_module_is_skipped():
    """当日已有默认组记录的模块跳过,防时区漂移/重试造成重复样本。"""
    calls = []

    def get(url, timeout=0):
        calls.append(url)
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 14, 17, 0, tzinfo=CST),
        get=get, recorded=lambda m, d: m == "quality")
    assert "/api/quality" not in calls
    assert out["modules"]["quality"] == "skipped"
    assert out["modules"]["nextday"] == "ok"


def test_failed_route_retried_once_then_err():
    """单模块一次失败重试一次;两次都败标 err 不崩,后续模块继续。"""
    calls = []

    def get(url, timeout=0):
        calls.append(url)
        if url.endswith("/api/quality"):
            raise OSError("conn refused")
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 14, 17, 0, tzinfo=CST),
        get=get, recorded=lambda m, d: False)
    assert calls.count("http://localhost:8000/api/quality") == 2
    assert out["modules"]["quality"] == "err"
    assert out["modules"]["nextday"] == "ok"


def test_retry_recovers_after_transient_failure():
    """第一次失败第二次成功 → ok(只重试一次)。"""
    attempts = {"n": 0}

    def get(url, timeout=0):
        if url.endswith("/api/quality"):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise TimeoutError("t")
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 14, 17, 0, tzinfo=CST),
        get=get, recorded=lambda m, d: False)
    assert attempts["n"] == 2
    assert out["modules"]["quality"] == "ok"


def test_bad_status_counts_as_failure():
    """HTTP 5xx 视同失败走重试。"""
    attempts = {"n": 0}

    def get(url, timeout=0):
        if url.endswith("/api/quality"):
            attempts["n"] += 1
            return _Resp(ok=False, status=502)
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 14, 17, 0, tzinfo=CST),
        get=get, recorded=lambda m, d: False)
    assert attempts["n"] == 2
    assert out["modules"]["quality"] == "err"


def test_utc_container_now_maps_to_cst_date():
    """UTC 容器(now 无 tz 或 UTC)在 16:10 北京=08:10 UTC 时判同一交易日。"""
    calls = []

    def get(url, timeout=0):
        calls.append(url)
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 14, 8, 10, tzinfo=timezone.utc),  # 北京 16:10 周一
        get=get, recorded=lambda m, d: False)
    assert out["skipped"] is False
    assert len(calls) == 4


def test_naive_now_falls_back_to_date_today():
    """无 tzdata 退 naive:today=交易日仍执行(不崩)。"""
    calls = []

    def get(url, timeout=0):
        calls.append(url)
        return _Resp()

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 14, 17, 0),  # naive 周一
        get=get, recorded=lambda m, d: False)
    assert out["skipped"] is False


def test_trading_date_uses_latest_trading_day():
    """recorded 判重收到的 date 与 _track_date 同口径(周末回落上一交易日)。"""
    got = {}

    out = daily_track.run_track_day(
        now=datetime(2026, 12, 12, 17, 0, tzinfo=CST),  # 周六
        get=lambda url, timeout=0: _Resp(),
        recorded=lambda m, d: got.setdefault(m, d) or False)
    # 周六非交易日 → skipped,recorded 不触发
    assert out["skipped"] is True
    assert got == {}
