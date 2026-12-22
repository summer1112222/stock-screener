# -*- coding: utf-8 -*-
"""nextday 结果缓存 SWR(stale-while-revalidate)测试(2026-12-21)。

背景：/api/nextday-strong 冷算实测 ~34s，30s TTL 过期后每次重新冷算。
修复：①盘后 TTL 30min(数据日更,盘中仍 30s)；②过期旧缓存秒回(标注
result_cache)+后台 daemon 重算。与 backtest/quality._swr_stale 同范式。

mock nextday_strong_rank，不真算不触网。
"""
import sys
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import patch

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from screener import nextday


KEY = ("stock", (), 50, 30, 5.0, 3.0, 50.0, 10.0, 200.0, 150.0, True, "strict")


def _seed(key, result, age_seconds=99999.0):
    nextday._CACHE[key] = (datetime.now() - timedelta(seconds=age_seconds), result)
    return key


def test_cache_ttl_after_hours():
    assert nextday._CACHE_TTL_AFTER >= 1800  # 盘后 30min


def test_in_session_helper():
    # 默认路径不抛即可(真盘中与否取决于跑测试时刻)
    assert isinstance(nextday._in_session(), bool)


def test_swr_no_hit_returns_none():
    nextday._CACHE.pop(("no-such-key",), None)
    assert nextday._swr_stale(("no-such-key",), {}) is None


def test_swr_stale_marks_and_spawns_refresh():
    key = ("nd-swr-1",)
    nextday._ND_INFLIGHT.discard(key)
    recorded = {}
    proceed = threading.Event()  # 让主线程先断言,再放行后台覆写缓存(消竞态)
    done = threading.Event()

    def fake_rank(**params):
        recorded["params"] = params
        assert proceed.wait(2.0)
        nextday._CACHE[key] = (datetime.now(), {"items": [], "fresh": True})
        done.set()

    with patch.object(nextday, "nextday_strong_rank", side_effect=fake_rank):
        _seed(key, {"items": [], "fresh": False})
        out = nextday._swr_stale(key, {"limit": 50})
        assert out is not None
        assert out["fresh"] is False
        assert out["result_cache"]  # 诚实标注 stale
        assert "result_cache" not in nextday._CACHE[key][1]  # 原缓存不被污染
        proceed.set()
        assert done.wait(2.0)
        assert recorded["params"] == {"limit": 50}
        for _ in range(50):
            if key not in nextday._ND_INFLIGHT:
                break
            time.sleep(0.02)
        assert key not in nextday._ND_INFLIGHT
    nextday._CACHE.pop(key, None)


def test_swr_inflight_guard_no_double_spawn():
    key = ("nd-swr-2",)
    _seed(key, {"items": []})
    nextday._ND_INFLIGHT.add(key)
    spawned = threading.Event()

    def fake_rank(**params):
        spawned.set()

    with patch.object(nextday, "nextday_strong_rank", side_effect=fake_rank):
        out = nextday._swr_stale(key, {})
        assert out is not None and out["result_cache"]
        time.sleep(0.2)
        assert not spawned.is_set()
    nextday._ND_INFLIGHT.discard(key)
    nextday._CACHE.pop(key, None)


def test_rank_expired_hit_returns_stale():
    # 集成：nextday_strong_rank 对过期缓存走 SWR 秒回
    key = KEY
    nextday._CACHE.clear()
    _seed(key, {"items": ["old"]})
    nextday._ND_INFLIGHT.discard(key)
    sentinel = {"items": ["stale"]}
    with patch.object(nextday, "_in_session", return_value=False), \
         patch.object(nextday, "_swr_stale", return_value=sentinel) as m_swr:
        out = nextday.nextday_strong_rank(limit=50, days=30)
        assert out is sentinel
        assert m_swr.called
    nextday._CACHE.clear()


def test_rank_fresh_hit_skips_swr():
    nextday._CACHE.clear()
    fresh = {"items": ["fresh"]}
    nextday._CACHE[KEY] = (datetime.now(), fresh)
    with patch.object(nextday, "_in_session", return_value=False), \
         patch.object(nextday, "_swr_stale", return_value={"items": ["never"]}) as m_swr:
        out = nextday.nextday_strong_rank(limit=50, days=30)
        assert out is fresh
        assert not m_swr.called
    nextday._CACHE.clear()
