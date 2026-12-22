# -*- coding: utf-8 -*-
"""quality 结果缓存 SWR(stale-while-revalidate)测试(2026-12-21)。

背景：/api/quality 默认参数冷算实测 ~97s，盘后 5min TTL 过期后每轮重新冷算，
是小程序"因子评分"页审核"无法加载完整数据"主因之一。修复：
①盘后 TTL 300s→4h(数据日更)；②过期旧缓存秒回(标注 result_cache)+后台 daemon 重算。

mock quality_rank，不真算不触网。
"""
import sys
import threading
import time
from unittest.mock import patch

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest import quality


def _seed(key, result, age=99999.0):
    """预置一条已过期的缓存条目。"""
    quality._RESULT_CACHE[key] = (time.time() - age, result)
    return key


def test_result_ttl_after_hours():
    # 盘后 TTL 拉长到 4h(数据日更,原 5min 过期即 97s 冷算)
    assert quality._RESULT_TTL >= 4 * 3600.0


def test_swr_no_hit_returns_none():
    quality._RESULT_CACHE.pop(("no-such-key",), None)
    assert quality._swr_stale(("no-such-key",), {}) is None


def test_swr_stale_marks_and_spawns_refresh():
    key = ("k-swr-1",)
    quality._REFRESH_INFLIGHT.discard(key)
    recorded = {}
    proceed = threading.Event()  # 让主线程先断言,再放行后台覆写缓存(消竞态)
    done = threading.Event()

    def fake_rank(**params):
        recorded["params"] = params
        assert proceed.wait(2.0)
        quality._RESULT_CACHE[key] = (time.time(), {"main": [], "fresh": True})
        done.set()

    with patch.object(quality, "quality_rank", side_effect=fake_rank):
        _seed(key, {"main": [], "fresh": False})
        out = quality._swr_stale(key, {"limit": 10})
        assert out is not None
        assert out["fresh"] is False
        assert out["result_cache"]  # 诚实标注 stale
        assert "result_cache" not in quality._RESULT_CACHE[key][1]  # 原缓存不被标注污染
        proceed.set()
        assert done.wait(2.0)  # 后台线程确实重算了
        assert recorded["params"] == {"limit": 10}  # 透传原参数
        # 重算完成后 inflight 守卫解除
        for _ in range(50):
            if key not in quality._REFRESH_INFLIGHT:
                break
            time.sleep(0.02)
        assert key not in quality._REFRESH_INFLIGHT
    quality._RESULT_CACHE.pop(key, None)


def test_swr_inflight_guard_no_double_spawn():
    key = ("k-swr-2",)
    _seed(key, {"main": []})
    quality._REFRESH_INFLIGHT.add(key)  # 已有重算在途
    spawned = threading.Event()

    def fake_rank(**params):
        spawned.set()

    with patch.object(quality, "quality_rank", side_effect=fake_rank):
        out = quality._swr_stale(key, {"limit": 10})
        assert out is not None and out["result_cache"]  # 仍秒回旧结果
        time.sleep(0.2)
        assert not spawned.is_set()  # 不再起第二个重算线程
    quality._REFRESH_INFLIGHT.discard(key)
    quality._RESULT_CACHE.pop(key, None)


def test_swr_refresh_failure_discards_inflight():
    key = ("k-swr-3",)
    _seed(key, {"main": []})
    done = threading.Event()

    def boom(**params):
        done.set()
        raise RuntimeError("重算失败也要解除守卫")

    with patch.object(quality, "quality_rank", side_effect=boom):
        out = quality._swr_stale(key, {})
        assert out is not None  # 旧结果照回,后台失败不影响本次响应
        assert done.wait(2.0)
        for _ in range(50):
            if key not in quality._REFRESH_INFLIGHT:
                break
            time.sleep(0.02)
        assert key not in quality._REFRESH_INFLIGHT
    quality._RESULT_CACHE.pop(key, None)


def test_quality_rank_expired_hit_returns_stale():
    # 集成：quality_rank 对过期缓存命中走 SWR 秒回,不落到 97s 冷算
    key = ("stock", 20, 2, 0.7, 5e7, 3, 0.85, 10, 2, 9.9, "greedy", "greedy",
           False, 50, True, 0.50, True, False)
    quality._RESULT_CACHE.clear()
    quality._RESULT_CACHE[key] = (time.time() - 99999.0, {"main": ["old"]})
    quality._REFRESH_INFLIGHT.discard(key)
    rows = [{"code": "000001", "name": "X"}]
    sentinel = {"main": ["stale"]}
    with patch.object(quality.db, "query_rows", return_value=rows), \
         patch.object(quality, "_tradable", side_effect=lambda df, a, b: df), \
         patch.object(quality, "_is_in_session", return_value=False), \
         patch.object(quality, "_swr_stale", return_value=sentinel) as m_swr:
        out = quality.quality_rank(limit=10, refine=False)
        assert out is sentinel
        assert m_swr.called  # 走了 SWR 分支
    quality._RESULT_CACHE.clear()


def test_quality_rank_fresh_hit_skips_swr():
    key = ("stock", 20, 2, 0.7, 5e7, 3, 0.85, 10, 2, 9.9, "greedy", "greedy",
           False, 50, True, 0.50, True, False)
    quality._RESULT_CACHE.clear()
    fresh = {"main": ["fresh"]}
    quality._RESULT_CACHE[key] = (time.time(), fresh)
    rows = [{"code": "000001", "name": "X"}]
    with patch.object(quality.db, "query_rows", return_value=rows), \
         patch.object(quality, "_tradable", side_effect=lambda df, a, b: df), \
         patch.object(quality, "_is_in_session", return_value=False), \
         patch.object(quality, "_swr_stale", return_value={"main": ["never"]}) as m_swr:
        out = quality.quality_rank(limit=10, refine=False)
        assert out is fresh  # 新鲜缓存直接返回
        assert not m_swr.called
    quality._RESULT_CACHE.clear()


def test_quality_rank_bg_reentry_recomputes_synchronously():
    # bg 线程重入 quality_rank 时 key 已在 inflight → 不再走 SWR,落到同步重算
    key = ("stock", 20, 2, 0.7, 5e7, 3, 0.85, 10, 2, 9.9, "greedy", "greedy",
           False, 50, True, 0.50, True, False)
    quality._RESULT_CACHE.clear()
    quality._RESULT_CACHE[key] = (time.time() - 99999.0, {"main": ["old"]})
    quality._REFRESH_INFLIGHT.add(key)  # 模拟本线程即 bg 重算线程
    rows = [{"code": "000001", "name": "X"}]
    with patch.object(quality.db, "query_rows", return_value=rows), \
         patch.object(quality, "_tradable", side_effect=lambda df, a, b: df), \
         patch.object(quality, "_is_in_session", return_value=False), \
         patch.object(quality, "_swr_stale", return_value={"main": ["never"]}) as m_swr:
        # 落到同步重算路径——完整重算太大,这里验证它没有从 SWR 返回:
        # 直接断言 _swr_stale 未被调用(异常由外层测试框架接管即可)
        try:
            quality.quality_rank(limit=10, refine=False)
        except Exception:
            pass  # 同步重算会因缺 mock 深层依赖而失败——失败即证明未走 SWR
        assert not m_swr.called
    quality._REFRESH_INFLIGHT.discard(key)
    quality._RESULT_CACHE.clear()
