# -*- coding: utf-8 -*-
"""优质选股筛选编排层：五口径分位 + 共振层 + 组合层。

合规：多口径共振机械排序观察清单，非荐股非买卖信号，不承诺收益。
      resonance 是"多口径同靠前"事实陈述，非收益预测/推荐强度。
      权重默认等权，不预设风格。
不新增表/采集源：复用 stock_spot/etf_spot/*_daily/smart_money_action，
      因子源(buffett/signals/smart_money/candidates)只读结果，不改。
"""
from __future__ import annotations

import numpy as np
import datetime as _dt
import pandas as pd

from data import calendar as market_calendar
from data import db

_SPOT_TABLE = {"stock": "stock_spot", "etf": "etf_spot"}
_CAND_DISCLAIMER = ("多口径共振机械排序观察清单，非荐股非买卖信号，"
                    "不构成投资建议、不承诺收益。盘口微结构为实时供求机械观察，"
                    "非买卖信号；A/B 收盘后失效。市场有风险，盈亏自负。")
# 结果级缓存：盘中 30s TTL（盘口精排需高频刷新），盘后 4h（数据日更，2026-12-21
# 由 5min 拉长——实测默认参数冷算 ~97s，5min 过期即整轮重算是 /api/quality
# 首开/审核"无法加载完整数据"主因之一）。过期旧结果经 _swr_stale 秒回+后台重算。
_RESULT_CACHE: dict = {}
_RESULT_TTL = 4 * 3600.0  # 秒(盘后)
_REFRESH_INFLIGHT: set = set()  # SWR 后台重算在途守卫(key 集)
_STALE_NOTE = "stale(缓存已过期,后台重算中,以下为上次计算结果)"
_RADAR_MEMO: dict = {}
_RADAR_TTL = 60.0
_SHORTLIST_MEMO: dict = {}
_SHORTLIST_TTL = 60.0


def _swr_stale(key, params) -> "dict | None":
    """stale-while-revalidate(2026-12-21)：TTL 过期但有旧缓存时秒回旧结果
    (标注 result_cache 诚实披露)，并起 daemon 线程用原参数重算刷新缓存——
    重算线程重入 quality_rank 时 key 已在 inflight → 落到同步重算不走 SWR。
    返回标注副本 dict；无旧缓存返 None。后台失败不抛(自担,下次请求再触发)，
    inflight 守卫防多请求叠加重复重算线程。仅缓存层行为，不改结果语义。"""
    hit = _RESULT_CACHE.get(key)
    if hit is None:
        return None
    out = dict(hit[1])
    out["result_cache"] = _STALE_NOTE
    if key in _REFRESH_INFLIGHT:
        return out

    def _bg():
        try:
            quality_rank(**params)
        except Exception:
            pass
        finally:
            _REFRESH_INFLIGHT.discard(key)

    import threading as _th
    _REFRESH_INFLIGHT.add(key)
    _th.Thread(target=_bg, daemon=True, name="quality-swr-refresh").start()
    return out


def _radar_for(codes, days):
    import time as _time
    key = (tuple(sorted(set(str(c) for c in codes))), int(days))
    hit = _RADAR_MEMO.get(key)
    if hit and _time.time() - hit[0] < _RADAR_TTL:
        return hit[1]
    from screener import smart_money as _sm
    res = _sm.radar_resonance_for(list(key[0]), days=days)
    _RADAR_MEMO[key] = (_time.time(), res)
    return res


def _shortlist_codes(codes, min_turnover=5e8, k=80):
    import time as _time
    key = (float(min_turnover), int(k))
    hit = _SHORTLIST_MEMO.get(key)
    now = _time.time()
    if hit and now - hit[0] < _SHORTLIST_TTL:
        sl = hit[1]
    else:
        try:
            import backtest.buffett as _bb
            sl = set(_bb.shortlist_by_turnover(min_turnover=min_turnover, k=k))
        except Exception:
            sl = set(codes)
        _SHORTLIST_MEMO[key] = (now, sl)
    return [c for c in codes if c in sl] or list(codes)
# B3 事件催化权重并入精排排序的关键系数(2026-09-20)：
#   event_weight 经风格×时效调制可能 >1(放大分支×1.5)，需缩放到与 policy_hit/style_hit
#   (0.05/0.03 量级)可比才进 _final；无事件 → 0，现有排序完全不变(零破坏)。
_EVENT_SORT_FACTOR = 0.02    # 命中事件 max(weight) × 此系数 → 排序加成
_EVENT_SORT_CAP = 2.0        # 事件权重计入排序的上限(防超强单事件过度失真)
# B1 宏观风格因子覆盖率门槛：macro_style 可用因子权重占比 < 此值(弱证据,如只剩 pe_pct)
#   → 不以其风格塑造精排排序,退化为静态加成。防单因子独唱误导板块加成。
_STYLE_MIN_COVERAGE = 0.5
# 主路径新政加成(2026-09-21)硬墙钟：refine skip/超时降级分支也跑板块反查+政策加成，
#   但死网络下同精排尾段套墙钟——超时返 None 保留原主清单，不拖垮主请求。
_POLICY_DEADLINE = 20.0       # 秒
_POLICY_INFLIGHT_TS = None    # 主路径新政尾段在途守卫(独立于精排尾段 _TAIL_INFLIGHT_TS)


def _macro_style_ctx() -> tuple:
    """宏观风格+时效锚：market_daily 最新行 → macro_style 状态机 → (style, as_of)。

    market.latest() 空(市场温度表无数据)→ (None,None) 退化为静态加成,兼容旧行为；
    coverage<阈值(可用因子权重占比不足)→ 弱证据风格不塑造排序,退化静态。不触网不崩。"""
    style, as_of = None, None
    try:
        import data.market as _mk
        from screener.macro_style import macro_style as _ms
        _mkt = _mk.latest()
        _st = _ms(_mkt) if _mkt else None
        if _st and (_st.get("coverage") or 0.0) >= _STYLE_MIN_COVERAGE:
            style, as_of = _st, (_mkt.get("date") if _mkt else None)
    except Exception:
        pass  # 宏观风格/时效取不到不影响既有加成
    return style, as_of

# B3 穿透: code → 共振横截分位(供 smart_money 清单作 quality 上下文标注,
#   只读不进排序;不重跑 buffett)。universe==stock 且 main 非空时刷新。
_RES_PCT_INDEX: dict[str, float] = {}
# 共振默认经验权重(因子有效性先验,非 IC 校准,可被 weights/resonance_mode 覆盖)：
# 口径2 价值质量/5 景气(高持久) > 口径1 风险调整 > 口径4 多信号 > 口径3 资金流(最噪声)。
# 加权均值不要求和归一(wsum/wtot 已处理)。
_DEFAULT_DIM_WEIGHTS = {1: 1.0, 2: 1.3, 3: 0.6, 4: 0.7, 5: 1.3}

ETF_BENCHMARK_MAP = {
    "510300": "sh000300", "510310": "sh000300", "510160": "sh000300",
    "510050": "sh000016", "510500": "sh000905", "588000": "sh000688",
    "512100": "sh000852", "159915": "sz399006",
}


def _is_in_session(now: "_dt.datetime | None" = None) -> bool:
    """best-effort 判 A 股交易时段（工作日 9:30-11:30 / 13:00-15:00）。

    收敛到 data/calendar.is_market_session（含法定节假日历）；节假日误判盘中时
    get_quote 返回收盘盘口，上层降级为盘后语义，不崩。now=None 取当前本地时间；
    测试可注入 mock datetime。"""
    return market_calendar.is_market_session(now)


# ------------------------------------------------------------------
# 数据可信度 / 硬质量门槛 / 风险惩罚（spec 2026-09-05 §3-5）
# 纯函数，不触网。缺失 vs 负面严格区分：缺失降可信度，负面触发门槛/惩罚。
# ------------------------------------------------------------------
_CONF_WEIGHTS = {"spot": .15, "history": .25, "fundamental": .30,
                 "flow": .20, "research": .10}


def _data_confidence(code, spot_row, close, dim_scores,
                     behavior_days=0, fundamental_ok=None,
                     research_count=None, universe="stock",
                     n_hist: int | None = None) -> dict:
    """逐标的数据可信度：spot/history/fundamental/flow/research 五组件加权。
    返回 {score, level, components, warnings}。不适用组件记 None 并从分母排除。
    high>=.75 / medium>=.50 / low<.50。fundamental/research 对 ETF 为 None。
    dim_scores 用于标注依赖该组件的口径是否可用（写 warning 用）。"""
    comps, warnings = {}, []
    # spot：代码/价格/成交额齐全为 1，否则 0（快照价格列是 latest_price）
    sp = spot_row or {}
    price = sp.get("latest_price")
    if price is None:
        price = sp.get("price")
    tr = sp.get("turnover_rate")
    comps["spot"] = 1.0 if (code and price is not None and tr is not None) else 0.0

    # history：有效交易日 <20→0 / 20-59→0.5 / >=60→1
    if n_hist is None:
        n_hist = 0
        if close is not None and code in getattr(close, "columns", []):
            n_hist = int(close[code].notna().sum())
    if n_hist >= 60:
        comps["history"] = 1.0
    elif n_hist >= 20:
        comps["history"] = 0.5
    else:
        comps["history"] = 0.0
        warnings.append("历史有效交易日不足20，口径1/4 可能不可用")

    # fundamental：个股有效财报=1 / spot 代理=0.5 / ETF 或不可用=None
    if universe == "etf" or fundamental_ok is None:
        comps["fundamental"] = None
    else:
        comps["fundamental"] = 1.0 if fundamental_ok else 0.5
        if not fundamental_ok:
            warnings.append("仅 spot 估值代理，非完整财报")

    # flow：>=3 行为日=1 / 1-2=0.5(spot当日) / 0=0
    if behavior_days >= 3:
        comps["flow"] = 1.0
    elif behavior_days >= 1:
        comps["flow"] = 0.5
        warnings.append("资金流仅当日，可能为单日脉冲")
    else:
        comps["flow"] = 0.0
        warnings.append("无资金行为数据")

    # research：>=2 研报=1 / 1=0.5 / 0=0 / ETF 或不可用=None
    if universe == "etf" or research_count is None:
        comps["research"] = None
    else:
        comps["research"] = 1.0 if research_count >= 2 else (0.5 if research_count >= 1 else 0.0)

    # 加权平均 over 适用组件
    num = den = 0.0
    for k, w in _CONF_WEIGHTS.items():
        v = comps[k]
        if v is None:
            continue
        num += w * v
        den += w
    score = round((num / den) if den else 0.0, 4)  # 用 round 后值判 level，避免 0.4999→low 边界漂移
    if score >= .75:
        level = "high"
    elif score >= .50:
        level = "medium"
    else:
        level = "low"
    return {"score": score, "level": level,
            "components": comps, "warnings": warnings}


def _conf_inputs(universe, dim_status, ds, days):
    """从口径分位/状态粗粒度推断 _data_confidence 的输入标量。
    fundamental: ETF=None; spot 代理降级→False(0.5); 真实 buffett 且该 code 有分→True; 否则 None(不适用)。
    flow: 口径3 有分→days(视为有行为数据); 否则 0。
    research: ETF=None; 口径5 可用且该 code 有分→2; 口径5 可用但该 code 无分→0; 口径5 不可用→None。
    诚实粗粒度：不做额外网络调用，仅用既有分位结果。"""
    fundamental_ok = None
    if universe != "etf":
        st = str(dim_status.get("2", ""))
        if "spot估值代理" in st or st.startswith("ok(降级"):
            fundamental_ok = False
        elif st.startswith("ok") and ds.get(2) is not None:
            fundamental_ok = True
    behavior_days = days if ds.get(3) is not None else 0
    research_count = None
    if universe != "etf":
        if ds.get(5) is not None:
            research_count = 2
        elif str(dim_status.get("5", "")).startswith("ok"):
            research_count = 0
    return behavior_days, fundamental_ok, research_count


def _quality_gate(item, confidence, fundamental=None, behavior_days=0) -> dict:
    """硬质量门槛。返回 {hard_pass, risk_flags, warnings}。
    财务红旗(商誉>30/负债>75/fcf<0.3)→hard_reject；低可信度→hard_reject；
    单日资金脉冲→risk_flag 但不硬拒(仅作风险惩罚依据)。"""
    risk_flags, warnings = [], []
    fnd = fundamental or {}
    if fnd.get("goodwill_to_equity_pct") and fnd["goodwill_to_equity_pct"] > 30:
        risk_flags.append("商誉占比过高")
    if fnd.get("debt_ratio_latest") is not None and fnd["debt_ratio_latest"] > 75:
        risk_flags.append("高负债率")
    if fnd.get("fcf_to_netincome") is not None and fnd["fcf_to_netincome"] < 0.3:
        risk_flags.append("弱FCF")
    hard_flags = list(risk_flags)
    if behavior_days == 1:
        risk_flags.append("资金脉冲(仅单日)")
        warnings.append("资金流仅1日，不得单独作资金质量依据")
    hard_pass = not hard_flags and confidence.get("level") != "low"
    if confidence.get("level") == "low":
        warnings.append("低数据可信度")
    return {"hard_pass": bool(hard_pass), "risk_flags": risk_flags, "warnings": warnings}


_PENALTY_MAP = [("杠杆", 1.5), ("FCF", 1.5), ("波动", 2.0), ("脉冲", 1.0),
                ("主力多通道净流出", 1.0)]


def _risk_penalty(item, gate, dim_scores) -> float:
    """按 gate 的 risk_flags 叠加惩罚，上限 5.0。hits/raw_resonance 不受影响。"""
    penalty = 0.0
    for kw, w in _PENALTY_MAP:
        if any(kw in f for f in gate.get("risk_flags", [])):
            penalty += w
    return min(penalty, 5.0)


def _confidence_multiplier(level) -> float:
    """可信度对共振分的缩放：high=1.0 / medium=.85 / low=.65。"""
    return {"high": 1.0, "medium": .85, "low": .65}.get(level, 1.0)


# 阻断严格合格的原因（risk_flags 仅诊断记录，不阻断——2026-09-05 语义：
# 单日资金脉冲等 risk_flag 是惩罚依据非硬拒，惩罚已体现在 adjusted_resonance）
_BLOCKING_REASONS = ("hard_gate", "confidence", "min_dims", "no_resonance")


def _strict_eligibility(hard_gate_pass, conf_score, min_confidence,
                        risk_flags, hits, eff_min_dims, resonance_raw):
    """严格合格判定（spec 2026-09-06）。返回 (eligibility, exclusion_reasons)。

    原因按确定性顺序：hard_gate → confidence → risk_flags → min_dims →
    no_resonance。eligibility 仅由 _BLOCKING_REASONS 决定；risk_flags
    出现在原因列表中供诊断展示，但不影响合格。"""
    reasons = []
    if not hard_gate_pass:
        reasons.append("hard_gate")
    if (_to_float(conf_score) or 0) < min_confidence:
        reasons.append("confidence")
    if risk_flags:
        reasons.append("risk_flags")
    if hits < eff_min_dims:
        reasons.append("min_dims")
    if resonance_raw is None:
        reasons.append("no_resonance")
    eligible = not any(r in _BLOCKING_REASONS for r in reasons)
    return bool(eligible), reasons


def _refine_by_quote(pool: list, df_spot, in_session: bool):
    """对小名单 get_quote 取盘口，算 A 流动性深度(+综合分重排) + B/C raw 展示。
    B/C 方向不进排序（合规：方向=择时信号非质量）。
    返回 (pool, refine_status, quote_by_code)。pool 原地附加 quote 字段。
    盘中：按 _refine_score=0.6*resonance_pct+0.4*liquidity_pct 重排。
    盘后：A/B=None + note，仅 C 全天内外盘，不重排。
    get_quote 失败：refine_status=err，pool 不变。"""
    import math
    from data import pytdx_client
    codes = [str(it.get("code")) for it in pool]
    try:
        quotes = {str(q.get("code")): q for q in pytdx_client.get_quote(codes)}
    except Exception:
        return pool, "err:通达信不可用,跳过精排", {}
    if not quotes:
        return pool, "err:通达信不可用,跳过精排", {}

    depths, brs, iors = {}, {}, {}
    for c in codes:
        q = quotes.get(c) or {}
        bv = [q.get(f"bid_vol{i}") for i in range(1, 6)]
        av = [q.get(f"ask_vol{i}") for i in range(1, 6)]
        bid_sum = sum((x or 0) for x in bv)
        ask_sum = sum((x or 0) for x in av)
        tot = bid_sum + ask_sum
        depths[c] = math.log(tot) if tot > 0 else None
        brs[c] = (bid_sum / tot) if tot > 0 else None
        b_vol = q.get("b_vol")
        s_vol = q.get("s_vol")
        iors[c] = (b_vol / s_vol) if (b_vol and s_vol and s_vol != 0) else None

    def _quote_dict(c):
        lp = lpct.get(c) if in_session else None
        return {
            "liquidity_depth": _to_float(depths.get(c)) if in_session else None,
            "bid_ask_ratio": _to_float(brs.get(c)) if in_session else None,
            "inner_outer_ratio": _to_float(iors.get(c)),
            "liquidity_pct": _to_float(lp) if in_session else None,
            "in_session": in_session,
            **({} if in_session else {"note": "收盘挂单,A/B失效"}),
        }

    lpct = {}
    if in_session:
        ds = pd.Series({c: depths[c] for c in codes if depths.get(c) is not None})
        lpct = _to_pct(ds).to_dict() if not ds.empty else {}
        rs = pd.Series({str(it.get("code")): it.get("resonance") or 0 for it in pool})
        rpct = _to_pct(rs).to_dict() if not rs.empty else {}
        for it in pool:
            c = str(it.get("code"))
            lp = lpct.get(c, 0.0)
            rp = rpct.get(c, 0.0)
            it["_refine_score"] = 0.6 * _to_float(rp) + 0.4 * _to_float(lp)
            it["quote"] = _quote_dict(c)
        pool.sort(key=lambda x: x.get("_refine_score") or 0.0, reverse=True)
    else:
        for it in pool:
            it["quote"] = _quote_dict(str(it.get("code")))

    status = "ok(盘中)" if in_session else "ok(盘后,仅C展示)"
    return pool, status, {c: _quote_dict(c) for c in codes}


# 网络尾段(盘口 get_quote + 板块成分股反查)硬墙钟超时(秒)。死网络上 pytdx 会逐个走完
# 5 台服务器池(_TIMEOUT=8×5≈40s)、板块降级再逐板块走 THS(每页 requests timeout=15)，
# 只靠 try/except 捕不住"慢而不报错"的挂起 → 冷缓存 quality_rank 总耗时能远超客户端
# 120s/150s 双 abort。此 deadline 保证尾段超时即降级返回未精排主清单，后端必在
# buffett(≤40s)+尾段(≤25s)+其他(≤20s)≈85s 内返回，先于客户端超时。
_REFINE_TAIL_DEADLINE = 25.0

# 网络尾段跳过的已耗预算阈值(秒)：_dim_scores 后若 buffett/DB 已耗超过它，直接跳过
# 网络尾段(盘口+板块反查)，给尾段+组合+行为富集留出安全余量，把总耗时上界压稳(<120s)。
_TAIL_SKIP_ELAPSED = 60.0

# 尾线程在途开始时间戳(monotonic)。None=无尾线程在途。死网络窗口尾段超时后僵尸线程仍在
# 后台占 pytdx 锁，此标记让后续调用不再重复 spawn 尾线程，堵死多请求各起僵尸线程叠加的窗口。
_TAIL_INFLIGHT_TS: float | None = None


def _refine_tail_body(pool, df, in_session, refine_pool, limit):
    """盘口精排 + 行业景气加成尾段(将被 daemon 线程线程中调用)。
    返回 (main, refine_status, quote_by_code)。各步失败诚实降级不崩。"""
    pool, refine_status, quote_by_code = _refine_by_quote(
        pool, df, in_session=in_session)
    main = pool  # 精排池至少取 limit 只(limit>refine_pool 时不静默截断)

    # 行业景气加成层(sector-heat)：资金+政策命中作排序上下文，不改共振签名。
    # 反查只传"被评分板块"(sector_fund_flow行业今日 ∩ industry_board 名)，
    # 有界单次调用，避免全板块 board_stocks 网络回退风暴。失败诚实降级。
    try:
        import data.db as _db
        from screener import nextday as _nd
        ff = _db.query_rows("sector_fund_flow",
                            where="sector_type='行业' AND indicator='今日'",
                            order_by="", limit=0) or []
        br = _db.query_rows("industry_board", order_by="", limit=0) or []
        ff_names = {str(r.get("name")) for r in ff if r.get("name")}
        scored = [str(r.get("name")) for r in br
                  if r.get("name") and str(r.get("name")) in ff_names]
        mm = {}
        if scored:
            mm = {b: set(c) for b, c in _nd._board_members_batch(scored).items()}
        # B2+B3 宏观风格调制：market_daily 最新行 → macro_style 状态机 →
        #   动态调制板块政策/风格加成(B2)与事件催化权重(B3,以 market.date 作事件时效锚)。
        #   market.latest() 空(市场温度表无数据)→ style/as_of=None 退化为静态加成,兼容旧行为。
        #   coverage<阈值(可用因子权重占比不足,如只剩 pe_pct 单因子)→ 弱证据风格不塑造排序,退化为静态加成。
        style, as_of = _macro_style_ctx()
        pool = _apply_sector_heat(pool, ff, br, mm, in_session=in_session,
                                  style=style, as_of=as_of)
        main = pool
    except Exception:
        pass  # 景气加成失败不影响既有精排结果(诚实降级)
    return main, refine_status, quote_by_code


def _run_refine_tail(pool, df, in_session, refine_pool, limit):
    """在 daemon 线程跑尾段 + `_REFINE_TAIL_DEADLINE` 墙钟硬超时。
    死网络挂起(慢而不抛异常)也在此返回：超时返 None → 调用方保留未精排主清单并降级。
    尾段正常完成(含内部各步降级)返 (main, refine_status, quote_by_code)。
    超时后 daemon 线程继续在后台自担(pytdx _lock 可能一直被僵尸占着,后续请求 acquire
    timeout=8 即降级,不影响主请求返回)。与 board_stocks._fetch_constituents_em_timed 同范式。
    在途守卫：`_TAIL_INFLIGHT_TS` 有在途线程时不再重复 spawn——神经网络慢/死网络窗口
    多请求各自起尾线程会叠加抢 pytdx 锁，此标记把并发尾线程压到 1，重复调用立即降级不叠加。"""
    import queue as _q
    import threading as _th
    import time as _time
    global _TAIL_INFLIGHT_TS
    if _TAIL_INFLIGHT_TS is not None:
        # 已有尾线程在途(正常并发或死网络僵尸)：不重复 spawn，调用方保留未精排主清单降级
        return None
    _TAIL_INFLIGHT_TS = _time.monotonic()
    q: "_q.Queue" = _q.Queue()

    def _run():
        try:
            q.put(("ok", _refine_tail_body(pool, df, in_session, refine_pool, limit)))
        except Exception as e:  # noqa: BLE001
            q.put(("err", e))
        finally:
            global _TAIL_INFLIGHT_TS
            _TAIL_INFLIGHT_TS = None  # 线程结束(正常或僵尸跑完)才允许下一个尾线程

    _th.Thread(target=_run, daemon=True).start()
    try:
        kind, val = q.get(timeout=_REFINE_TAIL_DEADLINE)
    except _q.Empty:
        return None  # 尾段超时 → 调用方保留未精排清单,不在网络挂起上干等
    if kind == "ok":
        return val
    return None  # 尾段内部整体异常 → 保留未精排清单(与既有"精排失败不改清单"一致)


def _to_float(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    try:
        if pd.isna(f):
            return None
    except (TypeError, ValueError):
        pass
    return f


def _zscore(s: pd.Series) -> pd.Series:
    s = pd.to_numeric(s, errors="coerce")
    std = s.std(ddof=0)
    if std is None or pd.isna(std) or std == 0:
        return pd.Series(0.0, index=s.index)
    return (s - s.mean()) / std


def _to_pct(s: pd.Series) -> pd.Series:
    """横截分位 0-1（越大越好）。"""
    return s.rank(pct=True, method="average")


def _apply_sector_heat(pool: list, fund_flow: list, board_rows: list,
                       member_map: dict, in_session: bool, style: dict | None = None,
                       as_of: str | None = None) -> list:
    """行业景气加成重排(排序加成层，不改共振签名)。

    final = 0.6*res_pct + 0.2*liq_pct + 0.2*heat_pct + policy + style_hit + event_bonus  (盘中)
          = 0.8*res_pct + 0.2*heat_pct + policy + style_hit + event_bonus               (盘后)
    policy = attach_sector_heat 的动态政策加成(命中政策主题板块×风格调制)；
    style_hit = 风格方向加成(进攻主线 attack / 防御板块 defense，见 sector_heat.policy_addon)；
    event_bonus = 新政事件催化权重折算(该行命中事件 max(weight)×_EVENT_SORT_FACTOR 缩放)，
      无事件 → 0，现有排序完全不变。
    style(macro_style 返回 dict)缺省 → 退化为静态 policy_hit/0 风格加成，兼容旧行为。
    as_of(market.date,YYYY-MM-DD)透传 policy_events B3 事件催化权重时效锚；缺省→事件仅风格调制。
    liq_pct 取 _refine_by_quote 已算的 quote.liquidity_pct(纯流动性 pool 分位)，
    绝不用 _refine_score —— 它含 0.6*res，当 liq 代理会重复计入 res(0.72res)。
    仅作排序上下文，不预测板块；成员反查失败板块 → 不加成。
    """
    from screener import sector_heat as _sh
    _sh.attach_sector_heat(pool, fund_flow, board_rows, member_map,
                           style=style, as_of=as_of)
    rs = pd.Series({str(i.get("code")): _to_float(i.get("resonance")) or 0.0 for i in pool})
    rp = _to_pct(rs).to_dict() if not rs.empty else {}
    hs = pd.Series({str(i.get("code")): _to_float(i.get("sector_heat")) or 0.0 for i in pool})
    hp = _to_pct(hs).to_dict() if not hs.empty else {}
    for i in pool:
        c = str(i.get("code"))
        r = rp.get(c, 0.0)
        h = hp.get(c, 0.0)
        p = (_to_float(i.get("policy_hit")) or 0.0) + (_to_float(i.get("style_hit")) or 0.0)
        # B3 新政事件催化权重并入排序加成：取该行命中事件的 max(weight) 折算(小系数缩放)。
        # 仅作排序上下文，不进持久字段(_final 临时键)；无事件 → 0，现有排序完全不变。
        ev_bonus = 0.0
        for e in (i.get("policy_event") or []):
            w = _to_float(e.get("weight"))
            if w is not None and w > ev_bonus:
                ev_bonus = w
        if ev_bonus > 0.0:
            ev_bonus = min(ev_bonus, _EVENT_SORT_CAP) * _EVENT_SORT_FACTOR
        if in_session:
            liq = _to_float((i.get("quote") or {}).get("liquidity_pct")) or 0.0
            i["_final"] = 0.6 * r + 0.2 * liq + 0.2 * h + p + ev_bonus
        else:
            i["_final"] = 0.8 * r + 0.2 * h + p + ev_bonus
    pool.sort(key=lambda x: x.get("_final") or 0.0, reverse=True)
    return pool


def _apply_policy_bonus(pool: list, fund_flow: list, board_rows: list,
                        member_map: dict, in_session: bool, style: dict | None = None,
                        as_of: str | None = None) -> list:
    """主清单路径新政加成重排(排序上下文，不改共振签名)。

    与 _apply_sector_heat 同构但**不含流动性**(流动性是盘口精排专属，主路径无盘口)：
      _final = res_pct + policy + style_hit + event_bonus   (盘中/盘后一致)
    仅对"精排 skip/超时降级"分支调用——refine 成功时尾段 _apply_sector_heat 已含更强加成。
    政策/风格/事件字段经 attach_sector_heat 原地附到每行；无政策证据 → 0 加成，现有排序不变。
    纯函数不触网；板块反查结果由调用方传入。"""
    from screener import sector_heat as _sh
    _sh.attach_sector_heat(pool, fund_flow, board_rows, member_map,
                           style=style, as_of=as_of)
    rs = pd.Series({str(i.get("code")): _to_float(i.get("resonance")) or 0.0 for i in pool})
    rp = _to_pct(rs).to_dict() if not rs.empty else {}
    for i in pool:
        c = str(i.get("code"))
        r = rp.get(c, 0.0)
        p = (_to_float(i.get("policy_hit")) or 0.0) + (_to_float(i.get("style_hit")) or 0.0)
        ev_bonus = 0.0
        for e in (i.get("policy_event") or []):
            w = _to_float(e.get("weight"))
            if w is not None and w > ev_bonus:
                ev_bonus = w
        if ev_bonus > 0.0:
            ev_bonus = min(ev_bonus, _EVENT_SORT_CAP) * _EVENT_SORT_FACTOR
        i["_final"] = r + p + ev_bonus
    pool.sort(key=lambda x: x.get("_final") or 0.0, reverse=True)
    return pool


def _run_policy_bonus(main: list, in_session: bool, style: dict | None = None,
                      as_of: str | None = None) -> list | None:
    """主路径新政加成：读板块资金+反查个股板块 → _apply_policy_bonus 重排。

    套 _POLICY_DEADLINE 硬墙钟(同精排尾段范式)：死网络挂起(慢而不抛异常)也在此快速降级
    返 None → 调用方保留原主清单(诚实省略政策加成,不拖垮主请求)。
    在途守卫 `_POLICY_INFLIGHT_TS` 独立于精排尾段——refine 尾段超时降级分支仍可起，
    但多请求不叠加重复起尾线程。"""
    import queue as _q
    import threading as _th
    import time as _time
    global _POLICY_INFLIGHT_TS
    if _POLICY_INFLIGHT_TS is not None:
        return None  # 已有政策尾线程在途：不重复 spawn，保留原主清单降级
    _POLICY_INFLIGHT_TS = _time.monotonic()
    q: "_q.Queue" = _q.Queue()

    def _body():
        # 有界反查：只传 sector_fund_flow 行业今日 ∩ industry_board 名的被评分板块，
        # 经 nextday._board_members_batch(带 30s TTL 缓存)反查个股所属板块。
        import data.db as _db
        from screener import nextday as _nd
        ff = _db.query_rows("sector_fund_flow",
                            where="sector_type='行业' AND indicator='今日'",
                            order_by="", limit=0) or []
        br = _db.query_rows("industry_board", order_by="", limit=0) or []
        ff_names = {str(r.get("name")) for r in ff if r.get("name")}
        scored = [str(r.get("name")) for r in br
                  if r.get("name") and str(r.get("name")) in ff_names]
        mm = {}
        if scored:
            mm = {b: set(c) for b, c in _nd._board_members_batch(scored).items()}
        # B2+B3 宏观风格调制：market_daily 最新行 → macro_style 状态机 →
        #   动态调制板块政策/风格加成(B2)与事件催化权重(B3,以 market.date 作事件时效锚)。
        #   market.latest() 空(市场温度表无数据)→ style/as_of=None 退化为静态加成,兼容旧行为。
        #   coverage<阈值(可用因子权重占比不足,如只剩 pe_pct 单因子)→ 弱证据风格不塑造排序,退化为静态加成。
        return _apply_policy_bonus(main, ff, br, mm, in_session=in_session,
                                   style=style, as_of=as_of)

    def _run():
        try:
            q.put(("ok", _body()))
        except Exception as e:  # noqa: BLE001
            q.put(("err", e))
        finally:
            global _POLICY_INFLIGHT_TS
            _POLICY_INFLIGHT_TS = None  # 线程结束(正常或僵尸跑完)才允许下一个

    _th.Thread(target=_run, daemon=True).start()
    try:
        kind, val = q.get(timeout=_POLICY_DEADLINE)
    except _q.Empty:
        return None  # 超时 → 保留原主清单
    if kind == "ok":
        return val
    return None  # 内部整体异常 → 保留原主清单


def _avg_rank_pct(factors: list, codes: list) -> pd.Series:
    """每个因子先转横截 rank-pct(_to_pct)，再按 code 取可用因子的均值。

    缺失(None/NaN)因子跳过、不拖累该 code。比 zscore 等权更抗异常值
    （涨停极端动量不再主导，rank 天然夹在 [0,1]），且支持异质缺失
    （不同 code 命中不同因子集时仍可比较）。返回 code->pct Series（index=codes）。
    全因子缺失的 code → NaN（_to_float 转 None，不计命中）。"""
    if not factors:
        return pd.Series(dtype=float, index=codes)
    pct = pd.DataFrame({
        f"_{i}": _to_pct(pd.to_numeric(f, errors="coerce")).reindex(codes)
        for i, f in enumerate(factors)
    })
    return pct.mean(axis=1, skipna=True)


# ------------------------------------------------------------------
# 因子 series 生成器（各口径维度因子，方向统一"大=好"）
# ------------------------------------------------------------------

def _risk_factor_series(close: pd.DataFrame, amount: pd.DataFrame | None,
                        days: int = 20) -> dict:
    """风险调整口径的因子集（全部大=好，供 _avg_rank_pct）：
    volatility(负)/downside_volatility(负)/momentum_5/20/60/sortino/amount_accel。
    momentum_60 与 amount_accel 在 A 股为反转效应(IC 稳定为负,见 docs/quality-diag-2026-09-17.md)
    → 取负：60日动量高为抛压/放量加速为追高，均按反转为好。
    无量能面板时 amount_accel 缺省（NaN），不拖累其他因子。"""
    ret = close.pct_change().dropna(how="all")
    if ret.empty or ret.shape[0] < 2:
        names = ("volatility", "downside_volatility", "momentum_5",
                 "momentum_20", "momentum_60", "sortino", "amount_accel")
        return {n: pd.Series(dtype=float) for n in names}
    vol = ret.std().clip(lower=1e-9)
    down = ret.where(ret < 0).std()  # 下行波动
    out = {
        "volatility": -vol,
        "downside_volatility": -down.fillna(0.0),
        "momentum_5": close.pct_change(5).iloc[-1],
        "momentum_20": close.pct_change(max(days, 2)).iloc[-1],
        "momentum_60": -close.pct_change(60).iloc[-1],  # A股反转→取负
        "sortino": ret.mean() / down.replace(0, pd.NA),
    }
    if amount is not None and not amount.empty:
        # 成交额加速:近5日均量 vs 近60日(去5日)基准。基准窗口取大(≥60),
        # 保证放量的起点能被 base 捕获(若只用 tail(days) 会整段落在放量期→比值中性)
        w = amount.tail(max(days, 60))
        a5 = w.tail(5).mean()
        a_base = w.iloc[:-5].mean() if len(w) > 5 else a5
        out["amount_accel"] = -(a5 / a_base.replace(0, pd.NA) - 1.0)  # 缩量企稳=好,反转取负
    else:
        out["amount_accel"] = pd.Series(dtype=float, index=close.columns)
    return out


def _value_factor_series(results: list, spot: pd.DataFrame | None,
                         codes: list) -> dict:
    """价值质量口径因子集（大=好）：ey/moat/lroe/roic/mos/oet +
    rev_cagr/gross_margin_trend/fcf_yield(fcf_proxy/流通市值)。
    results=buffett.analyze 结果（可能空）；字段缺失→NaN 缺省不拖累。"""
    d = {str(r.get("code")): r for r in results}

    def _s(key, path=None):
        vals = {}
        for c in d:
            r = d[c]
            v = r.get(key) if path is None else (r.get("ratios") or {}).get(key)
            vals[c] = v
        return pd.Series(vals, dtype=float)

    fac = {
        "ey": _s("earnings_yield_pct"),
        "moat": _s("moat_score"),
        "lroe": _s("leverage_adj_roe", path="ratios"),
        "roic": _s("roic", path="ratios"),
        "mos": _s("margin_of_safety"),
        "oet": _s("owner_earnings_to_ni", path="ratios"),
        "rev_cagr": _s("rev_cagr", path="ratios"),
        "gross_margin_trend": _s("gross_margin_trend", path="ratios"),
    }
    fcf = _s("fcf_proxy", path="ratios")
    mcap = pd.Series(dtype=float)
    if spot is not None and "code" in spot.columns and "circulating_market_cap" in spot.columns:
        mcap = pd.to_numeric(
            spot.set_index(spot["code"].astype(str))["circulating_market_cap"],
            errors="coerce")
    fac["fcf_yield"] = (fcf / mcap.reindex(codes) * 100.0) if mcap.notna().any() \
        else pd.Series(dtype=float)
    return fac


def _flow_factor_series(codes: list, days: int, quote_codes=None) -> dict:
    """资金流向口径因子集（改造 2026-09-16）：radar 共振 in_count 候选集内
    rank-pct + inner_outer_ratio(tdx 内外盘 b_vol/s_vol)。旧单通道因子
    (streak/north/margin/dragon) 被多通道共振计数替代；inner_outer_ratio 保留
    为正交 tdx 第二子因子。has_data=False/low_liq → None 排除分母（不伪造 0）。

    quote_codes: 限小名单取盘口(shortlist)，默认全 codes；触网失败→缺省不崩。"""
    codes_l = [str(c) for c in codes]
    qc = [str(c) for c in (quote_codes if quote_codes is not None else codes_l)]
    # 被单测直接调用时也清一次 memo，避免被之前 quality_rank 调用的 stale 缓存命中；
    # 单次计算内的去重收益(与 _dim_scores 共享)不受影响。
    _RADAR_MEMO.clear()
    _SHORTLIST_MEMO.clear()
    # radar 共振 in_count（主子因子，走 _radar_for memo）
    in_count = {c: None for c in codes_l}
    try:
        rad = _radar_for(codes_l, days=days)
        for c in codes_l:
            r = rad.get(c) or {}
            if r.get("has_data") and not r.get("low_liq"):
                in_count[c] = float(r.get("in_count") or 0)
    except Exception:
        pass
    # 内外盘比（主动买/主动卖，>1 买盘占优）— 正交 tdx 信号，保留
    ior = {c: None for c in codes_l}
    try:
        from data import pytdx_client
        for q in (pytdx_client.get_quote(qc) or []):
            c = str(q.get("code"))
            bv = _to_float(q.get("b_vol"))
            sv = _to_float(q.get("s_vol"))
            if bv is not None and sv and sv > 0:
                ior[c] = bv / sv
    except Exception:
        pass
    return {
        "radar_in_count": pd.Series(in_count, dtype=float),
        "inner_outer_ratio": pd.Series(ior, dtype=float),
    }


def _signal_factor_series(scan: dict, bt: dict, codes: list) -> dict:
    """多信号口径因子集（大=好）：win_rate(历史胜率均值,缺→trig/5 降级)/
    signal_hits(当日触发数)/recent_intensity(触发强度=hits/5)。"""
    trig = {str(r["code"]): int(r.get("hits") or len(r.get("signals", [])))
            for r in scan.get("rows", [])}
    win = {}
    if not bt.get("error"):
        sig_rows = {r["signal"]: r for r in bt.get("rows", [])}
        for r in scan.get("rows", []):
            c = str(r["code"])
            ewrs = [sig_rows[k]["excess_win_rate"] for k in r.get("signal_keys", [])
                    if k in sig_rows and sig_rows[k].get("excess_win_rate") is not None]
            win[c] = float(np.mean(ewrs)) if ewrs else (trig.get(c, 0) / 5.0)
    else:
        for c, t in trig.items():
            win[c] = t / 5.0
    hits_s = pd.Series(trig, dtype=float)
    return {
        "win_rate": pd.Series(win, dtype=float),
        "signal_hits": hits_s,
        "recent_intensity": hits_s.div(5.0),
    }


def _industry_proxy_series(codes: list) -> pd.Series:
    """行业景气代理：所属行业板块近20日涨跌幅(change_pct) 用作口径5 降级。
    研报不可用时仍能给行业景气维度。无板块/无 change_pct→None。"""
    idx = {str(c): True for c in codes}
    out = {str(c): None for c in codes}
    try:
        rows = db.query_rows("industry_board", limit=0) or []
    except Exception:
        rows = []
    for b in rows:
        nm = b.get("name")
        chg = _to_float(b.get("change_pct"))
        if nm is None or chg is None:
            continue
        for m in (b.get("members") or b.get("stocks") or []):
            mc = str(m)
            if mc in idx and out[mc] is None:
                out[mc] = chg
    return pd.Series(out, dtype=float)


def _tradable(df: pd.DataFrame, min_turnover: float, limit_pct: float) -> pd.DataFrame:
    """可交易性预筛：排除 ST/停牌/涨停/低成交额。复用 candidates 风格。"""
    if df is None or df.empty:
        return df
    mask = pd.Series(True, index=df.index)
    if "name" in df.columns:
        mask &= ~df["name"].astype(str).str.contains("ST", case=False, na=False)
    if "latest_price" in df.columns:
        lp = pd.to_numeric(df["latest_price"], errors="coerce")
        mask &= lp.notna() & (lp > 0)
    if "turnover_amount" in df.columns:
        mask &= pd.to_numeric(df["turnover_amount"], errors="coerce").fillna(0) >= min_turnover
    if "change_pct" in df.columns:
        mask &= pd.to_numeric(df["change_pct"], errors="coerce").fillna(-99) < limit_pct
    return df[mask]


def _dim_scores(df, universe, days, min_signals, close=None):
    """四口径分位。返回 (code->{dim:pct}, dims_available, dim_status)。
    任一因子源失败→该口径 err、分位 None、不崩。
    close=预加载的历史收盘(quality_rank 传，避免口径1/相关性/最小方差各重载一次)。"""
    codes = df["code"].astype(str).tolist() if "code" in df.columns else []
    scores = {c: {} for c in codes}
    dims_avail, status = [], {}

    # 口径1 风险调整(历史)：多窗口动量/下行波动/Sortino/成交额加速。
    try:
        import backtest.eval as bt_eval
        if close is None:
            close = bt_eval.load_panel(universe, codes, "1990-01-01", "2099-12-31", "close")
        if close is None or close.empty:
            status["1"] = "err:无历史数据，先 /api/backtest/fetch"
        else:
            try:
                amount = bt_eval.load_panel(universe, codes, "1990-01-01", "2099-12-31", "amount")
            except Exception:
                amount = None
            factors = _risk_factor_series(close, amount, days=days)
            comp = _avg_rank_pct(list(factors.values()), codes)
            for c in codes:
                scores[c][1] = _to_float(comp.get(c)) if c in comp.index else None
            if comp.notna().any():
                dims_avail.append(1)
                status["1"] = "ok(多窗口动量+下行风险+成交额加速)"
            else:
                status["1"] = "err:历史因子为空"
    except Exception as e:
        status["1"] = f"err:{e}"

    # 口径2 价值质量(仅个股,buffett 按需)；红旗硬预筛
    if universe == "stock":
        try:
            import backtest.buffett as bt_buf
            if not getattr(bt_buf, "_AK_OK", False):
                status["2"] = "err:_AK_OK=False"
            elif bt_buf.akshare_blocked():
                # akshare 财报接口熔断(连续失败):跳 analyze_many 省 40s 白烧,
                # 下方 spot估值代理块接管(status 非 "ok" 且无 scores[2]→进降级)
                status["2"] = "skip(akshare熔断→spot估值代理)"
            else:
                # 性能：不全市场逐股拉 buffett，先 shortlist 缩到 ≤80 只
                # （spec §7.5）。非 shortlist 标的口径2 分位=None。
                sl_codes = _shortlist_codes(codes, min_turnover=5e8, k=80)
                results = bt_buf.analyze_many(sl_codes, deadline_s=40.0)  # 总体40s:akshare慢时返部分分位而非150s挂起;首次<75s前端超时,5min内重算走财报7天缓存秒回

                def _bad(r):
                    rt = r.get("ratios", {})
                    if rt.get("goodwill_to_equity_pct") and rt["goodwill_to_equity_pct"] > 30:
                        return True
                    if rt.get("debt_ratio_latest") is not None and rt["debt_ratio_latest"] > 75:
                        return True
                    if rt.get("fcf_to_netincome") is not None and rt["fcf_to_netincome"] < 0.3:
                        return True
                    return False

                results = [r for r in results if not _bad(r)]

                vf = _value_factor_series(results, df, codes)
                comp = _avg_rank_pct(list(vf.values()), codes)
                for c in codes:
                    scores[c][2] = _to_float(comp.get(c)) if c in comp.index else None
                dims_avail.append(2)
                status["2"] = "ok"
        except Exception as e:
            status["2"] = f"err:{e}"
        # 降级：buffett 主路径失败(_AK_OK=False / analyze_many 空 / 抛异常) → spot 估值代理
        # 触发条件：status=err，或主路径"成功"但未产出任何分位（空 shortlist/空 results）
        if status.get("2", "").startswith("err") or not any(
                scores.get(c, {}).get(2) is not None for c in codes):
            try:
                idx = df["code"].astype(str)
                pe = pd.to_numeric(df.get("pe"), errors="coerce").set_axis(idx)
                pb = pd.to_numeric(df.get("pb"), errors="coerce").set_axis(idx)
                amp = pd.to_numeric(df.get("amplitude"), errors="coerce").set_axis(idx)
                tr = pd.to_numeric(df.get("turnover_rate"), errors="coerce").set_axis(idx)
                comp = (_zscore(-pe) + _zscore(-pb) + _zscore(-amp) + _zscore(tr)) / 4
                pct = _to_pct(comp)
                for c in codes:
                    scores[c][2] = _to_float(pct.get(c)) if c in pct.index else None
                if 2 not in dims_avail:
                    dims_avail.append(2)
                status["2"] = "ok(降级spot估值代理)"
            except Exception as e2:
                status["2"] = f"err:buffett与spot代理均失败:{e2}"
    else:
        # ETF 口径2：跟踪误差 + 成交额稳定性
        try:
            import backtest.eval as bt_eval
            from data.history import fetch_benchmark_hist
            close = bt_eval.load_panel("ETF", codes, "1990-01-01", "2099-12-31", "close")
            amount = bt_eval.load_panel("ETF", codes, "1990-01-01", "2099-12-31", "amount")
            if close is None or close.empty:
                status["2"] = "err:无etf历史，先 /api/backtest/fetch"
            else:
                ret = close.pct_change()
                te, av = {}, {}
                _bm_cache: dict = {}
                for c in codes:
                    bm = ETF_BENCHMARK_MAP.get(c)
                    te_c = None
                    if bm:
                        try:
                            if bm not in _bm_cache:
                                _bm_cache[bm] = fetch_benchmark_hist(bm, "19900101", "20991231")
                            bdf, ok, _ = _bm_cache[bm]
                            if ok and not bdf.empty and "close" in bdf.columns:
                                bs = bdf.set_index("date")["close"].astype(float).sort_index()
                                bs.index = pd.to_datetime(bs.index)
                                bs = bs.reindex(close.index).ffill()
                                diff = (ret[c] - bs.pct_change()).dropna()
                                if len(diff) >= days:
                                    te_c = float(diff.tail(days).std())
                        except Exception:
                            pass
                    te[c] = te_c
                    if amount is not None and c in amount.columns:
                        a = amount[c].dropna()
                        if len(a) >= days and a.tail(days).mean() > 0:
                            av[c] = float(a.tail(days).std() / a.tail(days).mean())
                        else:
                            av[c] = None
                    else:
                        av[c] = None
                te_s = pd.Series(te).dropna()
                av_s = pd.Series(av).dropna()
                comp = pd.Series(0.0, index=codes)
                n_fac = 0
                if len(te_s):
                    comp = comp.add(_zscore(-te_s).reindex(codes).fillna(0.0))
                    n_fac += 1
                if len(av_s):
                    comp = comp.add(_zscore(-av_s).reindex(codes).fillna(0.0))
                    n_fac += 1
                comp = comp / n_fac if n_fac else comp
                pct = _to_pct(comp)
                for c in codes:
                    scores[c][2] = _to_float(pct.get(c)) if c in pct.index else None
                dims_avail.append(2)
                status["2"] = "ok(ETF:跟踪误差+成交额稳定)"
        except Exception as e:
            status["2"] = f"err:{e}"

    # 口径3 资金流向(改造 2026-09-16: radar 多通道共振 in_count + 内外盘;
    #               限 shortlist,非 shortlist 口径3=None;降级旧 spot 路径)
    try:
        import screener.smart_money as sm_q
        used_new = False
        if universe == "stock":
            sl_codes = _shortlist_codes(codes, min_turnover=5e8, k=80)
            # 任一 shortlist 标的 has_data=True → 新口径(走 memo)
            try:
                _rad = _radar_for(sl_codes, days=days)
                rad_avail = any((r or {}).get("has_data") for r in _rad.values())
            except Exception:
                rad_avail = False
            if rad_avail:
                ff = _flow_factor_series(sl_codes, days=days, quote_codes=sl_codes)
                comp = _avg_rank_pct(list(ff.values()), sl_codes)
                for c in codes:
                    scores[c][3] = _to_float(comp.get(c)) if c in comp.index else None
                dims_avail.append(3)
                status["3"] = "ok(radar共振+内外盘)"
                used_new = True
        if not used_new:
            # 降级旧路径:top_by_amount累计+spot当日净额+换手(ETF/无行为序列,高相关)
            sm = sm_q.top_by_amount(days=days, market=None, channel=None, limit=10000)
            sm_amt = {r.get("code"): r.get("amount") for r in sm.get("rows", [])}
            spot_amt = pd.to_numeric(df.get("main_net_inflow"), errors="coerce").values \
                if "main_net_inflow" in df.columns else None
            spot_tr = pd.to_numeric(df.get("turnover_rate"), errors="coerce").values \
                if "turnover_rate" in df.columns else None
            sm_s = pd.Series([sm_amt.get(c) for c in codes], index=codes, dtype=float)
            sa = pd.Series(spot_amt, index=codes, dtype=float) if spot_amt is not None \
                else pd.Series(dtype=float, index=codes)
            st = pd.Series(spot_tr, index=codes, dtype=float) if spot_tr is not None \
                else pd.Series(dtype=float, index=codes)
            comp = (_zscore(sm_s) + _zscore(sa) + _zscore(st)) / 3
            pct = _to_pct(comp)
            for c in codes:
                scores[c][3] = _to_float(pct.get(c)) if c in pct.index else None
            dims_avail.append(3)
            status["3"] = "ok(降级spot)" if sm.get("rows") else "ok(仅spot)"
    except Exception as e:
        status["3"] = f"err:{e}"

    # 口径4 多信号(历史)：胜率加权（excess_win_rate 均值→横截 pct），降级 trig/5
    # 性能:stock 限 shortlist(~72只),避免全市场3763只 scan+backtest 致17s;对齐口径2/3/5
    try:
        import backtest.signals as bt_sig
        if universe == "stock":
            scan_codes = _shortlist_codes(codes, min_turnover=5e8, k=80)
        else:
            scan_codes = codes  # ETF 数量少(~500),全市场 scan 不慢
        scan = bt_sig.scan_signals(universe, scan_codes)
        if scan.get("error"):
            status["4"] = f"err:{scan['error']}"
        else:
            bt = bt_sig.backtest_signals(universe, scan_codes, k_days=5)
            sf = _signal_factor_series(scan, bt, scan_codes)
            comp = _avg_rank_pct(list(sf.values()), scan_codes)
            for c in codes:  # 非 scan_codes(shortlist 外)→None,与口径2/3 一致
                scores[c][4] = _to_float(comp.get(c)) if c in comp.index else None
            if comp.notna().any():
                dims_avail.append(4)
                has_win = sf["win_rate"].notna().any()
                status["4"] = ("ok(胜率+命中数+近期强度,shortlist)"
                               if has_win else "ok(降级trig/5,shortlist)")
            else:
                status["4"] = "err:无信号因子"
    except Exception as e:
        status["4"] = f"err:{e}"

    # 口径5 景气成长(仅个股,shortlist 限定,研报覆盖/评级偏多/目标价上行空间;
    # 无研报时降级行业板块涨幅代理)
    if universe == "stock":
        try:
            from data.research import query_reports
            sl5_codes = _shortlist_codes(codes, min_turnover=5e8, k=80)
            spot_price = {}
            if "latest_price" in df.columns:
                lp = pd.to_numeric(df["latest_price"], errors="coerce")
                spot_price = dict(zip(df["code"].astype(str), lp))
            cov, bull, upside = {}, {}, {}
            any_rows = False
            try:
                _all_rpt = query_reports(None, days=days, limit=0)["rows"]
            except Exception:
                _all_rpt = []
            _rpt_by_code: dict[str, list] = {}
            for _r in _all_rpt or []:
                _rpt_by_code.setdefault(str(_r.get("code")), []).append(_r)
            for c in sl5_codes:
                rpt = _rpt_by_code.get(str(c), [])
                if not rpt:
                    continue
                any_rows = True
                cov[c] = len(rpt)
                nbull = sum(1 for r in rpt
                            if (r.get("rating") or "") in ("买入", "增持", "推荐", "强推"))
                bull[c] = nbull / max(len(rpt), 1)
                ups = []
                for r in rpt:
                    tp = r.get("target_price")
                    sp = spot_price.get(c)
                    try:
                        tp = float(tp)
                        sp = float(sp)
                        if tp > 0 and sp > 0:
                            ups.append(tp / sp - 1.0)
                    except (TypeError, ValueError):
                        continue
                if ups:
                    upside[c] = float(np.mean(ups))
            if any_rows:
                cov_s = pd.Series(cov)
                bull_s = pd.Series(bull)
                up_s = pd.Series(upside)
                comp = _avg_rank_pct([cov_s, bull_s, up_s], codes)
                for c in codes:
                    scores[c][5] = _to_float(comp.get(c)) if c in comp.index else None
                dims_avail.append(5)
                status["5"] = "ok(景气:覆盖/评级/目标价)"
            else:
                # 降级：行业板块涨跌幅代理
                try:
                    ind_pct = _industry_proxy_series(codes)
                    if ind_pct.notna().any():
                        pct = _to_pct(ind_pct)
                        for c in codes:
                            scores[c][5] = _to_float(pct.get(c)) if c in pct.index else None
                        dims_avail.append(5)
                        status["5"] = "ok(降级:行业板块景气代理)"
                    else:
                        status["5"] = "ok(降级:无研报且无行业板块)"
                except Exception:
                    status["5"] = "ok(降级:无研报)"
        except Exception as e:
            status["5"] = f"err:{e}"

    return scores, dims_avail, status


def _resonance(dim_scores, dim_thresh, weights=None, mode="greedy"):
    """resonance = 多口径共振机械分。返回 (resonance, hits)。
    dim_scores: {dim: pct}，pct 可能 None（None 不算命中不计分母）。
    weights 默认 _DEFAULT_DIM_WEIGHTS(经验有效性,非 IC 校准)。
    mode='greedy'(默认): hits×10 + 命中口径加权平均分位(数量偏好,共识优先)。
    mode='penalize': 命中口径加权几何均值(短板惩罚,某口径极低会拉低总分;
                     pct 裁剪 [0.01,1] 防 log0)。hits 仍独立返回供 min_dims 门槛。
    合规:resonance 是"多口径同靠前"机械事实陈述,非收益预测/推荐强度。"""
    w = _DEFAULT_DIM_WEIGHTS if weights is None else weights
    present, hit_pcts = [], []   # present=非 None; hit_pcts=≥thresh
    hits = 0
    for d, pct in dim_scores.items():
        if pct is None:
            continue
        present.append((d, float(pct)))
        if pct >= dim_thresh:
            hits += 1
            hit_pcts.append((d, float(pct)))
    if not present:
        return 0.0, hits
    if mode == "penalize":
        # 加权几何均值(over 所有 present 非None 口径):某口径极低会拉低总分;
        # pct 裁剪 [0.01,1] 防 log0。hits 独立返回供 min_dims 门槛。
        import math as _math
        num, den = 0.0, 0.0
        for d, p in present:
            pc = min(max(p, 0.01), 1.0)
            wi = w.get(d, 1.0)
            num += wi * _math.log(pc)
            den += wi
        geo = _math.exp(num / den) if den > 0 else 0.0
        return round(geo, 6), hits
    # greedy(默认):hits×10 + 命中口径(≥thresh)加权平均分位(数量偏好,共识优先)
    if not hit_pcts:
        return round(float(hits) * 10, 6), hits
    wsum, wtot = 0.0, 0.0
    for d, p in hit_pcts:
        wi = w.get(d, 1.0)
        wsum += p * wi
        wtot += wi
    avg = (wsum / wtot) if wtot > 0 else 0.0
    return round(hits * 10 + avg, 6), hits


def _board_of(code, universe, df_spot, board_map=None):
    """best-effort 取行业/板块：spot 的 board 列 → board_map(预加载) → industry_board 成分兜底。
    board_map=预加载的 {code:board} 映射，避免每候选查一次 industry_board 全表。"""
    if "board" in df_spot.columns:
        row = df_spot[df_spot["code"].astype(str) == str(code)]
        if not row.empty and pd.notna(row["board"].iloc[0]):
            return str(row["board"].iloc[0])
    if board_map and str(code) in board_map:
        return board_map[str(code)]
    if universe == "stock":
        try:
            for b in db.query_rows("industry_board"):
                members = b.get("members") or b.get("stocks") or []
                if str(code) in [str(m) for m in members]:
                    return b.get("name", "未知")
        except Exception:
            pass
    return "未知"


def _corr_matrix(universe, codes, close=None):
    """候选集收益率相关矩阵。无历史返回 None。
    close=预加载(quality_rank 传，避免重载)。"""
    try:
        import backtest.eval as bt_eval
        if close is None:
            close = bt_eval.load_panel(universe, codes, "1990-01-01", "2099-12-31", "close")
        else:
            close = close.reindex(columns=codes)
        if close is None or close.empty:
            return None
        return close.pct_change().corr()
    except Exception:
        return None


def _min_var_weights(codes: list[str], universe: str, close=None) -> list[float]:
    """最小方差权重解析解 w = Σ⁻¹·1 / (1ᵀ·Σ⁻¹·1)。Σ 奇异降级 1/方差。long-only 归零归一。
    close=预加载(quality_rank 传，避免重载)。
    合规：风险预算机械分配，非推荐仓位。
    额外防护：numpy 对奇异矩阵可能不抛 LinAlgError 而返回含 inf/极大值，
    此时一并降级 1/方差。
    """
    try:
        import backtest.eval as bt_eval
        if close is None:
            close = bt_eval.load_panel(universe, codes, "1990-01-01", "2099-12-31", "close")
        if close is None or close.empty:
            return [1.0 / len(codes)] * len(codes)
        # load_panel 用 pivot_table(sort=True)→列按字典序非输入 codes 顺序。
        # cov/inv 都在字典序列列上算，返回前必须把列对齐回 codes 顺序，
        # 否则下游 _apply_combo 的 zip(kept, ws) 会把权重赋给错误 code。
        close = close.reindex(columns=codes)
        close = close.dropna(axis=1, how="all")
        if close.shape[1] != len(codes):
            # 某些 code 无任何历史数据（不应发生，codes 来自 kept 有数据）→等权兜底。
            return [1.0 / len(codes)] * len(codes)
        ret = close.pct_change().dropna(how="all").fillna(0.0)
        cov = ret.cov().values
        if cov.shape[0] != len(codes):
            return [1.0 / len(codes)] * len(codes)
        try:
            inv = np.linalg.inv(cov)
        except np.linalg.LinAlgError:
            var = np.diag(cov)
            inv_var = np.where(var > 0, 1.0 / var, 0.0)
            w = inv_var / inv_var.sum() if inv_var.sum() > 0 else np.ones(len(codes)) / len(codes)
            return w.tolist()
        # 奇异矩阵可能不抛异常而返回 inf/极大值，需额外防护
        if not np.all(np.isfinite(inv)):
            var = np.diag(cov)
            inv_var = np.where(var > 0, 1.0 / var, 0.0)
            s = inv_var.sum()
            w = inv_var / s if s > 0 else np.ones(len(codes)) / len(codes)
            return w.tolist()
        ones = np.ones(len(codes))
        denom = ones @ inv @ ones
        if denom == 0 or not np.isfinite(denom):
            return [1.0 / len(codes)] * len(codes)
        w = (inv @ ones) / denom
        w = np.where(w < 0, 0.0, w)
        s = w.sum()
        if s <= 0:
            return [1.0 / len(codes)] * len(codes)
        w = w / s
        return w.tolist()
    except Exception:
        return [1.0 / len(codes)] * len(codes)


def _apply_combo(main, universe, df_spot, max_per_board, max_corr, limit,
                 combo_method="greedy", close=None, board_map=None):
    """贪心：按 resonance 降序，行业≤max_per_board + 相关性≤max_corr。
    combo_method: "greedy" 等权（默认）；"min_var" 最小方差权重（风险预算机械分配，非推荐仓位）。
    close/board_map=预加载(quality_rank 传，避免 _corr_matrix/_min_var_weights 重载历史、
    _board_of 每候选查 industry_board 全表)。"""
    corr = _corr_matrix(universe, [r["code"] for r in main], close=close) if max_corr > 0 else None
    kept, board_cnt = [], {}
    for it in main:
        b = _board_of(it["code"], universe, df_spot, board_map)
        if board_cnt.get(b, 0) >= max_per_board:
            continue
        if corr is not None and kept:
            mx = 0.0
            for k in kept:
                try:
                    v = corr.loc[it["code"], k["code"]]
                    if pd.notna(v) and abs(v) > mx:
                        mx = abs(v)
                except (KeyError, IndexError):
                    pass
            if mx > max_corr:
                continue
        it["constraints"] = {"board": b, "board_count_in_pool": board_cnt.get(b, 0) + 1}
        kept.append(it)
        board_cnt[b] = board_cnt.get(b, 0) + 1
        if len(kept) >= limit:
            break
    if combo_method == "min_var" and len(kept) >= 2:
        ws = _min_var_weights([it["code"] for it in kept], universe, close=close)
    else:
        ws = [1.0 / len(kept)] * len(kept) if kept else []
    for it, w in zip(kept, ws):
        it["weight"] = round(float(w), 4)
    return kept


def _enrich_main_behavior(main: list[dict], universe: str, days: int) -> list[dict]:
    """给个股 quality 主清单附主力行为/阶段标签，不改变质量排序与门槛。

    时间预算 20s：mf_phase 标签是可选诊断,不应阻塞核心 quality 响应。finshare
    被封时 main_force_phase→behavior_series 每只 ~7-15s 重试,20 只累计 140-300s
    致前端 90s AbortController 超时;超预算停止富集,标签降级 None(优雅)。
    finshare 熔断(smart_money._finshare_blocked)进一步在连续失败后秒退。"""
    import time as _time
    if universe != "stock" or not main:
        return main
    from screener import smart_money as sm_query
    codes = [str(it.get("code")) for it in main[:20] if it.get("code")]
    try:
        batch = sm_query._behavior_batch(codes, days=days)
    except Exception:
        batch = {}
    import concurrent.futures as _cf

    def _safe_phase(c):
        try:
            return sm_query.main_force_phase(c, days=days)
        except Exception:
            return None

    deadline = _time.monotonic() + 20.0  # 标签富集总预算 20s,超时停止
    _ex = _cf.ThreadPoolExecutor(max_workers=4)
    _futs = [(it, _ex.submit(_safe_phase, str(it.get("code")))) for it in main]
    try:
      for it, _fu in _futs:
        code = str(it.get("code"))
        b = batch.get(code, {})
        for key in ("streak_inflow", "streak_outflow", "cum_inflow", "margin_accel", "north_cum"):
            # 对外统一字段名 cum_net；保留 batch 兼容字段读取
            dst = "cum_net" if key == "cum_inflow" else key
            it[dst] = _to_float(b.get(key)) if b.get(key) is not None else None
        it["daily_net"] = None
        it["data_asof"] = None
        if _time.monotonic() >= deadline:
            # 超预算:剩余标的不再调 main_force_phase(触网慢),标签降级 None
            it["mf_phase"] = None
            it["mf_confidence"] = None
            it["behavior_group"] = "质量待观察(富集超时)"
            it.setdefault("warnings", []).append("主力阶段标签因富集超时未取")
            continue
        if _time.monotonic() >= deadline:
            _fu.cancel()
        try:
            phase = _fu.result(timeout=max(0.0, deadline - _time.monotonic()))
            if phase:
                it["mf_phase"] = phase.get("phase")
                it["mf_confidence"] = _to_float(phase.get("confidence"))
            else:
                it["mf_phase"] = None
                it["mf_confidence"] = None
        except Exception:
            it["mf_phase"] = None
            it["mf_confidence"] = None
        phase = it.get("mf_phase")
        conf = it.get("mf_confidence") or 0
        if phase == "出货" and conf >= 0.6:
            it.setdefault("warnings", []).append(
                f"主力阶段=出货(置信 {round(conf, 2)})")
        if phase == "吸筹":
            it["behavior_group"] = "高质量×资金收集"
        elif phase == "拉升":
            it["behavior_group"] = "高质量×主力拉升"
        elif phase == "出货":
            it["behavior_group"] = "高质量×主力出货"
        elif phase == "洗盘":
            it["behavior_group"] = "高质量×主力洗盘"
        else:
            it["behavior_group"] = "质量待观察"
    except Exception:
        pass
    finally:
        _ex.shutdown(wait=False, cancel_futures=True)
    return main



def _build_reasons(item):
    """从已有 dim_scores/hits 机械拼入选理由（叙事化，不引入新判断）。"""
    ds = item.get("dim_scores", {})
    names = {1: "风险调整", 2: "价值质量", 3: "资金流向", 4: "多信号", 5: "景气"}
    parts = [f"{names[d]}(分位{round(p, 2)})"
             for d, p in sorted(ds.items()) if p is not None]
    base = "命中 " + " + ".join(parts) if parts else "无口径命中"
    return [f"{base}，共振{item.get('hits', 0)}档"]


def quality_rank(universe="stock", days=20, weights=None, min_dims=2,
                 dim_thresh=0.7, min_turnover=5e7, max_per_board=3,
                 max_corr=0.85, limit=20, min_signals=2, limit_pct=9.9,
                 combo_method: str = "greedy",
                 resonance_mode: str = "greedy",
                 refine: bool = True, refine_pool: int = 50,
                 strict_quality: bool = True, min_confidence: float = 0.50,
                 risk_penalty: bool = True) -> dict:
    """优质筛选主入口。返回 {main, by_dim, dims_available, dim_status,
    min_dims, refine_status, cand_disclaimer, error, confidence_summary,
    selection_mode, selection_status, selection_note, eligible_count,
    requested_limit, excluded_summary}。口径分位见 _dim_scores；共振/组合见
    _resonance/_apply_combo；严格合格判定见 _strict_eligibility(spec 2026-09-06：
    strict 只用 eligible 项不补足 limit，item 附 eligibility/exclusion_reasons)。
    combo_method: "greedy" 等权（默认），"min_var" 最小方差权重（风险预算机械分配，非推荐仓位）。
    resonance_mode: "greedy"(默认,hits×10+加权均值,数量偏好) / "penalize"(几何均值,短板惩罚)。
    dim_thresh 默认 0.7(提区分度)。weights 默认 _DEFAULT_DIM_WEIGHTS(经验,非IC校准)。
    refine: 仅个股，盘口精排（盘中按流动性+共振重排 refine_pool 只，盘后仅附 quote 不重排）。
    strict_quality: 严格模式要求 hard_gate_pass 且 data_confidence>=min_confidence 才进 main，
        否则保留旧包含语义；min_confidence 默认 0.50。risk_penalty: 按风险旗标调整 adjusted_resonance。
    item 新增 raw_resonance/adjusted_resonance/data_confidence/confidence_level/
        risk_flags/warnings/hard_gate_pass；resonance 兼容前端，值=adjusted_resonance。"""
    def _empty_result(err):
        # 早退分支与正常响应同形状（spec 2026-09-06 元数据字段不缺省）
        return {"main": [], "by_dim": {}, "dims_available": [], "dim_status": {},
                "min_dims": min_dims, "cand_disclaimer": _CAND_DISCLAIMER,
                "selection_mode": "strict" if strict_quality else "loose",
                "selection_status": "insufficient", "selection_note": None,
                "eligible_count": 0, "requested_limit": limit,
                "excluded_summary": {},
                "confidence_summary": {"high": 0, "medium": 0, "low": 0,
                                       "low_excluded": 0},
                "error": err}

    table = _SPOT_TABLE.get(universe)
    if not table:
        return _empty_result(f"不支持的 universe={universe}")
    rows = db.query_rows(table)
    if not rows:
        return _empty_result(f"{table} 为空，先 /api/refresh")
    df = _tradable(pd.DataFrame(rows), min_turnover, limit_pct)
    if df.empty:
        return _empty_result("tradable 预筛后为空")
    # 结果缓存：盘中 30s TTL（盘口精排需高频刷新），盘后 5min（计算重避免重复重算）
    import time as _time
    in_session = _is_in_session()
    # 跨调用 memo(_RADAR_MEMO/_SHORTLIST_MEMO)只用于单次 quality_rank 计算内去重：
    # radar/shortlist 各最多查一次，不跨请求复用，避免 stale 结果污染后续调用(单测 mock 失效等)。
    _RADAR_MEMO.clear()
    _SHORTLIST_MEMO.clear()
    _key = (universe, days, min_dims, dim_thresh, min_turnover, max_per_board,
            max_corr, limit, min_signals, limit_pct, combo_method, resonance_mode,
            refine, refine_pool, strict_quality, min_confidence, risk_penalty,
            in_session)
    _now = _time.time()
    _ttl = 30.0 if in_session else _RESULT_TTL
    _hit = _RESULT_CACHE.get(_key)
    if _hit and _now - _hit[0] < _ttl:
        return _hit[1]
    # SWR(2026-12-21)：过期旧缓存秒回+后台 daemon 重算，免首开/审核 97s 级冷算等待；
    # bg 线程重入时 _key 已在 inflight → 落到下方同步重算。仅标注不改结果。
    if _hit and _key not in _REFRESH_INFLIGHT:
        _params = dict(universe=universe, days=days, weights=weights,
                       min_dims=min_dims, dim_thresh=dim_thresh,
                       min_turnover=min_turnover, max_per_board=max_per_board,
                       max_corr=max_corr, limit=limit, min_signals=min_signals,
                       limit_pct=limit_pct, combo_method=combo_method,
                       resonance_mode=resonance_mode, refine=refine,
                       refine_pool=refine_pool, strict_quality=strict_quality,
                       min_confidence=min_confidence, risk_penalty=risk_penalty)
        _stale = _swr_stale(_key, _params)
        if _stale is not None:
            return _stale
    codes = df["code"].astype(str).tolist() if "code" in df.columns else []
    # 性能：历史收盘只加载一次，供口径1/相关性/最小方差共用(原3次→1次)
    try:
        import backtest.eval as bt_eval
        close = bt_eval.load_panel(universe, codes, "1990-01-01", "2099-12-31", "close")
    except Exception:
        close = None
    # 性能：预加载 industry_board 映射，避免 _board_of 每候选查全表(N→1)
    board_map = {}
    if universe == "stock":
        try:
            for b in db.query_rows("industry_board"):
                members = b.get("members") or b.get("stocks") or []
                nm = b.get("name", "未知")
                for m in members:
                    board_map.setdefault(str(m), nm)
        except Exception:
            pass
    _t_enter = _time.monotonic()  # 供尾段预算检查:已耗超 _TAIL_SKIP_ELAPSED 则跳过网络尾段
    scores, dims_avail, dim_status = _dim_scores(df, universe, days, min_signals, close=close)
    eff_min_dims = min(min_dims, len(dims_avail)) if dims_avail else 0
    enriched, by_dim = [], {d: [] for d in (1, 2, 3, 4, 5)}
    conf_summary = {"high": 0, "medium": 0, "low": 0, "low_excluded": 0}
    # radar 多通道净流出 risk_flag（spec 2026-09-16）：out_count>=2 → risk_flag
    try:
        _rad_out = _radar_for(codes, days=days)
    except Exception:
        _rad_out = {}
    _code_s = df["code"].astype(str) if "code" in df.columns else pd.Series([], dtype=str)
    _spot_by_code = {str(c): r for c, r in zip(_code_s.tolist(), df.to_dict("records"))}
    _name_by_code = dict(zip(_code_s.tolist(), df["name"].astype(str).tolist())) \
        if "name" in df.columns else {}
    try:
        _hist_counts = close.notna().sum().to_dict() \
            if close is not None and not close.empty else {}
    except Exception:
        _hist_counts = {}
    for c in codes:
        ds = scores.get(c, {})
        res, hits = _resonance(ds, dim_thresh, weights, resonance_mode)
        name = _name_by_code.get(c, c)
        # 数据可信度 + 硬门槛 + 风险调整（spec 2026-09-05）
        spot_row = _spot_by_code.get(c)
        behavior_days, fundamental_ok, research_count = _conf_inputs(
            universe, dim_status, ds, days)
        conf = _data_confidence(c, spot_row, close, ds,
                                behavior_days=behavior_days,
                                fundamental_ok=fundamental_ok,
                                research_count=research_count,
                                universe=universe,
                                n_hist=_hist_counts.get(c))
        # 财务红旗已在 _dim_scores 口径2 的 _bad 预筛剔除，此处传 fundamental=None 不重复判定
        gate = _quality_gate({"code": c}, conf, fundamental=None,
                             behavior_days=behavior_days)
        # radar 多通道净流出 risk_flag（spec 2026-09-16）：out_count>=2 → risk_flag
        # 风险标记非硬拒：走 _risk_penalty 路径，不影响 hard_gate_pass
        _r_out = _rad_out.get(c) or {}
        if _r_out and _r_out.get("has_data") and not _r_out.get("low_liq") \
                and (_r_out.get("out_count") or 0) >= 2:
            gate["risk_flags"].append("主力多通道净流出")
        res_raw = _to_float(res)
        raw = res_raw or 0.0
        adj = raw * _confidence_multiplier(conf["level"])
        if risk_penalty:
            adj = max(adj - _risk_penalty({}, gate, ds), 0.0)
        eligible, excl_reasons = _strict_eligibility(
            gate["hard_pass"], conf["score"], min_confidence,
            gate["risk_flags"], hits, eff_min_dims, res_raw)
        conf_summary[conf["level"]] = conf_summary.get(conf["level"], 0) + 1
        item = {"code": c, "name": name,
                "resonance": _to_float(adj),  # 兼容前端，值=adjusted_resonance
                "raw_resonance": _to_float(raw),
                "adjusted_resonance": _to_float(adj),
                "hits": hits, "dim_scores": ds,
                "data_confidence": conf["score"],
                "confidence_level": conf["level"],
                "confidence_components": conf["components"],
                "risk_flags": gate["risk_flags"],
                "warnings": conf["warnings"] + gate["warnings"],
                "hard_gate_pass": gate["hard_pass"],
                "eligibility": eligible,
                "exclusion_reasons": excl_reasons,
                "reasons": []}
        enriched.append(item)
        for d in (1, 2, 3, 4, 5):
            if ds.get(d) is not None:
                by_dim[d].append({**item, "_pct": ds[d]})
    for d in by_dim:
        by_dim[d].sort(key=lambda x: x.get("_pct") or 0, reverse=True)
        by_dim[d] = [{k: v for k, v in x.items() if k != "_pct"} for x in by_dim[d]][:10]
    selected = [it for it in enriched if it["hits"] >= eff_min_dims]
    rejected_codes = {
        it["code"] for it in selected
        if strict_quality and not (it["hard_gate_pass"]
                                   and (it["data_confidence"] or 0) >= min_confidence)}
    conf_summary["low_excluded"] = len(rejected_codes)
    # 严格模式：只用 eligibility 合格项，不以硬门槛失败/低可信度/口径不足补足 limit
    if strict_quality:
        main = [it for it in enriched if it["eligibility"]]
    else:
        main = list(selected)
    main.sort(key=lambda x: (x["adjusted_resonance"] or 0, x["data_confidence"] or 0),
              reverse=True)
    if strict_quality and selected and not main:
        selection_mode = "degraded"
    else:
        selection_mode = "strict" if strict_quality else "loose"

    # 严格容量元数据（spec 2026-09-06）：合格数 vs 请求数，不足诚实报告不静默
    eligible_count = sum(1 for it in enriched if it["eligibility"])
    requested_limit = limit
    excluded_summary: dict = {}
    for it in enriched:
        if not it["eligibility"]:
            for r in it["exclusion_reasons"]:
                if r in _BLOCKING_REASONS:
                    excluded_summary[r] = excluded_summary.get(r, 0) + 1
    if strict_quality and eligible_count < requested_limit:
        selection_status = "insufficient"
        selection_note = (f"严格口径下合格 {eligible_count} 只，少于请求的 "
                          f"{requested_limit} 只；不以硬门槛未过/低可信度/口径不足"
                          f"标的补足，诊断项见 by_dim")
    else:
        selection_status, selection_note = "ok", None

    # 盘口精排阶段（仅个股 + refine）
    _t_now = _time.monotonic()
    if not refine:
        refine_status = "skip(refine=False)"
    elif universe != "stock":
        refine_status = "skip(ETF不精排)"
    elif not main:
        refine_status = "skip(无可精排候选)"  # stock+refine 但 main 空
    elif _t_now - _t_enter > _TAIL_SKIP_ELAPSED:
        # buffett/DB 已耗超预算(如财报慢吞掉60s)→ 跳过网络尾段,保留未精排主清单,
        # 给尾段+组合+行为富集留出安全余量,把总耗时上界压稳(<120s)而非逼近客户端超时
        refine_status = "skip(已耗超预算,保留未精排清单)"
    else:
        quote_by_code = {}
        pool = main[:max(refine_pool, limit)]
        # 网络尾段(盘口+板块反查)套 _REFINE_TAIL_DEADLINE 硬墙钟 + _TAIL_INFLIGHT_TS 在途守卫:
        # 死网络挂起/并发送到也在此快速降级,保证后端先于客户端 120s/150s 超时返回。
        _tail = _run_refine_tail(pool, df, in_session, refine_pool, limit)
        if _tail is not None:
            main, refine_status, quote_by_code = _tail
        else:
            # 尾段超时或已有尾线程在途:保留未精排主清单并诚实降级,后续 _apply_combo/_enrich 照常跑
            refine_status = "skip(网络尾段超时/在途,保留未精排清单)"

    # 主清单路径新政加成(2026-09-21)：精排 skip/降级分支也附 policy/style/policy_event
    #   并按其重排。refine 成功时尾段 _apply_sector_heat 已含更强加成(含流动性)，不重复；
    #   仅当主清单"未精排"(refine=False / ETF 不精排 / 无可精排 / 超预算跳过 / 尾段超时)
    #   才补跑，使这些分支的政策/事件字段与排序与其他路径一致。失败/超时保留原排序。
    if universe == "stock" and main and not refine_status.startswith("ok"):
        style, as_of = _macro_style_ctx()
        _pb = _run_policy_bonus(main, in_session, style=style, as_of=as_of)
        if _pb is not None:
            main = _pb

    main = _apply_combo(main, universe, df, max_per_board, max_corr, limit,
                        combo_method=combo_method, close=close, board_map=board_map)
    main = _enrich_main_behavior(main, universe, days=days)

    def _clean_item(it):
        it["reasons"] = _build_reasons(it)
        it["dim_scores"] = {d: _to_float(v) for d, v in it.get("dim_scores", {}).items()}
        it["resonance"] = _to_float(it.get("resonance"))
        it.pop("_refine_score", None)  # 内部键清理
        it.pop("_final", None)  # 行业景气加成临时排序键清理
        return it

    main = [_clean_item(it) for it in main]
    by_dim = {d: [_clean_item(it) for it in lst] for d, lst in by_dim.items()}
    result = {"main": main, "by_dim": by_dim, "dims_available": dims_avail,
              "dim_status": dim_status, "min_dims": eff_min_dims,
              "refine_status": refine_status,
              "confidence_summary": conf_summary,
              "selection_mode": selection_mode,
              "selection_status": selection_status,
              "selection_note": selection_note,
              "eligible_count": eligible_count,
              "requested_limit": requested_limit,
              "excluded_summary": excluded_summary,
              "source_health": {str(d): dim_status.get(str(d), "") for d in (1, 2, 3, 4, 5)},
              "cand_disclaimer": _CAND_DISCLAIMER, "error": None}
    if universe == "stock" and main:
        try:
            _rs = pd.Series({str(it.get("code")): _to_float(it.get("resonance")) or 0.0
                             for it in main if it.get("code")})
            _rp = _to_pct(_rs).to_dict() if not _rs.empty else {}
            _RES_PCT_INDEX.clear()
            _RES_PCT_INDEX.update({str(c): float(v) for c, v in _rp.items()})
        except Exception:
            _RES_PCT_INDEX.clear()
    else:
        _RES_PCT_INDEX.clear()
    _RESULT_CACHE[_key] = (_now, result)
    return result
