# -*- coding: utf-8 -*-
"""主力动向查询/聚合层（不触网，纯 db.query_rows；
behavior_series 资金流通道表无记录时按需调 finshare get_money_flow_stock 补
历史序列为例外，诚实标 source=finshare，非买卖信号）。

合规：输出"主力动向观察清单/机械归类"，不荐股、不输出买卖点、不承诺收益。
依赖 smart_money_action 表（由 data/smart_money.refresh_today 写入）。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from data import db, smart_money as sm_data

_NATIONAL_TEAM_KEYWORD = "国家队"


def _expand_national_team() -> list[str]:
    return list(sm_data.NATIONAL_TEAM)


def today_list(date: str | None = None, channel: str | None = None,
               market: str | None = None, days: int = 7,
               limit: int = 1000) -> dict:
    """用法 A：主力动向清单，按 amount 降序。
    date 指定时按单日；省略时取表内最新日期往前 days 日窗口（默认7日），
    平衡数据量与加载速度，避免返回全表数万行。
    limit 默认 1000（amount DESC 已排序，截 top N 覆盖大额，0=无限制）；
    前端 flow 视图 CAP 300 显示，actor/code 聚合覆盖大额席位即够。"""
    where, params = [], []
    if not date:
        try:
            # 取表内最新日期往前 days 日窗口。排除未来日期——解禁通道把
            # 未来解禁日写进 date 列，若不封顶 max(date)=未来解禁日，会
            # 把今日真实的资金流/龙虎榜数据全过滤掉，today 视图只剩未来
            # 解禁行（"深查主力没效果"的根因）。封顶 today 取最新实盘日。
            today_str = datetime.now().strftime("%Y-%m-%d")
            latest = db.query_rows("smart_money_action",
                                   where="date <= ?", params=(today_str,),
                                   order_by="date DESC", limit=1)
            if latest:
                latest_date = latest[0].get("date")
                end = datetime.strptime(latest_date, "%Y-%m-%d")
                start = (end - timedelta(days=max(days - 1, 0))).strftime("%Y-%m-%d")
                where.append("date >= ?")
                params.append(start)
                where.append("date <= ?")
                params.append(latest_date)
                date = latest_date   # 响应回传实际最新日期
        except Exception:
            pass
    else:
        where.append("date = ?")
        params.append(date)
    if channel:
        where.append("channel = ?")
        params.append(channel)
    if market:
        where.append("market = ?")
        params.append(market)
    w = " AND ".join(where) if where else ""
    rows = db.query_rows("smart_money_action", where=w, params=tuple(params),
                         order_by="amount DESC", limit=limit)
    _attach_intensity(rows)   # O1: 主力净额/当日成交额 强度归一化
    _sector_ctx(rows)          # 行业景气/政策命中 只读上下文标注(不改主排序)
    _attach_quality_pct(rows)  # B3: quality 共振分位穿透标注(不改主排序)
    return {"rows": rows, "total": len(rows), "date": date}


def by_actor(actor: str, days: int = 30) -> dict:
    """用法 B：某席位/股东 N 日内动向记录 + 汇总。
    actor 传席位名/股东名子串，或保留词"国家队"（展开为 LIKE 多名匹配）。
    actor 过滤下推 SQL LIKE（不全表拉到内存再 Python 过滤）；国家队展开为 OR 多名。"""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    where_parts = ["date >= ?"]
    params: list[str] = [since]
    if actor == _NATIONAL_TEAM_KEYWORD:
        keys = _expand_national_team()
        if keys:
            ors = " OR ".join(["actor LIKE ?"] * len(keys))
            where_parts.append(f"AND ({ors})")
            params += [f"%{k}%" for k in keys]
        else:
            where_parts.append("AND actor LIKE ?")
            params.append(f"%{actor}%")
    else:
        where_parts.append("AND actor LIKE ?")
        params.append(f"%{actor}%")
    rows = db.query_rows("smart_money_action",
                         where=" ".join(where_parts),
                         params=tuple(params),
                         order_by="date DESC", limit=0)
    amt = 0.0
    for r in rows:
        a = r.get("amount")
        if a is not None:
            amt += a
    return {"rows": rows,
            "summary": {"出现次数": len(rows), "累计净额": amt}}


def _attach_intensity(rows: list[dict]) -> list[dict]:
    """给 smart_money_action 行附 net_intensity = 主力净额/当日成交额(占当日成交比)。
    操盘手强度维度:绝对额不可跨市值比较,占比才可比。无成交额→None。
    只读 stock_spot,机械归一化,非买卖信号。"""
    try:
        spots = db.query_rows("stock_spot", limit=0)
        tnv = {}
        for s in spots:
            c = str(s.get("code"))
            t = s.get("turnover_amount")
            if t and t != 0:
                tnv[c] = float(t)
        for r in rows:
            t = tnv.get(str(r.get("code")))
            a = r.get("amount")
            r["net_intensity"] = round(float(a) / t, 4) if (t and a is not None) else None
    except Exception:
        for r in rows:
            r.setdefault("net_intensity", None)
    return rows


# 板块成分股反查硬墙钟(秒)：_board_members_batch 对每个被评分板块逐个 fetch_constituents
# 触网，慢网络/冷缓存下 530 板块可挂 120s+，外层 except 捕不住"慢而不抛"死网络挂起 →
# today_list 被拖到 116s 超时,主力动向筛不出最新数据。套硬墙钟,超时返 {} → sector_heat=None
# 诚实降级(DB 数据仍秒回)。成功结果缓存 TTL 复用,避免正常网络下每次重复反查 530 板块。
_SECTOR_CTX_DEADLINE = 6.0
_SECTOR_MEMBERS_TTL = 300.0
# 超时/失败的空结果也缓存(短 TTL):死网络窗口内板块反查每次 6s 都完不成,若不缓存空结果
# 则每次 today 请求都白等 6s。缓存空结果后,60s 内直接复用秒回,不再反复打慢网络。
_SECTOR_MEMBERS_EMPTY_TTL = 60.0
_SECTOR_MEMBERS_CACHE: dict[tuple, tuple[float, dict]] = {}


def _sector_members_timed(scored: list[str]) -> dict:
    """板块成分股反查(smart_money 侧),daemon 线程 + queue 硬墙钟(同 quality._run_refine_tail 范式)。

    超时返 {} → 调用方 sector_heat=None 降级,不阻塞主清单返回;成功结果缓存 _SECTOR_MEMBERS_TTL,
    超时/失败的空结果缓存 _SECTOR_MEMBERS_EMPTY_TTL(避免死网络窗口反复白等)。超时后 daemon
    线程后台自担(僵尸占 pytdx 锁,后续 get_quote acquire timeout 即降级,不影响主请求)。
    """
    if not scored:
        return {}
    import time as _tm
    import queue as _q
    import threading as _th
    from screener import nextday as _nd
    key = tuple(scored)
    now = _tm.monotonic()
    hit = _SECTOR_MEMBERS_CACHE.get(key)
    if hit:
        _ttl = _SECTOR_MEMBERS_EMPTY_TTL if not hit[1] else _SECTOR_MEMBERS_TTL
        if now - hit[0] < _ttl:
            return hit[1]
    q: "_q.Queue" = _q.Queue()

    def _run():
        try:
            q.put(("ok", _nd._board_members_batch(list(scored))))
        except Exception as e:  # noqa: BLE001
            q.put(("err", e))

    _th.Thread(target=_run, daemon=True).start()
    try:
        item = q.get(timeout=_SECTOR_CTX_DEADLINE)
    except _q.Empty:
        _SECTOR_MEMBERS_CACHE[key] = (_tm.monotonic(), {})  # 空结果短缓存,避免反复白等
        return {}  # 超时:不反查,僵尸线程后台自担
    if item[0] == "ok":
        mm = item[1] or {}
        _SECTOR_MEMBERS_CACHE[key] = (_tm.monotonic(), mm)
        return mm
    _SECTOR_MEMBERS_CACHE[key] = (_tm.monotonic(), {})
    return {}


def _sector_ctx(rows: list, fund_flow: list | None = None,
                board_rows: list | None = None,
                member_map: dict | None = None):
    """给 rows 原地附 sector_heat/policy_hit（只读上下文标注，不改主排序）。

    fund_flow/board_rows/member_map 为可注入依赖，供测试 mock；默认从 DB/nextday 取。
    反查只传"被评分板块"(sector_fund_flow行业今日 ∩ industry_board 名)，有界单次调用，
    避免全板块 board_stocks 网络回退风暴；经 _sector_members_timed 套硬墙钟+缓存,
    慢网络/大量板块下超时降级为 sector_heat=None(DB 数据仍秒回,不阻塞主清单)。失败诚实不标。
    """
    from screener import sector_heat as _sh
    if fund_flow is None:
        fund_flow = db.query_rows("sector_fund_flow",
                                  where="sector_type='行业' AND indicator='今日'",
                                  order_by="", limit=0) or []
    if board_rows is None:
        board_rows = db.query_rows("industry_board", order_by="", limit=0) or []
    if member_map is None:
        member_map = {}
        try:
            ff_names = {str(r.get("name")) for r in fund_flow if r.get("name")}
            scored = [str(r.get("name")) for r in board_rows
                      if r.get("name") and str(r.get("name")) in ff_names]
            if scored:
                member_map = {b: set(c) for b, c in _sector_members_timed(scored).items()}
        except Exception:
            member_map = {}
    _sh.attach_sector_heat(rows, fund_flow, board_rows, member_map)


# B3 穿透: 读 quality 的共振分位索引,给主力清单附 quality_pct(上下文标注)。
# lazy import backtest.quality 避循环依赖(quality 已 lazy import screener.smart_money)。
_quality_index: dict[str, float] = {}


def _attach_quality_pct(rows: list[dict]) -> list[dict]:
    """给行附 quality_pct(该股在 quality 共振清单的分位)。索引空→None。"""
    global _quality_index
    if not rows:
        return rows
    try:
        from backtest import quality as _q
        _quality_index = dict(getattr(_q, "_RES_PCT_INDEX", {}))
    except Exception:
        _quality_index = {}
    for r in rows:
        c = str(r.get("code") or "")
        r["quality_pct"] = _quality_index.get(c) if c else None
    return rows


def top_by_amount(days: int = 5, market: str | None = None,
                  channel: str | None = None, limit: int = 30) -> dict:
    """用法 C：按 N 日累计主力净额排序的观察池（group by code 降序）。
    附 net_intensity 强度(主力净额/成交额)。SQL GROUP BY 下推因测试 mock
    query_rows 架构未启用,内存聚合毫秒级可接受(真实瓶颈在采集层 P1/P2/P3)。"""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    where, params = ["date >= ?"], [since]
    if market:
        where.append("market = ?")
        params.append(market)
    if channel:
        where.append("channel = ?")
        params.append(channel)
    rows = db.query_rows("smart_money_action", where=" AND ".join(where),
                         params=tuple(params), order_by="", limit=0)
    agg: dict[str, dict] = {}
    for r in rows:
        code = r.get("code")
        if not code:
            continue
        cur = agg.setdefault(code, {"code": code, "name": r.get("name"),
                                    "market": r.get("market"),
                                    "amount": 0.0, "count": 0})
        a = r.get("amount")
        if a is not None:
            cur["amount"] += a
        cur["count"] += 1
    pool = sorted(agg.values(), key=lambda x: x["amount"], reverse=True)[:limit]
    for p in pool:
        p["amount"] = _nan(p.get("amount"))
        cnt = p.get("count")
        p["count"] = int(cnt) if cnt is not None else 0
    _attach_intensity(pool)
    _sector_ctx(pool)          # 行业景气/政策命中 只读上下文标注(不改主排序)
    _attach_quality_pct(pool)  # B3: quality 共振分位穿透标注(不改主排序)
    return {"rows": pool, "total": len(pool)}


# 股数通道：amount 单位是"股"，与金额通道(元)不同量纲，绝不混入金额/强度比较
_SHARES_CHANNELS = ("十大股东", "高管增减持", "限售解禁")
_AMOUNT_CHANNELS = ("资金流", "龙虎榜", "北向")


def _radar_stats(values: list[float]) -> tuple[float, int, int, float | None]:
    """Return daily total, inflow/outflow streaks and recent acceleration."""
    if not values:
        return 0.0, 0, 0, None
    si, so = _streak(values)
    accel = None
    if len(values) >= 5:
        recent = float(np.mean(values[-5:]))
        baseline = float(np.mean(values[-20:])) if len(values) >= 20 else float(np.mean(values))
        accel = recent - baseline
    return float(sum(values)), si, so, accel


# 进程缓存30s(依赖日级数据, 避免每次全表扫 stock_spot 5200 行的重复开销)。
_RADAR_CACHE: dict = {}
_RADAR_TTL = 30.0
_DEFAULT_MIN_TURNOVER = 5e7


def _rank_pct_map(values: list[float]) -> dict[float, float]:
    """横截 rank-pct(0-1)，并列取平均秩；n<=1 → 0.5(无对比信息取中位)。"""
    if not values:
        return {}
    if len(values) <= 1:
        return {values[0]: 0.5}
    order = sorted(values)
    n = len(order)
    ranks: dict[float, float] = {}
    i = 0
    while i < n:
        j = i
        while j < n and order[j] == order[i]:
            j += 1
        avg_rank = (i + j - 1) / 2.0  # 0-based 平均秩
        pct = avg_rank / (n - 1)
        for v in order[i:j]:
            ranks[v] = pct
        i = j
    return ranks


def radar(days: int = 5, market: str | None = None, limit: int = 50,
          min_turnover: float = _DEFAULT_MIN_TURNOVER) -> dict:
    """多通道主力共振雷达，只读 smart_money_action，不触网。

    共振分 = 各金额通道(资金流/龙虎榜/北向)累计净强度(net/turnover)的横截 rank-pct 求和
    + 高管增持(股数通道, 不进金额)正向加分 0.5。成交额 < min_turnover 的 code 净强度
    失真(cum_net/极小成交额)→ resonance=None 排末尾并标 low_liq, 不参与共振排序。
    排序 resonance DESC → net_intensity DESC → cum_net DESC。进程缓存30s。
    """
    key = (days, market, limit, min_turnover)
    now = _time_mod.time()
    hit = _RADAR_CACHE.get(key)
    if hit and now - hit[0] < _RADAR_TTL:
        return hit[1]
    today = datetime.now().strftime("%Y-%m-%d")
    latest = db.query_rows("smart_money_action", where="date <= ?",
                           params=(today,), order_by="date DESC", limit=1)
    if not latest:
        return {"rows": [], "total": 0, "date": None, "days": days, "market": market}
    end = str(latest[0].get("date"))
    try:
        start = (datetime.strptime(end, "%Y-%m-%d") -
                 timedelta(days=max(int(days) - 1, 0))).strftime("%Y-%m-%d")
    except ValueError:
        start = end
    where = ["date >= ?", "date <= ?"]
    params: list = [start, end]
    if market:
        where.append("market = ?")
        params.append(market)
    records = db.query_rows("smart_money_action", where=" AND ".join(where),
                             params=tuple(params), order_by="", limit=0)
    spots = {str(r.get("code")): r for r in db.query_rows("stock_spot", limit=0)}
    grouped: dict[str, dict] = {}
    for row in records:
        code = row.get("code")
        channel = row.get("channel")
        if not code or not channel:
            continue
        code = str(code)
        item = grouped.setdefault(code, {"code": code, "name": row.get("name") or code,
                                         "channels": {}, "unlock_flag": False,
                                         "unlock_as_of": None, "unlock_amount": None})
        item["name"] = item.get("name") or row.get("name") or code
        ch = item["channels"].setdefault(channel, {"daily": {}, "latest_date": None,
                                                     "positive": False, "net": None})
        date = str(row.get("date") or "")
        ch["latest_date"] = max(ch["latest_date"] or date, date)
        amount = _nan(row.get("amount")) or 0.0
        if channel in _AMOUNT_CHANNELS:
            ch["daily"][date] = ch["daily"].get(date, 0.0) + float(amount)
        elif channel == "高管增减持":
            action = str(row.get("action") or "")
            ch["positive"] = ch["positive"] or ("增持" in action)
        elif channel == "限售解禁":
            item["unlock_flag"] = True
            as_of = row.get("as_of") or date
            if not item["unlock_as_of"] or str(as_of) < str(item["unlock_as_of"]):
                item["unlock_as_of"] = str(as_of)
                item["unlock_amount"] = _nan(row.get("amount"))
    # 第一遍：每通道累计净额 + 成交额
    for code, item in grouped.items():
        turnover = _nan(spots.get(code, {}).get("turnover_amount")) or 0.0
        item["_turnover"] = turnover
        for channel, ch in item["channels"].items():
            if channel in _AMOUNT_CHANNELS:
                vals = [ch["daily"][d] for d in sorted(ch["daily"])]
                net = float(sum(vals))
                ch["net"] = _nan(net)
                ch["_intensity"] = _nan(net / turnover) if turnover and turnover > 0 else None
    # 每金额通道横截 rank-pct(跳过 low_liq code, 防失真强度污染分位)
    low_liq_codes = {c for c, it in grouped.items() if it["_turnover"] < min_turnover}
    ch_intensities: dict[str, dict] = {}
    for code, item in grouped.items():
        if code in low_liq_codes:
            continue
        for channel, ch in item["channels"].items():
            if channel in _AMOUNT_CHANNELS and ch.get("_intensity") is not None:
                ch_intensities.setdefault(channel, {})[code] = ch["_intensity"]
    channel_pct: dict[str, dict] = {}
    for channel, m in ch_intensities.items():
        rmap = _rank_pct_map(list(m.values()))
        channel_pct[channel] = {code: rmap[val] for code, val in m.items()}
    # 共振分求和(缺失通道记 0 → 覆盖通道越多自然加分)
    for code, item in grouped.items():
        item["_resonance_raw"] = sum(channel_pct[c].get(code, 0.0) for c in channel_pct)
    out = []
    for code, item in grouped.items():
        hits = 0
        cum_net = 0.0
        daily_net = 0.0
        streak_in, streak_out, accel = 0, 0, None
        data_dates = []
        mgmt_pos = item["channels"].get("高管增减持", {}).get("positive")
        for channel, ch in item["channels"].items():
            if channel in _AMOUNT_CHANNELS:
                vals = [ch["daily"][d] for d in sorted(ch["daily"])]
                net, si, so, ac = _radar_stats(vals)
                ch.update(daily_net=_nan(vals[-1] if vals else None),
                          cum_net=_nan(net), streak_inflow=si, streak_outflow=so,
                          margin_accel=_nan(ac), daily=[{"date": d, "amount": _nan(ch["daily"][d])}
                                                       for d in sorted(ch["daily"])],
                          positive=net > 0)
                if net > 0:
                    hits += 1
                cum_net += net
                if channel == "资金流":
                    daily_net, streak_in, streak_out, accel = (vals[-1] if vals else 0.0), si, so, ac
            if ch.get("latest_date"):
                data_dates.append(ch["latest_date"])
        if mgmt_pos:
            hits += 1
        turnover = item["_turnover"]
        intensity = round(cum_net / turnover, 4) if turnover and turnover != 0 else None
        low_liq = code in low_liq_codes
        resonance = None
        if not low_liq:
            resonance = round(item["_resonance_raw"] + (0.5 if mgmt_pos else 0.0), 4)
        item.update(channel_hits=hits, daily_net=_nan(daily_net), cum_net=_nan(cum_net),
                    streak_inflow=streak_in, streak_outflow=streak_out,
                    margin_accel=_nan(accel), net_intensity=intensity,
                    resonance=resonance, low_liq=low_liq,
                    data_asof=max(data_dates) if data_dates else None)
        out.append(item)
    out.sort(key=lambda x: (x.get("resonance") is not None,
                            x.get("resonance") if x.get("resonance") is not None else -1e18,
                            x.get("net_intensity") if x.get("net_intensity") is not None else -1e18,
                            x.get("cum_net") or 0), reverse=True)
    result = {"rows": out[:max(int(limit), 0)] if limit else out, "total": min(len(out), limit) if limit else len(out),
              "date": end, "days": days, "market": market}
    _RADAR_CACHE[key] = (now, result)
    return result


def radar_resonance_for(codes: list[str], days: int = 5) -> dict[str, dict]:
    """候选集共振触发原语（spec 2026-09-16）。复用 radar() 30s 缓存，limit=0
    全量后按 code 字典匹配候选集，不触网不新增表。

    返回 {code: {in_count, out_count, mgmt_confirm, has_data, low_liq, asof}}：
    - in_count/out_count (0-3)：金额通道[资金流/龙虎榜/北向]里累计净额同向且
      intensity=net/turnover 绝对值 > 0.001 的通道数；
    - low_liq 股通道一律不计入（小分母 net/turnover 放大失真，强度地板挡不住）；
    - mgmt_confirm：高管增减持为增持方向（股数通道，单独标不并入 0-3）；
    - 无 smart_money_action 记录 → has_data=False，in/out_count=0 不触发。

    机械统计，非买卖信号。"""
    codes_s = [str(c) for c in codes]
    rad = radar(days=days, limit=0)
    rows = {str(r.get("code")): r for r in rad.get("rows", [])}
    out: dict[str, dict] = {}
    for c in codes_s:
        r = rows.get(c)
        if not r:
            out[c] = {"in_count": 0, "out_count": 0, "mgmt_confirm": False,
                      "has_data": False, "low_liq": False, "asof": None}
            continue
        low_liq = bool(r.get("low_liq"))
        in_count, out_count = 0, 0
        if not low_liq:
            turnover = _nan(r.get("_turnover")) or 0.0
            for ch_name in _AMOUNT_CHANNELS:
                ch = (r.get("channels") or {}).get(ch_name) or {}
                net = _nan(ch.get("net"))
                if net is None or turnover <= 0:
                    continue
                intensity = net / turnover
                if intensity > 0.001:
                    in_count += 1
                elif intensity < -0.001:
                    out_count += 1
        mgmt = (r.get("channels") or {}).get("高管增减持", {}) or {}
        out[c] = {"in_count": in_count, "out_count": out_count,
                  "mgmt_confirm": bool(mgmt.get("positive")), "has_data": True,
                  "low_liq": low_liq, "asof": r.get("data_asof")}
    return out


def summarize_by_code(rows: list[dict]) -> dict:
    """按 code 聚合主力动向行的纯函数（spec 2026-09-06 强度排序后端对照实现，
    不触网不查库；前端 code 视图 JS 聚合与此语义一致）。

    返回 {code: {code, name, n_channels, n_amount_channels, abs_amount,
    amount_intensity, n_positive, positive_ratio}}：
    - n_channels：全部通道覆盖数（含股数通道，只做计数不入金额比较）；
    - abs_amount：金额通道(龙虎榜/资金流/北向)净额合计的绝对值（元）；
    - amount_intensity：金额通道行 net_intensity 的最大值（最强净强度）；
      缺强度→None 不当 0（排序时应排在有强度行之后，展示 —）；
    - n_positive / positive_ratio：正向金额通道数 / 可用金额通道数，
      通道净额>0 计正向；无可用金额通道→None 非 0。
    机械统计，非买卖信号。"""
    out: dict[str, dict] = {}
    for r in rows or []:
        code = r.get("code")
        if not code:
            continue
        code = str(code)
        s = out.setdefault(code, {"code": code, "name": r.get("name"), "_ch": {}})
        if not s.get("name") and r.get("name"):
            s["name"] = r["name"]
        ch = r.get("channel")
        if not ch:
            continue
        d = s["_ch"].setdefault(ch, {"amt": 0.0, "has_amt": False, "ints": []})
        a = _nan(r.get("amount"))
        if a is not None:
            d["amt"] += a
            d["has_amt"] = True
        ni = _nan(r.get("net_intensity"))
        if ni is not None and ch not in _SHARES_CHANNELS:
            d["ints"].append(ni)
    for s in out.values():
        chs = s.pop("_ch")
        s["n_channels"] = len(chs)
        amt_chs = {k: v for k, v in chs.items() if k not in _SHARES_CHANNELS}
        avail = [v for v in amt_chs.values() if v["has_amt"]]
        s["n_amount_channels"] = len(avail)
        s["abs_amount"] = round(abs(sum(v["amt"] for v in avail)), 2)
        ints = [i for v in amt_chs.values() for i in v["ints"]]
        s["amount_intensity"] = round(max(ints), 4) if ints else None
        s["n_positive"] = sum(1 for v in avail if v["amt"] > 0)
        s["positive_ratio"] = (round(s["n_positive"] / len(avail), 4)
                               if avail else None)
    return out


def unlock_by_month(month: str | None = None, code: str | None = None) -> dict:
    """限售解禁按 as_of 月份查(channel=限售解禁)。
    month 形如 2026-07;不传取当月。code 非空则再按 code 过滤。as_of 升序。

    合规:主力动向观察清单,机械归类,非荐股非买卖信号。"""
    if not month:
        month = datetime.now().strftime("%Y-%m")
    where, params = ["channel = ?", "as_of LIKE ?"], ["限售解禁", f"{month}%"]
    if code:
        where.append("code = ?")
        params.append(code)
    rows = db.query_rows("smart_money_action", where=" AND ".join(where),
                         params=tuple(params), order_by="as_of ASC", limit=0)
    total_amt = 0.0
    for r in rows:
        a = r.get("amount")
        if a is not None:
            total_amt += a
    return {"rows": rows, "total": len(rows),
            "month": month, "total_amount": total_amt}


# ---------- 筹码分布(P1) ----------
# 复用 backtest.signals._uni_panels 取 stock_daily 的 close+amount，
# 不触网、不入库（进程内按需算）。合规：机械统计，非支撑/压力位预测。

def _nan(v):
    """转 float，NaN/异常→None（防 JSONResponse allow_nan=False 500）。"""
    if v is None:
        return None
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def _weighted_percentile(values, weights, qs):
    """加权分位（按权重累积定位）。values/weights 1D，已去 NaN。返回 qs 对应分位值。"""
    v = np.asarray(values, float)
    w = np.asarray(weights, float)
    m = ~np.isnan(v) & ~np.isnan(w) & (w > 0)
    v, w = v[m], w[m]
    if len(v) == 0:
        return [None] * len(qs)
    idx = np.argsort(v)
    v, w = v[idx], w[idx]
    cum = np.cumsum(w) / w.sum()
    out = []
    for q in qs:
        i = int(np.searchsorted(cum, q))
        i = min(max(i, 0), len(v) - 1)
        out.append(float(v[i]))
    return out


def _histogram(values, weights, bins=20):
    """等宽分箱直方图（price=箱中值/amount=箱内权重和/pct=占比）。"""
    v = np.asarray(values, float)
    w = np.asarray(weights, float)
    m = ~np.isnan(v) & ~np.isnan(w)
    v, w = v[m], w[m]
    if len(v) == 0:
        return []
    lo, hi = float(v.min()), float(v.max())
    total = float(w.sum())
    if lo == hi or total <= 0:
        return [{"price": round(lo, 2), "amount": round(total, 2), "pct": 1.0}]
    edges = np.linspace(lo, hi, bins + 1)
    idx = np.clip(np.digitize(v, edges) - 1, 0, bins - 1)
    out = []
    for i in range(bins):
        sel = idx == i
        a = float(w[sel].sum())
        out.append({"price": round(float((edges[i] + edges[i + 1]) / 2), 2),
                    "amount": round(a, 2),
                    "pct": round(a / total, 4) if total else 0.0})
    return out


def _chip_series(close_s, amount_s, window: int, spot: float):
    """滚动算近 len(close_s)-window 日每日的 (avg_cost, profit_ratio, chip_concentration)。
    返回 dict 列表按日期升序。close_s/amount_s 已对齐升序 Series。"""
    out = []
    arr_c = close_s.values.astype(float)
    arr_w = amount_s.reindex(close_s.index).values.astype(float) if amount_s is not None else None
    n = len(arr_c)
    for end in range(window, n + 1):
        c = arr_c[end - window:end]
        w = (arr_w[end - window:end] if arr_w is not None else np.ones(window))
        w = np.where(np.isnan(w) | (w < 0), 0.0, w)
        tot = float(w.sum())
        if tot <= 0:
            w = np.ones(window)
            tot = float(window)
        avg = float((c * w).sum() / tot)
        pr = float(w[c < spot].sum() / tot) if spot else None
        var = float((w * (c - avg) ** 2).sum() / tot)
        conc = (math.sqrt(var) / avg) if avg else None
        out.append({"avg_cost": avg, "profit_ratio": pr, "chip_concentration": conc})
    return out


def chip_distribution(code: str, window: int = 60,
                      spot_price: float | None = None) -> dict:
    """移动成交量加权成本分布（收盘价代理成交价）。

    依赖 stock_daily 历史(需先 /api/backtest/fetch 拉该 code)；无历史→need_history=True。
    返回 avg_cost(加权平均成本)/profit_ratio(获利盘比例)/loss_ratio(套牢盘比例)/
    chip_concentration(加权价格标准差/均价，越小越集中)/chip_range_90(90%筹码区间宽/均价)/
    distribution(分箱直方图)。spot 取值优先级:参数>stock_spot.latest_price>daily末值。

    合规:移动成本分布机械统计，非支撑位/压力位预测，非买卖信号。
    """
    from backtest.signals import _uni_panels
    base = {"code": code, "window": window, "need_history": False,
            "avg_cost": None, "profit_ratio": None, "loss_ratio": None,
            "chip_concentration": None, "chip_range_90": None,
            "distribution": [], "n_days": 0, "spot": None,
            "trend": {}, "spot_source": None}
    close, amount = _uni_panels("stock", [code])
    if close is None or close.empty or code not in close.columns:
        base["need_history"] = True
        return base
    sc = close[code].dropna().iloc[-window:]
    sa = None
    if amount is not None and code in amount.columns:
        sa = amount[code].dropna()
        common = sc.index.intersection(sa.index)
        if len(common):
            sc = sc.loc[common]
            sa = sa.loc[common]
        else:
            sa = None
    n = len(sc)
    base["n_days"] = n
    if n < 5:
        base["need_history"] = True
        return base
    c = sc.values.astype(float)
    if sa is not None:
        w = sa.reindex(sc.index).values.astype(float)
    else:
        w = np.ones(n)  # amount 缺失→等权降级
    w = np.where(np.isnan(w) | (w < 0), 0.0, w)
    total = float(w.sum())
    if total <= 0:
        w = np.ones(n)
        total = float(n)
    avg_cost = float((c * w).sum() / total)

    spot = _nan(spot_price)
    src = "param"
    if spot is None:
        sp = db.query_rows("stock_spot", where="code = ?",
                           params=(code,), limit=1)
        if sp and sp[0].get("latest_price") is not None:
            spot = _nan(sp[0]["latest_price"])
            src = "spot"
    if spot is None:
        spot = float(c[-1])
        src = "daily_close"

    profit_w = float(w[c < spot].sum())
    profit_ratio = profit_w / total
    var = float((w * (c - avg_cost) ** 2).sum() / total)
    chip_conc = (math.sqrt(var) / avg_cost) if avg_cost else None
    p05, p95 = _weighted_percentile(c, w, [0.05, 0.95])
    chip_range_90 = None
    if avg_cost and p05 is not None and p95 is not None:
        chip_range_90 = (p95 - p05) / avg_cost
    dist = _histogram(c, w, bins=20)
    # 筹码迁移趋势: 近20日每日 chip 指标序列
    trend = {}
    try:
        full_c = close[code].dropna()
        full_a = amount[code].dropna() if (amount is not None and code in amount.columns) else None
        common = full_c.index
        if full_a is not None:
            common = full_c.index.intersection(full_a.index)
            full_c = full_c.loc[common]
            full_a = full_a.loc[common]
        if len(full_c) > window + 5:
            ser = _chip_series(full_c, full_a, window, spot)
            if len(ser) >= 5:
                pr5 = [x["profit_ratio"] for x in ser[-5:] if x["profit_ratio"] is not None]
                pr20 = [x["profit_ratio"] for x in ser[-20:] if x["profit_ratio"] is not None]
                co5 = [x["chip_concentration"] for x in ser[-5:] if x["chip_concentration"] is not None]
                co20 = [x["chip_concentration"] for x in ser[-20:] if x["chip_concentration"] is not None]
                ac5 = [x["avg_cost"] for x in ser[-5:]]
                ac20 = [x["avg_cost"] for x in ser[-20:]]
                trend = {
                    "profit_ratio_5d": [round(v, 4) for v in pr5],
                    "profit_ratio_20d": [round(v, 4) for v in pr20],
                    "profit_ratio_delta": round(float(np.mean(pr5) - np.mean(pr20)), 4) if pr5 and pr20 else None,
                    "chip_concentration_delta": round(float(np.mean(co5) - np.mean(co20)), 4) if co5 and co20 else None,
                    "avg_cost_delta": round(float(np.mean(ac5) - np.mean(ac20)), 4) if ac5 and ac20 else None,
                }
    except Exception:
        pass
    return {**base,
            "avg_cost": round(avg_cost, 4),
            "profit_ratio": round(profit_ratio, 4),
            "loss_ratio": round(1 - profit_ratio, 4),
            "chip_concentration": round(chip_conc, 4) if chip_conc is not None else None,
            "chip_range_90": round(chip_range_90, 4) if chip_range_90 is not None else None,
            "distribution": dist,
            "trend": trend,
            "spot": round(spot, 4), "spot_source": src}


# ---------- 主力行为序列(P2) ----------
# 只读 smart_money_action，按 channel 聚合到 code-date 级，算连续性/边际。
# 合规:主力行为序列机械统计，非买卖信号。

def _streak(amounts: list[float]) -> tuple[int, int]:
    """连续末尾正/负天数。amounts 按日期升序。返回 (连续净流入日, 连续净流出日)。"""
    if not amounts:
        return 0, 0
    last = amounts[-1]
    if last > 0:
        s = 0
        for a in reversed(amounts):
            if a > 0:
                s += 1
            else:
                break
        return s, 0
    if last < 0:
        s = 0
        for a in reversed(amounts):
            if a < 0:
                s += 1
            else:
                break
        return 0, s
    return 0, 0


# ---------- finshare 熔断(对齐 buffett.akshare_blocked 模式) ----------
# finshare get_money_flow_stock 走 eastmoney,出口 IP 被封时每只 ~7-15s
# 重试+cooldown。quality._enrich_main_behavior 对主清单 top20 逐个调
# main_force_phase→behavior_series→_finshare_fund_flow_series,累计
# 140-300s 致前端 90s AbortController 超时"TypeError: Failed to fetch"。
# 连续≥2 失败→熔断 10min,跳过按需补历史(DB 有资金流记录仍正常读,不受影响)。
_FS_FAILS = 0
_FS_BLOCKED_UNTIL = 0.0


def _finshare_blocked() -> bool:
    return _time_mod.time() < _FS_BLOCKED_UNTIL


def _note_fs_fetch(ok: bool) -> None:
    global _FS_FAILS, _FS_BLOCKED_UNTIL
    if ok:
        _FS_FAILS = 0
        return
    _FS_FAILS += 1
    if _FS_FAILS >= 2:
        _FS_BLOCKED_UNTIL = _time_mod.time() + 600  # 熔断 10min


def _finshare_fund_flow_series(code: str, days: int) -> dict | None:
    """finshare 个股资金流历史按需补（仅 behavior_series 表无资金流记录时调）。

    fs.get_money_flow_stock(code) 取主力净额(main_net,元)序列，截近 days 日。
    不走东财 push2 被封端点（实测可用）。finshare 未装/失败/空→None（上层保持
    原行为）。返回与 behavior_series channels 项同构 dict，附 source=finshare。
    熔断:连续≥2 失败→_FS_BLOCKED_UNTIL 10min 内秒返 None(避免 20 只×7-15s
    重试拖垮 quality 前端超时);成功归零。DB 有资金流记录的 code 不走此路。"""
    if _finshare_blocked():
        return None
    try:
        import finshare as fs
    except Exception:
        return None
    try:
        df = fs.get_money_flow_stock(code)
    except Exception:
        _note_fs_fetch(False)
        return None
    if df is None or getattr(df, "empty", True) or "main_net" not in df.columns:
        _note_fs_fetch(False)  # 空/异常结果亦计失败(eastmoney 被封常快速返空)
        return None
    if "trade_time" not in df.columns:
        _note_fs_fetch(False)
        return None
    _note_fs_fetch(True)  # 成功重置熔断计数
    dates = [sm_data._norm_date(v) for v in df["trade_time"].tolist()]
    amounts = []
    for x in df["main_net"].tolist():
        if x is None:
            continue
        try:
            f = float(x)
        except (TypeError, ValueError):
            continue
        if not math.isnan(f):
            amounts.append(f)
    pairs = [(d, a) for d, a in zip(dates, amounts) if d]
    if not pairs:
        return None
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    pairs = [(d, a) for d, a in pairs if d >= cutoff]
    if not pairs:
        return None
    pairs.sort(key=lambda x: x[0])
    dts = [p[0] for p in pairs]
    amts = [p[1] for p in pairs]
    si, so = _streak(amts)
    cum = float(sum(amts))
    accel = None
    if len(amts) >= 5:
        recent5 = float(np.mean(amts[-5:]))
        base_avg = (float(np.mean(amts[-20:])) if len(amts) >= 20
                    else float(np.mean(amts)))
        accel = recent5 - base_avg
    return {"streak_inflow": si, "streak_outflow": so,
            "cum_inflow": round(cum, 2),
            "margin_accel": round(accel, 2) if accel is not None else None,
            "daily": [{"date": d, "amount": round(a, 2)} for d, a in zip(dts, amts)],
            "n_days": len(amts), "source": "finshare"}


def behavior_series(code: str, days: int = 30) -> dict:
    """主力行为时间序列(多通道)。

    查 smart_money_action 近 days 日，按 channel(资金流/北向/龙虎榜) 聚合到
    code-date 级(amount 求和)，算:连续净流入/流出天数、累计净额、边际加速
    (近5日均额-近20日均额，>0 加速)、daily 序列。顶层取资金流口径。
    **资金流通道表无记录(停摆/该股未采集)时，按需调 finshare get_money_flow_stock
    补主力净额历史序列(不走东财被封端点,标 source=finshare)；finshare 不可用
    则该通道空。**

    合规:主力行为序列机械统计，非买卖信号，盈亏自负。
    """
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    base = {"code": code, "days": days, "channels": {},
            "streak_inflow": None, "streak_outflow": None,
            "cum_inflow": None, "margin_accel": None, "daily": [],
            "note": ""}
    rows = db.query_rows("smart_money_action",
                        where="code = ? AND date >= ?",
                        params=(code, since),
                        order_by="date ASC", limit=0)
    for ch in ("资金流", "北向", "龙虎榜"):
        ch_rows = [r for r in rows if r.get("channel") == ch]
        if not ch_rows:
            continue
        by_date: dict[str, float] = {}
        for r in ch_rows:
            d = r.get("date")
            if not d:
                continue
            a = r.get("amount") or 0.0
            by_date[d] = by_date.get(d, 0.0) + float(a)
        dates_sorted = sorted(by_date.keys())
        amounts = [by_date[d] for d in dates_sorted]
        si, so = _streak(amounts)
        cum = float(sum(amounts))
        accel = None
        if len(amounts) >= 5:
            recent5 = float(np.mean(amounts[-5:]))
            base_avg = float(np.mean(amounts[-20:])) if len(amounts) >= 20 else float(np.mean(amounts))
            accel = recent5 - base_avg
        base["channels"][ch] = {
            "streak_inflow": si, "streak_outflow": so,
            "cum_inflow": round(cum, 2),
            "margin_accel": round(accel, 2) if accel is not None else None,
            "daily": [{"date": d, "amount": round(by_date[d], 2)} for d in dates_sorted],
            "n_days": len(amounts),
        }
    # 资金流通道表无记录 → finshare 按需补(不走东财被封端点,实测可用)
    if "资金流" not in base["channels"]:
        ff_fs = _finshare_fund_flow_series(code, days)
        if ff_fs:
            base["channels"]["资金流"] = ff_fs
            # 落库缓存(标 source=finshare): 下次同 code 直接 DB 读避免重拉。
            # 与 collect_fund_flow 当日行同 channel/actor，UNIQUE upsert 覆盖
            # 历史日期不冲突；raw.source 区分来源。属 behavior 按需触发的写，
            # 非 refresh 全量(单股单次)，与"不进 refresh 避免 5200 次调用"一致。
            try:
                recs = [sm_data._rec(d["date"], code, None, "股票",
                                     "资金流", "主力资金", "净买入",
                                     d.get("amount"),
                                     raw={"source": "finshare",
                                          "净额(元)": d.get("amount")})
                        for d in ff_fs.get("daily", [])]
                if recs:
                    db.upsert_rows("smart_money_action", recs)
            except Exception:
                pass
    # 顶层取资金流口径(最全每日序列)
    ff = base["channels"].get("资金流", {})
    base["streak_inflow"] = ff.get("streak_inflow")
    base["streak_outflow"] = ff.get("streak_outflow")
    base["cum_inflow"] = ff.get("cum_inflow")
    base["margin_accel"] = ff.get("margin_accel")
    base["daily"] = ff.get("daily", [])
    if not base["channels"]:   # 表空 + finshare 皆无 → 诚实提示
        base["note"] = "无主力动向记录(需先 /api/smart-money/refresh 采集,或该股无finshare资金流历史)"
    return base


def _behavior_batch(codes: list[str], days: int = 30) -> dict[str, dict]:
    """批量行为序列(供 quality 口径3)：**一次**查 smart_money_action since days 前，
    按 code×channel 聚合算 streak_inflow/outflow/margin_accel/北向cum。

    与 behavior_series 的区别：① 一次 DB 查询服务多个 code(批量)；② 不调 finshare
    回退(批量场景，缺记录→对应字段 None，不触网)；③ 不返 daily/顶层 channels，仅返
    口径3 所需 4 个标量。

    合规:主力行为序列机械统计，非买卖信号，盈亏自负。
    """
    out: dict[str, dict] = {c: {
        "streak_inflow": None, "streak_outflow": None,
        "cum_inflow": None, "margin_accel": None, "north_cum": None,
    } for c in codes}
    if not codes:
        return out
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = db.query_rows("smart_money_action",
                        where="date >= ?",
                        params=(since,),
                        order_by="date ASC", limit=0)
    # code×channel→{date: amount}
    grid: dict[str, dict[str, dict[str, float]]] = {}
    for r in rows:
        c = r.get("code")
        if c not in out:
            continue
        ch = r.get("channel")
        d = r.get("date")
        if not ch or not d:
            continue
        a = r.get("amount") or 0.0
        grid.setdefault(c, {}).setdefault(ch, {})
        grid[c][ch][d] = grid[c][ch].get(d, 0.0) + float(a)
    for c in codes:
        chans = grid.get(c, {})
        # 资金流口径:连续性 + 边际加速
        ff = chans.get("资金流")
        if ff:
            dates_sorted = sorted(ff.keys())
            amounts = [ff[d] for d in dates_sorted]
            si, so = _streak(amounts)
            out[c]["streak_inflow"] = si
            out[c]["streak_outflow"] = so
            out[c]["cum_inflow"] = round(float(sum(amounts)), 2)
            if len(amounts) >= 5:
                recent5 = float(np.mean(amounts[-5:]))
                base_avg = (float(np.mean(amounts[-20:]))
                            if len(amounts) >= 20 else float(np.mean(amounts)))
                out[c]["margin_accel"] = round(recent5 - base_avg, 2)
        # 北向口径:累计净额(聪明资金代理)
        nb = chans.get("北向")
        if nb:
            out[c]["north_cum"] = round(float(sum(nb.values())), 2)
    return out


# ---------------------------------------------------------------------------
# 主力阶段判定 main_force_phase (计分制4阶段+观望)
# 复用 behavior_series + chip_distribution + spot + _uni_panels, 零新数据源。
# 进程缓存30s(依赖日级数据, 避免高频重算 chip)。
# ---------------------------------------------------------------------------
import time as _time_mod  # noqa: E402
_PHASE_CACHE: dict = {}
_PHASE_TTL = 30.0

def _high60_pct(code: str) -> float | None:
    """latest_price 在近60日 close 的 [min,max] 区间分位(0-1)。无历史→None。"""
    try:
        from backtest.signals import _uni_panels
        close, _ = _uni_panels("stock", [code])
        if close is None or close.empty or code not in close.columns:
            return None
        s = close[code].dropna().iloc[-60:]
        if len(s) < 5:
            return None
        lo, hi = float(s.min()), float(s.max())
        sp = db.query_rows("stock_spot", where="code = ?", params=(code,), limit=1)
        lp = None
        if sp:
            lp = _nan(sp[0].get("latest_price"))
        if lp is None:
            lp = float(s.iloc[-1])
        if hi == lo:
            return 0.5
        return round(min(max((lp - lo) / (hi - lo), 0.0), 1.0), 4)
    except Exception:
        return None

def _turnover5_avg(code: str) -> float | None:
    """近5日成交额均值(元)。无历史→None。"""
    try:
        from backtest.signals import _uni_panels
        _, amount = _uni_panels("stock", [code])
        if amount is None or amount.empty or code not in amount.columns:
            return None
        s = amount[code].dropna().iloc[-5:]
        if s.empty:
            return None
        return float(s.mean())
    except Exception:
        return None

_PHASE_COND = {
    "出货": lambda i: [
        (i["streak_outflow"] or 0) >= 2,
        (i["profit_ratio"] is not None and i["profit_ratio"] > 0.8),
        (i["margin_accel"] is not None and i["margin_accel"] < 0),
        (i["high60_pct"] is not None and i["high60_pct"] > 0.8),
    ],
    "拉升": lambda i: [
        (i["streak_inflow"] or 0) >= 2,
        (i["change_pct"] is not None and i["change_pct"] > 3),
        i["_vol_surge"],
        (i["latest_price"] is not None and i["avg_cost"] is not None and i["latest_price"] > i["avg_cost"]),
    ],
    "吸筹": lambda i: [
        (i["streak_inflow"] or 0) >= 3,
        (i["cum_inflow"] is not None and i["cum_inflow"] > 0),
        (i["change_pct"] is not None and i["change_pct"] < 3),
        (i["profit_ratio"] is not None and i["profit_ratio"] < 0.85),
    ],
    "洗盘": lambda i: [
        (i["cum_inflow"] is not None and i["cum_inflow"] > 0),
        (i["margin_accel"] is not None and i["margin_accel"] < 0),
        (i["change_pct"] is not None and -5 < i["change_pct"] < -1),
    ],
}
_PHASE_RISK_ORDER = ["出货", "拉升", "洗盘", "吸筹"]  # 并列时保守优先

def main_force_phase(code: str, days: int = 30) -> dict:
    """主力阶段判定(计分制): 出货/拉升/吸筹/洗盘/观望。
    confidence=命中条件数/该阶段总条件数, 并列按风险优先级取保守。
    复用 behavior_series + chip_distribution + spot, 零新数据源。
    进程缓存30s(依赖日级数据, 避免高频重算 chip)。"""
    key = (str(code), days)
    now = _time_mod.time()
    hit = _PHASE_CACHE.get(key)
    if hit and now - hit[0] < _PHASE_TTL:
        return hit[1]
    bs = behavior_series(code, days)
    chip = chip_distribution(code, window=60)
    spot = db.query_rows("stock_spot", where="code = ?", params=(code,), limit=1)
    srow = spot[0] if spot else {}
    tnv5 = _turnover5_avg(code)
    tnv = _nan(srow.get("turnover_amount"))
    ind = {
        "streak_inflow": bs.get("streak_inflow"),
        "streak_outflow": bs.get("streak_outflow"),
        "cum_inflow": bs.get("cum_inflow"),
        "margin_accel": bs.get("margin_accel"),
        "profit_ratio": chip.get("profit_ratio"),
        "chip_concentration": chip.get("chip_concentration"),
        "avg_cost": chip.get("avg_cost"),
        "spot": chip.get("spot"),
        "change_pct": _nan(srow.get("change_pct")),
        "turnover_amount": tnv,
        "latest_price": _nan(srow.get("latest_price")),
        "high60_pct": _high60_pct(code),
        "tnv5_avg": tnv5,
        "_vol_surge": (tnv is not None and tnv5 is not None and tnv5 > 0 and tnv > tnv5 * 1.5),
    }
    best_phase, best_conf, best_trig = "观望", 0.0, []
    for ph in _PHASE_RISK_ORDER:  # 出货>拉升>洗盘>吸筹,并列时先迭代者胜=保守优先
        flags = _PHASE_COND[ph](ind)
        hits = sum(1 for f in flags if f)
        conf = hits / len(flags)
        trig = [f"条件{i+1}={'命中' if f else '未'}" for i, f in enumerate(flags)]
        if conf > best_conf:   # 严格大于:并列(==)保留先迭代者(出货),实现风险优先级
            best_conf, best_phase, best_trig = conf, ph, trig
    if best_conf <= 0.5:   # 需>50%置信度才出阶段,否则观望(低置信=观望)
        best_phase, best_conf, best_trig = "观望", 0.0, []
    name = srow.get("name") or code
    out = {"code": str(code), "name": name, "phase": best_phase,
           "confidence": round(best_conf, 4), "triggers": best_trig,
           "indicators": {k: _nan(v) for k, v in ind.items() if not k.startswith("_")},
           "ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}
    if best_phase == "观望" and best_conf == 0 and not any(ind.values()):
        out["note"] = "数据不足"
    _PHASE_CACHE[key] = (now, out)
    return out


def board_money_link(code: str) -> dict:
    """板块-个股资金联动: 该股所属板块在 sector_fund_flow 的净流入排名,
    及该股在板块内 net_intensity(主力净额/成交额) 的横截位置。
    只读 stock_spot/sector_fund_flow, 不触网。"""
    code = str(code)
    base = {"code": code, "board": None, "board_main_net_inflow": None,
            "board_rank": None, "board_pct": None,
            "intra_board_rank": None, "intra_board_pct": None,
            "board_5d_trend": [], "note": ""}
    spots = db.query_rows("stock_spot", limit=0)
    if not spots:
        base["note"] = "stock_spot 为空,先 /api/refresh"
        return base
    board = None
    for s in spots:
        if str(s.get("code")) == code:
            board = s.get("board")
            break
    if not board:
        base["note"] = "该股无 board 字段"
        return base
    base["board"] = board
    # 板块净流入排名
    sff = db.query_rows("sector_fund_flow",
                        where="sector_type = ? AND indicator = ?",
                        params=("行业", "今日"), limit=0)
    if sff:
        ranked = sorted(sff, key=lambda x: _nan(x.get("main_net_inflow")) or 0, reverse=True)
        names = [r.get("name") for r in ranked]
        if board in names:
            idx = names.index(board)
            base["board_rank"] = idx + 1
            base["board_pct"] = round(1 - idx / max(len(names), 1), 4)
            base["board_main_net_inflow"] = _nan(ranked[idx].get("main_net_inflow"))
    # 板块内个股 net_intensity 横截(主力净额/成交额占比)
    # 注意:stock_spot 行的净额字段是 main_net_inflow,与 smart_money_action 的 amount 不同,
    # 故不复用 _attach_intensity(它读 amount 且会再查 stock_spot),直接内联算。
    intra = [s for s in spots if s.get("board") == board]
    def _ni(s):
        m = _nan(s.get("main_net_inflow"))
        t = _nan(s.get("turnover_amount"))
        return round(m / t, 4) if (m is not None and t and t != 0) else None
    intra_sorted = sorted(intra, key=lambda x: (_ni(x) if _ni(x) is not None else -1e18), reverse=True)
    codes_in = [str(x.get("code")) for x in intra_sorted]
    if code in codes_in:
        ix = codes_in.index(code)
        base["intra_board_rank"] = ix + 1
        base["intra_board_pct"] = round(1 - ix / max(len(codes_in), 1), 4)
    # 板块5日趋势
    sff5 = db.query_rows("sector_fund_flow",
                         where="sector_type = ? AND indicator = ? AND name = ?",
                         params=("行业", "5日", board), limit=0)
    base["board_5d_trend"] = [_nan(r.get("main_net_inflow")) for r in sff5]
    return base


# ------------------------------------------------------------------
# 席位胜率（Task 4）
# ------------------------------------------------------------------

def _fwd_ret(close_s, date_str: str, k: int) -> float | None:
    """date_str 当日 close -> k 日后 close 收益率。不足→None。close_s 升序 Series。"""
    try:
        idx = pd.to_datetime(close_s.index)
        target = pd.to_datetime(date_str)
        pos = idx.get_loc(target) if target in idx else None
        if pos is None:
            # 最近一天
            mask = idx <= target
            if not mask.any():
                return None
            pos = int(mask.sum()) - 1
        if pos + k >= len(close_s):
            return None
        c0 = float(close_s.iloc[pos])
        c1 = float(close_s.iloc[pos + k])
        # c0==0 除零; NaN(停牌日 reindex 产生)经 isfinite 拦截——float('nan')
        # truthy 致旧 `if c0` 失守,NaN 传至 np.median/JSONResponse(allow_nan=False)→500
        if not c0 or not np.isfinite(c0) or not np.isfinite(c1):
            return None
        return round(c1 / c0 - 1, 4)
    except Exception:
        return None


def seat_winrate(actor: str, k: int = 5, days: int = 180) -> dict:
    """席位胜率: 该 actor(或'国家队'展开) 近 days 日龙虎榜上榜个股,
    前视 k 日收益的中位数+胜率(正占比)。多 k(5/10/20)。
    依赖 smart_money_action 历史龙虎榜(需先跑 scripts/backfill_lhb_history.py)
    + stock_daily 前视(需先 /api/backtest/fetch)。历史统计事实非预测。"""
    actor = actor or ""
    out = {"actor": actor, "samples": 0, "by_k": {}, "recent": [], "note": ""}
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    if actor == _NATIONAL_TEAM_KEYWORD:
        keys = _expand_national_team() or [actor]
    else:
        keys = [actor]
    rows = []
    for key in keys:
        rows += db.query_rows("smart_money_action",
                              where="channel = ? AND actor LIKE ? AND date >= ?",
                              params=("龙虎榜", f"%{key}%", since),
                              order_by="date DESC", limit=0)
    # 去重 (code,date)
    seen = set()
    pairs = []
    for r in rows:
        key = (str(r.get("code")), str(r.get("date")))
        if key in seen or not r.get("code"):
            continue
        seen.add(key)
        pairs.append({"code": str(r["code"]), "date": str(r.get("date")),
                      "name": r.get("name"), "amount": _nan(r.get("amount"))})
    if not pairs:
        out["note"] = "无龙虎榜历史(先跑 scripts/backfill_lhb_history.py)"
        return out
    from backtest.signals import _uni_panels
    close, _ = _uni_panels("stock", list({p["code"] for p in pairs}))
    for kx in (5, 10, 20):
        rets = []
        for p in pairs:
            if close is None or p["code"] not in close.columns:
                continue
            r = _fwd_ret(close[p["code"]], p["date"], kx)
            if r is not None:
                rets.append(r)
        if rets:
            out["by_k"][str(kx)] = {
                "median_ret": round(float(np.median(rets)), 4),
                "win_rate": round(sum(1 for x in rets if x > 0) / len(rets), 4),
                "n": len(rets)}
    out["samples"] = max((v.get("n", 0) for v in out["by_k"].values()), default=0)
    # 近5次明细(k=5)
    for p in pairs[:5]:
        if close is not None and p["code"] in close.columns:
            r = _fwd_ret(close[p["code"]], p["date"], 5)
            out["recent"].append({**p, "ret_k5": r})
    return out

