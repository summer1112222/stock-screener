# -*- coding: utf-8 -*-
"""FastAPI 本地服务：板块/ETF 筛选接口 + 手动刷新 + meta。

启动: uvicorn api.server:app --reload --port 8000  (在 stock-screener 目录下)
合规: 每个数据响应都附 disclaimer + update_time，纯筛选无买卖点。
"""
from __future__ import annotations

import json
import math
import threading
import pandas as pd
from typing import Any

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import sys
from pathlib import Path
# 确保 stock-screener 根目录在 sys.path，便于 `from data import ...`
_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data import collector, db, history, portfolio, smart_money, watchlist  # noqa: E402
from data import research as research_data  # noqa: E402
from data import pytdx_client  # noqa: E402
from screener import engine, smart_money as sm_query, etf_screen  # noqa: E402
from screener.conditions import BOARD_FIELDS_CAT, ETF_FIELDS_CAT, STOCK_FIELDS_CAT, OPS  # noqa: E402
from backtest import (eval as bt_eval, engine as bt_engine, risk as bt_risk,  # noqa: E402
                      robust as bt_robust, candidates as bt_cand,
                      signals as bt_sig, buffett as bt_buf,
                      research as bt_research)
from backtest import tracker as bt_tracker  # noqa: E402
from screener.market_style import style_context as _style_context  # noqa: E402
from data.wealth import collect_products as _wealth_collect_products  # noqa: E402
from data.wealth import collect_nav as _wealth_collect_nav  # noqa: E402
from data.wealth import collect_ccb_products as _wealth_collect_ccb  # noqa: E402
from data.wealth import collect_njcb_products as _wealth_collect_njcb  # noqa: E402
from data.wealth import collect_deposits as _wealth_collect_deposits  # noqa: E402
from data.wealth import deposit_compare as _deposit_compare  # noqa: E402
from screener.wealth import wealth_rank as _wealth_rank  # noqa: E402

app = FastAPI(title="A股板块/ETF 筛选器(本地)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # 本地验证用，放开
    allow_methods=["*"],
    allow_headers=["*"],
)

DISCLAIMER = "仅公开数据筛选结果，不构成投资建议，不承诺收益，不输出买卖点。市场有风险，决策请独立判断。"


@app.on_event("startup")
def _startup_warm():
    """容器启动即后台预热 quality 缓存(用卷内已有 spot,不依赖 /api/refresh 完成)。

    refresh_all 在 akshare 被封时重试退避可>150s,若 warm 须等 refresh 完成则
    迟迟不触发。改为启动即用持久化 spot 预热:daemon 线程不阻塞启动,akshare 被封
    时 deadline 内填部分 buffett 缓存(落盘7天)也优于无;之后用户首次开"优质筛选"
    tab 命中缓存秒开。spot 为空(首次部署)则 shortlist 空→no-op,下次 refresh 后补。"""
    _warm_quality_cache_background()
    _backfill_lhb_recent_background()
    _warm_wealth_nav_background()
    _warm_wealth_njcb_backfill_background()

# 启动即建表，避免首次访问 /api/* (未经 /api/refresh) 时 "no such table" 500
db.init_db()


def _wrap(data: Any, extra: dict | None = None) -> dict:
    """统一响应包装：附 disclaimer + update_time。"""
    out = {
        "data": data,
        "update_time": db.last_update_time(),
        "disclaimer": DISCLAIMER,
    }
    if extra:
        out.update(extra)
    return out


@app.get("/api/meta")
def meta():
    return _wrap({"update_time": db.last_update_time()})


@app.get("/api/build-info")
def build_info():
    """部署诊断(只读):构建号/akshare版本/种子库/entrypoint 标记/SCREENER_DB。

    用于云托管排障——版本流量、镜像内容、entrypoint 是否执行一次看全;
    机械部署信息查询,非投资建议(默认 disclaimer)。
    """
    import os
    from importlib import metadata as _md
    from pathlib import Path as _P

    root = _P(__file__).resolve().parent.parent
    seed = root / "seed" / "stock.db"
    try:
        ak_ver = _md.version("akshare")
    except Exception:
        ak_ver = None  # type: ignore[assignment]
    try:
        build_id = (root / "BUILD_ID").read_text(encoding="utf-8").strip()
    except Exception:
        build_id = None
    try:
        marker = (root / "var" / "entrypoint_ran.txt").read_text(encoding="utf-8").strip()
    except Exception:
        marker = None
    return _wrap(
        {
            "build_id": build_id,
            "akshare": ak_ver,
            "screeener_db_env": os.environ.get("SCREENER_DB"),
            "cwd": os.getcwd(),
            "seed_exists": seed.exists(),
            "seed_size": seed.stat().st_size if seed.exists() else 0,
            "entrypoint_marker": marker,
        }
    )


import datetime as _dt  # noqa: E402


def _track_date() -> str:
    """清单追踪记录归属的交易日：今日非交易日(周末/节假日)回落到前一交易日，
    避免把当日清单归到无行情日期导致 fill_returns 错配到更早数据。"""
    try:
        from data.calendar import latest_trading_day
        return latest_trading_day(_dt.date.today())
    except Exception:
        return _dt.date.today().strftime("%Y-%m-%d")


def _domain_status(rows, latest, stale=False, has_old=True):
    """三态：red(空/失败) > yellow(stale 或非当日有旧) > green(当日非空)。"""
    if rows is None:
        return "red"
    if rows == 0:
        return "red" if not has_old else "yellow"
    if stale:
        return "yellow"
    if latest and latest.startswith(_dt.date.today().strftime("%Y-%m-%d")):
        return "green"
    if latest:
        return "yellow"
    return "green"


def _collect_health():
    """聚合 7 数据域健康（只读，单域失败不崩）。非荐股，默认 disclaimer。"""
    domains = {}
    try:
        with db.get_conn() as conn:
            def _q(sql):
                return conn.execute(sql).fetchone()
            def _n(t):
                try:
                    r = _q(f"SELECT COUNT(*) AS n FROM {t}")
                    return r["n"] if r else 0
                except Exception:
                    return None
            ut = db.last_update_time()
            ss, es = _n("stock_spot"), _n("etf_spot")
            domains["spot"] = {"stock": {"rows": ss}, "etf": {"rows": es},
                               "status": _domain_status((ss or 0)+(es or 0), ut)}
            try:
                # stock_daily 列名是 symbol(非 code),board_daily 是 name;etf_daily 是 code
                h = _q("SELECT COUNT(*) AS n, MIN(date) AS mn, MAX(date) AS mx, "
                       "COUNT(DISTINCT symbol) AS cc FROM stock_daily")
                etd, bdd = _n("etf_daily"), _n("board_daily")
                domains["history"] = {"rows": h["n"] if h else 0, "codes": h["cc"] if h else 0,
                                      "date_range": [h["mn"], h["mx"]] if h else [None, None],
                                      "etf_rows": etd, "board_rows": bdd,
                                      "status": "green" if h and h["n"] else "red"}
            except Exception as e:
                domains["history"] = {"status": "red", "err": str(e)}
            try:
                smr = _q("SELECT COUNT(*) AS n, MAX(date) AS d FROM smart_money_action")
                ch = smart_money.channel_status()
                any_stale = any(v.get("stale") for v in ch.values())
                any_red = any(not v.get("ok") and not v.get("last_ok_date") for v in ch.values())
                domains["smart_money"] = {"channels": ch, "rows": smr["n"] if smr else 0,
                                          "latest_date": smr["d"] if smr else "",
                                          "status": "red" if any_red else ("yellow" if any_stale else "green")}
            except Exception as e:
                domains["smart_money"] = {"status": "red", "err": str(e)}
            try:
                fa, fc = _n("financial_abstract_cache"), _n("fundamentals_cache")
                domains["fundamentals"] = {"abstract": {"hit": fa or 0}, "full": {"hit": fc or 0},
                                            "status": "green" if (fa or fc) else "red"}
            except Exception as e:
                domains["fundamentals"] = {"status": "red", "err": str(e)}
            try:
                rr = _q("SELECT COUNT(*) AS n, MAX(pub_date) AS d FROM research_report")
                domains["research"] = {"rows": rr["n"] if rr else 0, "latest": rr["d"] if rr else "",
                                       "status": _domain_status(rr["n"] if rr else 0, rr["d"] if rr else "")}
            except Exception as e:
                domains["research"] = {"status": "red", "err": str(e)}
            try:
                sl = _q("SELECT COUNT(*) AS n FROM st_list")
                domains["st_list"] = {"rows": sl["n"] if sl else 0,
                                      "status": _domain_status(sl["n"] if sl else 0, ut)}
            except Exception as e:
                domains["st_list"] = {"status": "red", "err": str(e)}
            try:
                pf = _q("SELECT COUNT(*) AS n FROM portfolio")
                domains["portfolio"] = {"positions": pf["n"] if pf else 0, "status": "green"}
            except Exception as e:
                domains["portfolio"] = {"status": "red", "err": str(e)}
    except Exception as e:
        for k in ("spot", "history", "smart_money", "fundamentals",
                  "research", "st_list", "portfolio"):
            domains.setdefault(k, {"status": "red", "err": str(e)})
    order = {"red": 0, "yellow": 1, "green": 2}
    overall = "green"
    for d in domains.values():
        s = d.get("status", "red")
        if order.get(s, 0) < order.get(overall, 2):
            overall = s
    return {"domains": domains, "update_time": db.last_update_time(),
            "last_refresh_time": db.last_update_time(), "overall": overall}


@app.get("/api/health")
def health():
    """数据健康聚合（只读）：各域新鲜度三态+overall。非荐股，默认 disclaimer。"""
    return _wrap(_collect_health())


def _collect_market():
    """市场温度快照 + 近 30 日趋势（只读，单域失败不崩）。
    涨跌停/两融/估值等公开事实，非择时信号。"""
    from data import market
    lat = market.latest()
    tr = market.trend(30)

    def _col(key):
        return [t.get(key) for t in tr]

    return {
        "latest": lat,
        "trend": {
            "dates": [t["date"] for t in tr],
            "up_count": _col("up_count"), "down_count": _col("down_count"),
            "zt_count": _col("zt_count"), "dt_count": _col("dt_count"),
            "zbgc_count": _col("zbgc_count"), "lb_max": _col("lb_max"),
            "margin_total": _col("margin_total"), "margin_chg": _col("margin_chg"),
            "pe": _col("pe"), "pe_pct": _col("pe_pct"),
            "days": len(tr),
        },
    }


@app.get("/api/market")
def market_route():
    """市场温度快照+近30日趋势（只读）。机械市场状态观察，非择时信号，默认 disclaimer。"""
    return _wrap(_collect_market())


@app.get("/api/fields")
def fields():
    """返回字段目录 + 运算符，供前端动态渲染条件表单。"""
    return _wrap({
        "board_fields": BOARD_FIELDS_CAT,
        "etf_fields": ETF_FIELDS_CAT,
        "stock_fields": STOCK_FIELDS_CAT,
        "ops": OPS,
        "categories": ["行业", "概念", "个股"],
        "indicators": ["今日", "5日", "10日"],
    })


@app.get("/api/boards")
def boards(category: str = Query("行业"),
           sort: str | None = Query("change_pct"),
           asc: bool = Query(False),
           limit: int = Query(20, ge=1, le=200),
           indicator: str = Query("今日")):
    res = engine.filter_boards(category=category, conditions=[], sort=sort,
                               asc=asc, limit=limit, indicator=indicator)
    return _wrap(res["rows"], {"category": category, "indicator": indicator,
                               "total": res["total"]})


@app.get("/api/board-stocks")
def board_stocks(board: str = Query(...), category: str = Query("行业")):
    """板块详情卡 + 成分股列表(同花顺直取)。
    东财成分股接口(stock_board_industry_cons_em)出口 IP 被 RemoteDisconnected 封死、
    无 THS 备援 → 改走同花顺静态表 thshy/gn 详情页(每页20可翻页)。
    THS 失败降级：返回板块详情+龙头股(无成分股)，诚实标 cons_error。
    机械聚合观察清单，非荐股非买卖信号，盈亏自负。"""
    from data import board_stocks as bs
    table = "concept_board" if category in ("概念", "concept") else "industry_board"
    rows = db.query_rows(table, where="name = ?", params=(board,))
    detail = rows[0] if rows else None
    leading_name = detail.get("leading_stock") if detail else None
    leading_code = None
    if leading_name:
        sp = db.query_rows("stock_spot", where="name = ?", params=(leading_name,))
        if sp:
            leading_code = sp[0].get("code")
    constituents, cons_err = [], None
    try:
        constituents = bs.fetch_constituents(board, category)
    except Exception as e:
        cons_err = f"{type(e).__name__}: {str(e)[:80]}"
    src = (constituents[0].get("source") if constituents else None) or "ths"
    return _wrap({
        "detail": detail, "board": board, "category": category,
        "leading_stock_code": leading_code, "leading_stock_name": leading_name,
        "constituents": constituents, "n_total": len(constituents),
        "source": src, "cons_error": cons_err,
        "note": "成分股优先东财直取(板名同源最准)；东财被封降级同花顺静态表(thshy/gn 每页20可翻页)",
    }, {"cand_disclaimer": "板块详情+成分股机械聚合，观察清单非荐股非买卖信号，盈亏自负。"})


@app.get("/api/chip")
def chip(code: str = Query(...), window: int = Query(60, ge=10, le=250)):
    """个股筹码分布(移动成交量加权成本)。
    依赖 stock_daily 历史(需先 /api/backtest/fetch 拉该 code)；无历史→need_history=True。
    合规:移动成本分布机械统计，非支撑/压力位预测，非买卖信号，盈亏自负。"""
    return _wrap(sm_query.chip_distribution(code, window),
                 {"cand_disclaimer": "移动成本分布机械统计，非支撑/压力位预测，非买卖信号，盈亏自负。"})


@app.get("/api/smart-money/behavior")
def smart_money_behavior(code: str = Query(...), days: int = Query(30, ge=5, le=180)):
    """主力行为时间序列(连续净流入/流出天数·累计净额·边际加速·多通道)。
    只读 smart_money_action。合规:机械统计非买卖信号,盈亏自负。"""
    return _wrap(sm_query.behavior_series(code, days),
                 {"cand_disclaimer": "主力行为序列机械统计，非买卖信号，盈亏自负。"})


@app.get("/api/stock-search")
def stock_search(q: str = Query("", min_length=1), limit: int = Query(10, ge=1, le=30)):
    """股票代码/名称模糊搜索(供前端输入框自动补全)。
    查 stock_spot，code LIKE OR name LIKE。机械查询非荐股。"""
    q = q.strip()
    if not q:
        return _wrap({"rows": [], "q": q})
    pat = f"%{q}%"
    rows = db.query_rows("stock_spot", where="code LIKE ? OR name LIKE ?", params=(pat, pat), limit=limit)
    return _wrap({"rows": [{"code": r.get("code"), "name": r.get("name")} for r in rows], "q": q})


@app.get("/api/etfs")
def etfs(sort: str | None = Query("turnover_amount"),
         asc: bool = Query(False),
         limit: int = Query(30, ge=1, le=200)):
    res = engine.filter_etfs(conditions=[], sort=sort, asc=asc, limit=limit)
    return _wrap(res["rows"], {"total": res["total"]})


@app.get("/api/screen")
def screen(category: str = Query("行业"),
           conditions: str | None = Query(None),  # JSON 字符串
           sort: str | None = Query("main_net_inflow"),
           asc: bool = Query(False),
           limit: int = Query(50, ge=1, le=500),
           indicator: str = Query("今日"),
           min_turnover: float = Query(5e7, ge=0),
           limit_pct: float = Query(9.9, ge=0, le=30),
           live: bool = Query(False)):
    try:
        conds = json.loads(conditions) if conditions else []
    except (json.JSONDecodeError, TypeError):
        return _wrap([], {"category": category, "total": 0,
                          "skipped": [f"conditions 非法 JSON: {conditions!r}"]})
    if not isinstance(conds, list):
        conds = [conds]
    if category in ("ETF", "etf"):
        res = engine.filter_etfs(conditions=conds, sort=sort, asc=asc, limit=limit)
        return _wrap(res["rows"], {"category": "ETF", "total": res["total"],
                                    "skipped": res["skipped"]})
    if category in ("stock", "个股"):
        res = engine.filter_stocks(conditions=conds, sort=sort, asc=asc, limit=limit,
                                   min_turnover=min_turnover, limit_pct=limit_pct,
                                   live=live)
        return _wrap(res["rows"], {"category": "个股", "total": res["total"],
                                    "skipped": res["skipped"],
                                    "live_source": res.get("live_source", "snapshot")})
    res = engine.filter_boards(category=category, conditions=conds, sort=sort,
                               asc=asc, limit=limit, indicator=indicator)
    return _wrap(res["rows"], {"category": category, "indicator": indicator,
                               "total": res["total"], "skipped": res["skipped"]})


_warm_lock = threading.Lock()


def _warm_quality_cache():
    """refresh 后同步预热 quality 缓存(供后台线程调用)。

    填两层缓存:
    1) buffett fundamentals_cache(7天TTL):对 shortlist 80 只(非全市场5200,
       CLAUDE.md"不进refresh"口径是对全市场,80只已在 quality 口径2用)调
       analyze_many 填财报缓存——之后用户开 tab 时 buffett 各只命中7天缓存秒回,
       不再每只耗15-20s拉 akshare。
    2) quality 结果缓存(默认参数,对齐前端 qLoad 下拉默认值):用户用默认设置
       开 tab 直接命中5min缓存秒回。
    预热失败不影响 refresh(用户开 tab 时按需重算,有 buffett 缓存兜底已快很多)。
    """
    if not getattr(bt_buf, "_AK_OK", False):
        return False
    try:
        from backtest import quality
        sl = bt_buf.shortlist_by_turnover(min_turnover=5e8, k=80)
        if sl:
            bt_buf.analyze_many(sl, deadline_s=120.0)  # 后台预热:deadline 更宽(120s)求更全缓存
        # 预填默认参数 quality 结果缓存(与前端 qLoad 默认下拉一致,refine 默认 True)
        quality.quality_rank(universe="stock", days=20, min_dims=2, min_turnover=5e7,
                             max_per_board=3, max_corr=0.85, limit=10, combo_method="greedy",
                             resonance_mode="greedy", dim_thresh=0.7, refine=True, refine_pool=50)
    except Exception:
        return False
    return True


def _warm_quality_cache_background():
    """后台 daemon 线程预热,不阻塞 refresh 响应;已在跑则跳过(非阻塞锁)。"""
    if not _warm_lock.acquire(blocking=False):
        return  # 上次预热仍在跑,跳过避免叠加
    def _run():
        try:
            _warm_quality_cache()
        finally:
            _warm_lock.release()
    threading.Thread(target=_run, daemon=True, name="warm-quality").start()


_lhb_lock = threading.Lock()


def _backfill_lhb_recent_background():
    """后台 daemon 补采龙虎榜 T+1 滞后缺口,不阻塞启动/refresh;已在跑则跳过。

    龙虎榜 T+1 发布,当日 refresh 常采不到当日榜单→次日 max(date) 落后于最近
    交易日;启动/refresh 后顺带补一次，把 max+1..最近交易日之间的缺失按交易日
    逐日补采入库(幂等,无榜日空)。失败不抛崩(补采是锦上添花)。"""
    if not _lhb_lock.acquire(blocking=False):
        return  # 上次补采仍在跑,跳过避免叠加
    def _run():
        try:
            smart_money.backfill_lhb_recent()
        except Exception:
            pass
        finally:
            _lhb_lock.release()
    threading.Thread(target=_run, daemon=True, name="backfill-lhb").start()


@app.api_route("/api/refresh", methods=["GET", "POST"])
def refresh():
    """手动触发全量采集刷新。

    兼容 GET(浏览器地址栏直接触发) 与 POST(脚本/curl)，本地原型刷新幂等。
    refresh 后后台预热 quality 缓存(不阻塞响应),使首次开"优质筛选"tab 秒开。
    """
    report = collector.refresh_all()
    _backfill_lhb_recent_background()
    _warm_quality_cache_background()
    _warm_wealth_nav_background()
    return _wrap(report)


# ==================================================================
# 理财产品观察 —— 机械排序观察清单,非推荐非保本,业绩基准≠实际收益
# ==================================================================
WEALTH_CAND_DISCLAIMER = ("理财产品机械排序观察清单，非推荐非保本承诺，"
                          "业绩比较基准不代表实际收益和未来表现，理财有风险，"
                          "盈亏自负")

_wealth_nav_lock = threading.Lock()
_wealth_njcb_lock = threading.Lock()


def _warm_wealth_njcb_backfill_background():
    """南银首次全量回填(空库触发):公告列表数千条×PDF≈数小时,后台跑
    不阻塞任何请求;已有足量 njcb 数据(≥100 行)时跳过(日常增量走
    refresh)。失败静默(下次启动再试)。"""
    try:
        n = len(db.query_rows("wealth_product", where="bank = 'njcb'"))
    except Exception:
        n = 0
    if n >= 100:
        return  # 已回填
    if not _wealth_njcb_lock.acquire(blocking=False):
        return

    def _run():
        try:
            _wealth_collect_njcb(full=True)
        except Exception:
            pass
        finally:
            _wealth_njcb_lock.release()
    threading.Thread(target=_run, daemon=True,
                     name="warm-wealth-njcb").start()


def _warm_wealth_nav_background():
    """后台 daemon 补采宁银理财净值公告,不阻塞启动/refresh;已在跑则跳过。

    净值 zip 下载较重(每链接列表页+详情页+zip 三请求)且受官网反爬挑战,
    放后台绝不阻塞 /api/wealth 请求(死网络下请求仍秒回 DB 排序,
    不走 quality 尾段 120s AbortError 老路)。失败仅静默(锦上添花)。"""
    if not _wealth_nav_lock.acquire(blocking=False):
        return

    def _run():
        try:
            _wealth_collect_nav()
        except Exception:
            pass
        finally:
            _wealth_nav_lock.release()
    threading.Thread(target=_run, daemon=True, name="warm-wealth-nav").start()


@app.get("/api/wealth")
def wealth(group: str = Query("fixed", description="分档: live|fixed|aggressive"),
           days_min: int | None = Query(90, description="固收档期限下限(天)"),
           days_max: int | None = Query(400, description="固收档期限上限(天)"),
           risk_max: int | None = Query(None, description="风险等级上限1-5"),
           issuer: str | None = Query(None, description="发行机构精确过滤"),
           keyword: str | None = Query(None, description="名称/代码包含"),
           limit: int = Query(50, description="返回行数上限"),
           bank: str | None = Query(None, description="银行: 空=全部|nbcb|ccb|njcb"),
           refresh: bool = Query(False, description="true=同步强制拉最新快照(约1分钟)")):
    """多银行在售理财产品三档机械排序(spec: 2026-12-06-nbcb-wealth)。

    数据源为各行官网公开披露接口(零登录态);快照过期时 DB 秒回
    附 stale 标注(不自动触网防死网络挂起);refresh=true 同步拉取——
    按当前 bank 参数拉对应银行(缺省拉宁波,两行都拉会超前端 120s 兜底),
    受接口限流分页间隔(10s/页)约束实际约 1 分钟,前端 AbortController
    120s 兜底,超时后采集仍在后台完成写库。"""
    collect_error = ""
    if refresh:
        if bank == "ccb":
            _n, ok, err = _wealth_collect_ccb()
        elif bank == "njcb":
            _n, ok, err = _wealth_collect_njcb()
        else:
            _n, ok, err = _wealth_collect_products()
        if not ok and err:
            collect_error = err
    result = _wealth_rank(group=group, days_min=days_min, days_max=days_max,
                          risk_max=risk_max, issuer=issuer, keyword=keyword,
                          limit=limit, bank=bank or None)
    if collect_error:
        result["collect_error"] = collect_error
    return _wrap(result, {"cand_disclaimer": WEALTH_CAND_DISCLAIMER})


@app.get("/api/deposit")
def deposit(refresh: bool = Query(False, description="true=同步拉三家利率表(轻量秒级)")):
    """存款挂牌利率横比(宁波/南银自动采集,建行静态录入诚实标注)。

    同 (category, term) 跨行利率并排+最优行标注;机械汇总,
    以银行实际执行利率为准。"""
    collect_error = ""
    if refresh:
        rep = _wealth_collect_deposits()
        errs = [f"{k}:{v['err']}" for k, v in rep.items()
                if not v.get("ok") and v.get("err")]
        if errs:
            collect_error = "; ".join(errs)[:200]
    result = _deposit_compare()
    if collect_error:
        result["collect_error"] = collect_error
    return _wrap(result, {"cand_disclaimer": WEALTH_CAND_DISCLAIMER})


class _DepositManual(BaseModel):
    """手工录入大额存单(App 内看到当期利率时录入,渠道不官网披露)。"""
    bank: str
    term: str
    term_days: int
    rate: float
    min_amount: float | None = None
    category: str = "大额存单"


_MANUAL_DEPOSIT_BANKS = {"nbcb", "njcb", "ccb"}


@app.post("/api/deposit")
def deposit_manual(item: _DepositManual):
    """手工维护大额存单利率(仅 category=大额存单,防误改自动采集行)。

    大额存单额度/利率实时变动且仅在银行 App/网银内展示,无官网公开源
    (三家侦察确认:南银通知停更 2024-12 且无要素/宁波纯壳/建行同类);
    用户在 App 看到当期利率时录入,同键 POST 覆盖更新幂等。"""
    from datetime import date as _date

    from fastapi import HTTPException
    if item.bank not in _MANUAL_DEPOSIT_BANKS:
        raise HTTPException(status_code=400, detail=f"未知银行: {item.bank}")
    if item.category != "大额存单":
        raise HTTPException(
            status_code=400,
            detail="手工录入仅限大额存单(防误改自动采集行)")
    if not (0 < item.rate <= 0.05):
        raise HTTPException(status_code=400, detail="rate 超出合理范围(0~5%)")
    if item.term_days < 0 or item.term_days > 3650:
        raise HTTPException(status_code=400, detail="term_days 超出合理范围")
    row = {
        "bank": item.bank, "category": "大额存单", "term": item.term,
        "term_days": item.term_days, "rate": item.rate,
        "min_amount": item.min_amount, "source": "手工录入",
        "fetch_date": _date.today().isoformat(),
    }
    db.upsert_rows("wealth_deposit", [row])
    return _wrap({"saved": True, "row": row})


# ==================================================================
# 回测研究接口 —— 仅历史研究，不输出买卖点、不承诺收益、不自动下单
# ==================================================================
BT_DISCLAIMER = ("历史回测/因子评价结果不预示未来表现，不构成投资建议，"
                 "不承诺收益，不输出买卖点。")

BACKTEST_FACTORS = ["momentum_n", "volatility_n", "turnover_n", "activity", "momentum",
                    "reversal_5", "reversal_20", "amihud_20", "rel_strength_20"]


class BTFetchReq(BaseModel):
    universe: str  # ETF / stock / board
    codes: list[str]
    start: str = "20200101"
    end: str = "20240101"


class BTEvalReq(BaseModel):
    universe: str
    codes: list[str]
    factor: str = "momentum_n"
    n: int = 20
    n_groups: int = 5
    start: str = "20200101"
    end: str = "20240101"


class FactorResearchReq(BaseModel):
    universe: str
    codes: list[str]
    factor: str = "momentum_n"
    n: int = 20
    n_groups: int = 5
    forward_days: list[int] = [1, 5, 10, 20]
    start: str = "20200101"
    end: str = "20240101"
    train_frac: float = 0.6


class BTRunReq(BaseModel):
    universe: str
    codes: list[str]
    factor: str = "momentum_n"
    n: int = 20
    topn: int = 10
    freq: str = "M"  # M/W/Q
    start: str = "20200101"
    end: str = "20240101"
    benchmark: str | None = "sh000300"
    cost_bps: float = 30.0
    execution_mode: str = "close"
    delisted_codes: list[str] | None = None


@app.post("/api/backtest/fetch")
def bt_fetch(req: BTFetchReq):
    """抓取历史日线落库(ETF/个股新浪可用，板块 best-effort)。"""
    report = history.fetch_history(req.universe, req.codes, req.start, req.end)
    return _wrap(report, {"bt_disclaimer": BT_DISCLAIMER})


@app.post("/api/research/factor")
def factor_research_route(req: FactorResearchReq):
    """因子有效性研究：多前瞻周期 IC/Rank IC/分层与训练测试统计。"""
    try:
        res = bt_research.run_factor_research(
            universe=req.universe,
            codes=req.codes,
            factor=req.factor,
            start=req.start,
            end=req.end,
            forward_days=req.forward_days,
            n=req.n,
            n_groups=req.n_groups,
            train_frac=req.train_frac,
        )
    except Exception as exc:
        res = {"status": "error", "message": f"因子研究失败: {exc}", "horizons": {}}
    return _wrap(res, {"bt_disclaimer": BT_DISCLAIMER})


@app.post("/api/backtest/eval")
def bt_eval_route(req: BTEvalReq):
    """因子评价：IC/IR/分档多空。"""
    close = bt_eval.load_panel(req.universe, req.codes, req.start, req.end, "close")
    if close.empty:
        return _wrap({"error": "无历史数据，先 /api/backtest/fetch"},
                     {"bt_disclaimer": BT_DISCLAIMER})
    amount = bt_eval.load_panel(req.universe, req.codes, req.start, req.end, "amount")
    factor = bt_eval.compute_factor(close, req.factor,
                                    params={"n": req.n}, amount=amount)
    fwd = bt_eval.forward_returns(close, req.n)
    ics = bt_eval.ic_series(factor, fwd)
    summary = bt_eval.ic_summary(ics)
    dec = bt_eval.decile_backtest(factor, fwd, req.n_groups)
    boot = bt_robust.bootstrap_ic(ics)
    return _wrap({
        "ic_summary": summary,
        "decile": dec,
        "bootstrap_ic": boot,
        "factor": req.factor, "n": req.n,
        "factors": BACKTEST_FACTORS,
        "survivorship": bt_robust.survivorship_status(),
    }, {"bt_disclaimer": BT_DISCLAIMER})


@app.post("/api/backtest/run")
def bt_run(req: BTRunReq):
    """topN 等权回测 → 净值/风控/换手。"""
    close = bt_eval.load_panel(req.universe, req.codes, req.start, req.end, "close")
    if close.empty:
        return _wrap({"error": "无历史数据，先 /api/backtest/fetch"},
                     {"bt_disclaimer": BT_DISCLAIMER})
    amount = bt_eval.load_panel(req.universe, req.codes, req.start, req.end, "amount")
    open_prices = None
    if req.execution_mode == "next_open":
        open_prices = bt_eval.load_panel(req.universe, req.codes, req.start, req.end, "open")
        if open_prices.empty:
            return _wrap({"error": "next_open 模式需要历史开盘价"},
                         {"bt_disclaimer": BT_DISCLAIMER})
    factor = bt_eval.compute_factor(close, req.factor,
                                    params={"n": req.n}, amount=amount)
    bench = None
    if req.benchmark:
        bdf, _ok, _ = history.fetch_benchmark_hist(req.benchmark, req.start, req.end)
        if _ok and not bdf.empty and "close" in bdf.columns:
            bench = bdf.set_index("date")["close"].astype(float)
    res = bt_engine.run_backtest(close, factor, topn=req.topn,
                                 freq=req.freq, benchmark=bench,
                                 cost_bps=req.cost_bps,
                                 delisted_codes=req.delisted_codes,
                                 open_prices=open_prices,
                                 execution_mode=req.execution_mode)
    eq = pd.Series(res.get("equity_curve", {})).astype(float).sort_index()
    bench_nav = pd.Series(res.get("benchmark_curve", {}))
    bench_nav = bench_nav.astype(float).sort_index() if len(bench_nav) else None
    res["risk"] = bt_risk.risk_metrics(eq, bench_nav)
    res["factor"] = req.factor
    res["factors"] = BACKTEST_FACTORS
    res["survivorship"] = bt_robust.survivorship_status()
    return _wrap(res, {"bt_disclaimer": BT_DISCLAIMER})


@app.get("/api/candidates")
def candidates(universe: str = Query("ETF"),
               factor: str = Query("change_pct"),
               codes: str | None = Query(None),  # 逗号分隔，历史因子必填
               n: int = Query(20, ge=1, le=250),
               sort: str = Query("desc"),
               limit: int = Query(20, ge=1, le=500),
               tradable: bool = Query(False),
               min_turnover: float = Query(5e7, ge=0),
               limit_pct: float = Query(9.9, ge=0, le=30),
               multi_fields: str | None = Query(None)):
    """候选池：按因子排序的观察清单(非推荐)。

    spot 因子(ETF/stock: change_pct/turnover_amount/turnover_rate/pe/pb/市值 等)走 spot 快照；
    历史因子(momentum_n 等)走 *_daily，需 codes。tradable=true 预筛可交易性。
    factor=multi_z 时 multi_fields 指定合成字段(逗号分隔)。
    """
    code_list = [c.strip() for c in codes.split(",")] if codes else None
    mf = [f.strip() for f in multi_fields.split(",")] if multi_fields else None
    res = bt_cand.rank_candidates(universe, factor, code_list, n, sort, limit,
                                 tradable, min_turnover, limit_pct,
                                 multi_fields=mf)
    return _wrap(res["rows"], {
        "universe": res.get("universe"), "factor": res.get("factor"),
        "mode": res.get("mode"), "total": len(res["rows"]),
        "tradable": res.get("tradable"), "error": res.get("error"),
        "cand_disclaimer": res.get("disclaimer", ""),
    })


# ==================================================================
# 信号扫描 / 持仓跟踪 / 历史K线 —— 个人本地分析用
# ==================================================================
class BTPortfolioReq(BaseModel):
    code: str
    name: str = ""
    buy_date: str
    buy_price: float
    shares: float
    note: str = ""
    stop_loss: float | None = None
    take_profit: float | None = None


class BTSignalReq(BaseModel):
    universe: str = "stock"
    codes: list[str]
    signal_types: list[str] | None = None
    min_hits: int = 1


@app.post("/api/signals")
def signals(req: BTSignalReq):
    """扫描今日触发买卖信号的标的(需先 /api/backtest/fetch 拉历史)。个人本地规则触发。
    min_hits≥2 仅保留同日多信号共振的标的。非买卖点。"""
    res = bt_sig.scan_signals(req.universe, req.codes, req.signal_types,
                              min_hits=req.min_hits)
    return _wrap(res["rows"], {
        "n_scanned": res.get("n_scanned"), "error": res.get("error"),
        "min_hits": res.get("min_hits"),
        "signal_types": res.get("signal_types"),
        "cand_disclaimer": "规则机械触发，非AI推荐，不构成投资建议，盈亏自负。",
    })


class BtSignalsReq(BaseModel):
    universe: str
    codes: list[str]
    signal_types: list[str] | None = None
    k_days: int = 5
    benchmark: str | None = "sh000300"
    min_hits: int = 1
    stop_loss: float | None = None
    fee_bps: float = 0
    execution_mode: str = "close"


@app.post("/api/signals/backtest")
def bt_signals_route(req: BtSignalsReq):
    """信号历史胜率回测：对每信号扫历史触发点 t→t+k 收益统计。
    min_hits≥2 追加 combo≥N 共振行；stop_loss 止损截断；fee_bps 双边费率。
    合规：历史触发统计事实，非预测，非买卖点。"""
    res = bt_sig.backtest_signals(req.universe, req.codes, req.signal_types,
                                  k_days=req.k_days, benchmark=req.benchmark,
                                  min_hits=req.min_hits, stop_loss=req.stop_loss,
                                  fee_bps=req.fee_bps,
                                  execution_mode=req.execution_mode)
    return _wrap(res.get("rows", res), {
        "n_scanned": res.get("n_scanned"), "error": res.get("error"),
        "k_days": res.get("k_days"), "signals": res.get("signals"),
        "execution_mode": res.get("execution_mode"),
        "cand_disclaimer": "历史触发统计事实，非预测，不构成投资建议，盈亏自负。",
    })


@app.get("/api/portfolio")
def portfolio_list():
    return _wrap(portfolio.list_positions())


@app.post("/api/portfolio")
def portfolio_add(req: BTPortfolioReq):
    pos = portfolio.add_position(req.code, req.name, req.buy_date,
                                req.buy_price, req.shares, req.note,
                                req.stop_loss, req.take_profit)
    return _wrap(pos)


@app.delete("/api/portfolio/{pid}")
def portfolio_close(pid: int):
    ok = portfolio.close_position(pid)
    return _wrap({"closed": ok, "id": pid})


class PortfolioAlertReq(BaseModel):
    alert_hi: float | None = None
    alert_lo: float | None = None


@app.patch("/api/portfolio/{pid}")
def portfolio_alert(pid: int, req: PortfolioAlertReq):
    """更新持仓到价提醒价位（用户自设规则，非买卖点）。默认 disclaimer。"""
    ok = portfolio.set_alert(pid, req.alert_hi, req.alert_lo)
    return _wrap({"updated": ok, "id": pid,
                  "alert_hi": req.alert_hi, "alert_lo": req.alert_lo})



class PortfolioRiskReq(BaseModel):
    stop_loss: float | None = None
    take_profit: float | None = None


@app.patch("/api/portfolio/{pid}/risk")
def portfolio_risk(pid: int, req: PortfolioRiskReq):
    ok = portfolio.set_risk(pid, req.stop_loss, req.take_profit)
    return _wrap({"updated": ok, "id": pid})


class WatchlistReq(BaseModel):
    code: str
    name: str = ""
    note: str = ""


@app.get("/api/watchlist")
def watchlist_list():
    """自选股观察清单(本地)。机械观察清单，非荐股非买卖信号。"""
    return _wrap(watchlist.list_items())


@app.post("/api/watchlist")
def watchlist_add(req: WatchlistReq):
    """加入自选(同 code 已存在则更新，不重复)。非荐股非买卖信号。"""
    return _wrap(watchlist.add(req.code, req.name, req.note))


@app.delete("/api/watchlist/{wid}")
def watchlist_remove(wid: int):
    ok = watchlist.remove(wid)
    return _wrap({"removed": ok, "id": wid})


class WLAlertReq(BaseModel):
    alert_hi: float | None = None
    alert_lo: float | None = None


@app.patch("/api/watchlist/{wid}")
def watchlist_alert(wid: int, req: WLAlertReq):
    """更新自选到价提醒价位（用户自设规则，非买卖点）。默认 disclaimer。"""
    ok = watchlist.set_alert(wid, req.alert_hi, req.alert_lo)
    return _wrap({"updated": ok, "id": wid,
                  "alert_hi": req.alert_hi, "alert_lo": req.alert_lo})


@app.get("/api/watchlist/live")
def watchlist_live():
    """自选股批量实时行情(tdx 直取,盘中秒级)+alert 越线机械标记。
    tdx 空→降级 spot 陈旧快照。机械行情汇总+用户自设价位标记,非买卖信号,盈亏自负。"""
    from backtest import quality
    items = watchlist.list_items()  # 已含 name/alert_hi/alert_lo
    in_session = quality._is_in_session()
    _wl_d = "自选股实时行情机械汇总+用户自设价位越线机械标记,观察清单非荐股非买卖信号,盈亏自负。"
    if not items:
        return _wrap({"rows": [], "in_session": in_session}, {"cand_disclaimer": _wl_d})
    codes = [it["code"] for it in items]
    name_map = {it["code"]: it["name"] for it in items}
    alert_map = {it["code"]: (it["alert_hi"], it["alert_lo"]) for it in items}
    qmap = {}
    quote_err = None
    try:
        qs = pytdx_client.get_quote(codes)
        qmap = {q.get("code"): q for q in qs} if qs else {}
    except Exception as e:
        quote_err = f"{type(e).__name__}: {str(e)[:80]}"
    if not qmap and not quote_err:
        quote_err = "通达信未连接或无行情"
    # tdx 空时降级 spot 陈旧快照
    spot_map = {}
    if not qmap:
        ph = ",".join("?" * len(codes))
        for tbl in ("stock_spot", "etf_spot"):
            try:
                with db.get_conn() as conn:
                    sr = conn.execute(
                        f"SELECT code, latest_price FROM {tbl} WHERE code IN ({ph})",
                        codes).fetchall()
                for x in sr:
                    if x["latest_price"] is not None and x["code"] not in spot_map:
                        spot_map[x["code"]] = x["latest_price"]
            except Exception:
                pass

    def _num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    rows = []
    for c in codes:
        hi, lo = alert_map.get(c, (None, None))
        q = qmap.get(c) or {}
        price = _num(q.get("price"))
        prev_close = _num(q.get("last_close"))
        src = "tdx"
        if price is None and not qmap and c in spot_map:
            price = _num(spot_map[c])
            src = "spot陈旧"
        change = (price - prev_close) if (price is not None and prev_close) else None
        change_pct = (change / prev_close * 100) if (change is not None and prev_close) else None
        name = name_map.get(c) or q.get("name") or ""
        alert_hit = None
        if price is not None:
            if hi is not None and price >= hi:
                alert_hit = "hi"
            elif lo is not None and price <= lo:
                alert_hit = "lo"
        rows.append({"code": c, "name": name, "price": price, "prev_close": prev_close,
                     "change": change, "change_pct": change_pct,
                     "alert_hi": hi, "alert_lo": lo, "alert_hit": alert_hit,
                     "quote_source": src})
    out = {"rows": rows, "in_session": in_session}
    if quote_err and not qmap and not spot_map:
        out["quote_error"] = quote_err
    return _wrap(out, {"cand_disclaimer": _wl_d})


@app.get("/api/watchlist/signals")
def watchlist_signals():
    """批量信号扫描 watchlist 全体(个股/ETF 分拆 universe)。
    依赖 *_daily 历史(需先 /api/backtest/fetch)。机械扫描非AI推荐,盈亏自负。"""
    codes = watchlist.list_codes()
    if not codes:
        return _wrap({"rows": [], "n_scanned": 0, "error": None},
                     {"cand_disclaimer": "批量机械信号扫描,非AI推荐,不构成投资建议,盈亏自负。"})
    stock_codes = [c for c in codes if not watchlist._is_etf(c)]
    etf_codes = [c for c in codes if watchlist._is_etf(c)]
    rows, n_scanned, err = [], 0, None
    for uni, cs in (("stock", stock_codes), ("etf", etf_codes)):
        if not cs:
            continue
        try:
            res = bt_sig.scan_signals(uni, cs)
            for row in res.get("rows", []):
                row["universe"] = uni
                rows.append(row)
            n_scanned += res.get("n_scanned", 0) or 0
            if res.get("error"):
                err = res["error"]
        except Exception as e:
            err = f"{uni}: {type(e).__name__}: {str(e)[:60]}"
    return _wrap({"rows": rows, "n_scanned": n_scanned, "error": err},
                 {"cand_disclaimer": "批量机械信号扫描,非AI推荐,不构成投资建议,盈亏自负。"})


# ------------------------------------------------------------------
# 主力动向（游资/国家队/外资/资金流）—— 观察清单，非荐股
# ------------------------------------------------------------------
SM_CAND_DISCLAIMER = "主力动向观察清单，机械归类，非荐股非买卖信号，盈亏自负。"


@app.get("/api/smart-money/today")
def sm_today(date: str | None = Query(None),
             channel: str | None = Query(None),
             market: str | None = Query(None),
             days: int = Query(7, ge=1, le=90),
             limit: int = Query(1000, ge=0, le=100000)):
    res = sm_query.today_list(date, channel, market, days=days, limit=limit)
    # 默认参数组合 → 落库追踪样本(仅头部前20,机械记录,不改变响应)
    try:
        _sm_params = {"date": date, "channel": channel, "market": market,
                      "days": days, "limit": limit}
        if res.get("rows"):
            _heads = [{"code": r.get("code"), "name": r.get("name"),
                       "score": r.get("amount"), "quality_pct": r.get("quality_pct")}
                      for r in res["rows"][:20]]
            _sm_default = bt_tracker.is_default_params("smart_money", _sm_params)
            bt_tracker.record_list("smart_money",
                                   bt_tracker.suffixed_mode("today", _sm_default),
                                   _track_date(), _heads)
    except Exception:
        pass
    return _wrap(res["rows"], {
        "total": res["total"], "date": res.get("date", date),
        "days": days, "limit": limit,
        "cand_disclaimer": SM_CAND_DISCLAIMER,
        "style_context": _style_context()})


@app.get("/api/smart-money/radar")
def sm_radar(days: int = Query(5, ge=1, le=90),
             market: str | None = Query(None),
             limit: int = Query(50, ge=1, le=500),
             min_turnover: float = Query(5e7, ge=0)):
    from screener.smart_money import radar
    res = radar(days=days, market=market, limit=limit, min_turnover=min_turnover)
    return _wrap(res.get("rows", []), {
        "total": res.get("total", 0), "date": res.get("date"),
        "days": days, "market": market,
        "cand_disclaimer": "多通道资金共振机械统计，非买卖信号，盈亏自负。"})


@app.post("/api/smart-money/refresh")
def sm_refresh(channel: str | None = Query(None)):
    """主力动向刷新。channel 逗号分隔时只刷指定通道(单通道按需刷新,标 partial,
    不刷新全局 update_time 避免误导全量已更新);省略=全量6通道。"""
    chs = [c.strip() for c in channel.split(",") if c.strip()] if channel else None
    report = smart_money.refresh_today(channels=chs)
    return _wrap(report, {"cand_disclaimer": SM_CAND_DISCLAIMER})


@app.get("/api/smart-money/channels")
def sm_channels():
    # channel_status() 叠加 DB 实况，防容器重启后内存态全「未采集」误显灰
    return _wrap(smart_money.channel_status())


@app.get("/api/smart-money/seats")
def sm_seats(period: str = Query("近一月")):
    """游资营业部龙虎榜统计(席位级,按需 on-demand)：上榜次数/买入额/卖出额/净额。
    机械汇总,非荐股非买卖信号。period ∈ 近一月/近三月/近六月/近一年。"""
    res = smart_money.collect_seats(period)
    return _wrap(res.get("rows", []), {
        "total": res.get("total", 0), "period": period,
        "error": res.get("error"),
        "cand_disclaimer": SM_CAND_DISCLAIMER})


@app.get("/api/smart-money/seats-stocks")
def sm_seats_stocks(date: str | None = Query(None)):
    """游资追逐个股(席位明细,按需 on-demand):对该日龙虎榜个股逐个取买入席位。
    慢(N股×1调用),仅个股(ETF不上龙虎榜)。机械汇总,非荐股。"""
    res = smart_money.collect_seats_stocks(date)
    return _wrap(res.get("rows", []), {
        "total": res.get("total", 0), "date": res.get("date"),
        "error": res.get("error"),
        "cand_disclaimer": SM_CAND_DISCLAIMER})


@app.get("/api/smart-money/phase")
def smart_money_phase(code: str = Query(..., description="股票代码")):
    from screener.smart_money import main_force_phase
    return _wrap(main_force_phase(code),
                 {"cand_disclaimer": "主力阶段机械判定(计分制),研究观察非买卖信号,盈亏自负。"})


@app.get("/api/smart-money/seat-winrate")
def smart_money_seat_winrate(actor: str = Query(..., description="席位/游资名"),
                             k: int = Query(5), days: int = Query(180)):
    from screener.smart_money import seat_winrate
    return _wrap(seat_winrate(actor, k=k, days=days),
                 {"cand_disclaimer": "席位历史胜率统计事实,非预测,盈亏自负。"})


@app.get("/api/smart-money/board-link")
def smart_money_board_link(code: str = Query(..., description="股票代码")):
    from screener.smart_money import board_money_link
    return _wrap(board_money_link(code),
                 {"cand_disclaimer": "板块-个股资金联动机械统计,非买卖信号,盈亏自负。"})


# ------------------------------------------------------------------
# ST名单 / 高管增减持 / 限售解禁 / 研报评级 / 千股千评（观察清单口径）
# ------------------------------------------------------------------
@app.get("/api/st-list")
def st_list():
    rows = db.query_rows("st_list", order_by="st_type, change_pct DESC")
    return _wrap({"rows": rows}, {"total": len(rows)})


@app.get("/api/management")
def management(days: int = 30):
    """高管增减持(主力动向观察清单口径)。"""
    res = sm_query.top_by_amount(days=days, channel="高管增减持", limit=100)
    return _wrap(res, {"cand_disclaimer": SM_CAND_DISCLAIMER})


@app.get("/api/share-unlock")
def share_unlock(month: str | None = None, code: str | None = None):
    """限售解禁按 as_of 月份查(主力动向观察清单口径)。"""
    res = sm_query.unlock_by_month(month=month, code=code)
    extra = {"cand_disclaimer": SM_CAND_DISCLAIMER}
    if isinstance(res, dict):
        for k in ("month", "total_amount", "total"):
            if k in res:
                extra[k] = res[k]
    return _wrap(res, extra)


@app.get("/api/research")
def research(code: str | None = None, days: int = 30, limit: int = 200):
    """研报评级(机构视角机械汇总,非荐股)。"""
    res = research_data.query_reports(code=code, days=days, limit=limit)
    return _wrap(res, {"cand_disclaimer":
        "机构研报评级机械汇总，非荐股非买卖信号，盈亏自负。"})


@app.get("/api/comments")
def comments(code: str):
    """千股千评(机构视角机械汇总,非荐股)。"""
    res = research_data.fetch_comments(code)
    return _wrap(res, {"cand_disclaimer":
        "千股千评机构视角机械汇总，非荐股非买卖信号，盈亏自负。"})


# ------------------------------------------------------------------
# 优质选股筛选（多口径共振机械排序，非荐股）
# ------------------------------------------------------------------
@app.get("/api/quality")
def quality_screen(universe: str = Query("stock"), days: int = Query(20),
                   min_dims: int = Query(2), min_turnover: float = Query(5e7),
                   max_per_board: int = Query(3), max_corr: float = Query(0.85),
                   limit: int = Query(10, ge=1, le=100), combo_method: str = Query("greedy"),
                   resonance_mode: str = Query("greedy"),
                   dim_thresh: float = Query(0.7, ge=0.0, le=1.0),
                   refine: bool = Query(True), refine_pool: int = Query(50),
                   strict_quality: bool = Query(True, description="严格模式：过滤低可信度/未过硬门槛标的"),
                   min_confidence: float = Query(0.50, ge=0.0, le=1.0,
                                                 description="严格模式下最低数据可信度分"),
                   risk_penalty: bool = Query(True, description="按风险旗标调整 adjusted_resonance")):
    from backtest import quality
    res = quality.quality_rank(
        universe=universe, days=days, min_dims=min_dims,
        min_turnover=min_turnover, max_per_board=max_per_board,
        max_corr=max_corr, limit=limit, combo_method=combo_method,
        resonance_mode=resonance_mode,
        dim_thresh=dim_thresh, refine=refine, refine_pool=refine_pool,
        strict_quality=strict_quality, min_confidence=min_confidence,
        risk_penalty=risk_penalty)
    # 默认参数组合 → 落库追踪样本(仅机械记录,不改变响应)
    try:
        qparams = {"universe": universe, "days": days, "min_dims": min_dims,
                   "min_turnover": min_turnover, "max_per_board": max_per_board,
                   "max_corr": max_corr, "limit": limit,
                   "combo_method": combo_method, "resonance_mode": resonance_mode,
                   "dim_thresh": dim_thresh, "refine": refine, "refine_pool": refine_pool,
                   "strict_quality": strict_quality, "min_confidence": min_confidence,
                   "risk_penalty": risk_penalty}
        if res.get("main"):
            _q_default = bt_tracker.is_default_params("quality", qparams)
            bt_tracker.record_list("quality",
                                   bt_tracker.suffixed_mode(res.get("selection_mode") or "strict", _q_default),
                                   _track_date(),
                                   res["main"])
    except Exception:
        pass
    return _wrap(res, {"cand_disclaimer": res.get("cand_disclaimer",
                       "多口径共振机械排序观察清单，非荐股非买卖信号，盈亏自负。"),
                       "style_context": _style_context()})


@app.get("/api/etf-screen")
def etf_screen_route(universe: str = Query("ETF"), mode: str = Query("long"),
                     limit: int = Query(50), days: int = Query(365),
                     codes: str = Query("")):
    """ETF/QDII 长短清单筛选路由。mode=long 填 long_term，mode=short 填 short_term。

    机械排序观察清单，非荐股非买卖信号。
    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()] if codes else None
    r = etf_screen.etf_screen_rank(
        universe=universe, mode=mode, limit=limit, days=days, codes=code_list)
    return _wrap(r, {"cand_disclaimer":
        "ETF/QDII 长短清单机械排序观察清单，非荐股非买卖信号，盈亏自负。"})


@app.get("/api/nextday-strong")
def nextday_strong(universe: str = Query("stock"),
                   limit: int = Query(50, ge=1, le=200),
                   days: int = Query(30, ge=5, le=120),
                   min_change_pct: float = Query(5.0, ge=0.0, le=20.0),
                   min_turnover: float = Query(3.0, ge=0.0, le=50.0),
                   max_price: float = Query(50.0, ge=1.0, le=5000.0),
                   min_mv: float = Query(10.0, ge=0.0, le=1000.0),
                   max_mv: float = Query(200.0, ge=10.0, le=100000.0),
                   max_pe: float = Query(150.0, ge=0.0, le=10000.0),
                   exclude_st: bool = Query(True),
                   selection_mode: str = Query("strict", pattern="^(strict|score)$"),
                   codes: str = Query("")):
    """次日强势 5 步流程：强势门槛、风险剔除、均线/放量形态、量价软分、
    返回机械排序观察清单；strict 要求五步全部通过，score 仅按因子分排序并保留步骤诊断，均不构成投资建议。板块成分股按需取得，失败诚实降级。"""
    from screener import nextday
    cl = [c.strip() for c in codes.split(",") if c.strip()] if codes else None
    res = nextday.nextday_strong_rank(universe=universe, codes=cl,
                                      limit=limit, days=days,
                                      min_change_pct=min_change_pct,
                                      min_turnover=min_turnover, max_price=max_price,
                                      min_mv=min_mv, max_mv=max_mv, max_pe=max_pe,
                                      exclude_st=exclude_st,
                                      selection_mode=selection_mode)
    # 默认参数组合 → 落库追踪样本：strict 记五步全通过清单,score 记因子分清单
    try:
        ndparams = {"limit": limit, "days": days, "min_change_pct": min_change_pct,
                    "min_turnover": min_turnover, "max_price": max_price,
                    "min_mv": min_mv, "max_mv": max_mv, "max_pe": max_pe,
                    "exclude_st": exclude_st}
        _nd_default = bt_tracker.is_default_params("nextday", ndparams)
        today = _track_date()
        if res.get("passed_items"):
            bt_tracker.record_list("nextday", bt_tracker.suffixed_mode("strict", _nd_default), today, res.get("passed_items") or [])
        if res.get("all_items"):
            bt_tracker.record_list("nextday", bt_tracker.suffixed_mode("score", _nd_default), today, res.get("all_items") or [])
    except Exception:
        pass
    return _wrap(res, {"cand_disclaimer":
                       "次日强势清单——5因子机械排序观察清单，非荐股非买卖信号，盈亏自负。",
                       "style_context": _style_context()})


@app.api_route("/api/track/fill", methods=["GET", "POST"])
def track_fill(limit: int = Query(0, ge=0, le=100000)):
    """回填 list_track 中未填前视收益(幂等)。只读 stock_daily,不自动拉数据。"""
    res = bt_tracker.fill_returns(limit=limit)
    return _wrap(res, {"bt_disclaimer": "历史清单机械追踪统计,非预测,不构成投资建议,盈亏自负。"})


@app.get("/api/track/summary")
def track_summary(module: str | None = Query(None), mode: str | None = Query(None)):
    """quality/nextday 清单历史追踪汇总(各 k 收益+市场温度分层)。"""
    res = bt_tracker.summary(module=module, mode=mode)
    return _wrap(res, {"bt_disclaimer": "历史清单机械追踪统计,非预测,不构成投资建议,盈亏自负。"})


@app.get("/api/track/export")
def track_export(module: str | None = Query(None), mode: str | None = Query(None),
                 date_from: str | None = Query(None), date_to: str | None = Query(None),
                 limit: int = Query(20000, ge=1, le=200000)):
    """list_track 只读导出(B1' 云端样本回收出口):发新版本=实例重建回种子快照,
    云端攒的追踪样本须先经此路由拉回本地再并入种子。只读不触网不改排序。"""
    conds, params = [], []
    if module:
        conds.append("module=?")
        params.append(module)
    if mode:
        conds.append("mode=?")
        params.append(mode)
    if date_from:
        conds.append("date>=?")
        params.append(date_from)
    if date_to:
        conds.append("date<=?")
        params.append(date_to)
    rows = db.query_rows("list_track", where=" AND ".join(conds),
                         params=tuple(params),
                         order_by="date DESC, module, mode, rank", limit=limit)
    return _wrap({"rows": rows, "count": len(rows)},
                 {"bt_disclaimer": "历史清单机械追踪统计,非预测,不构成投资建议,盈亏自负。"})




@app.get("/api/buffett")
def buffett_route(code: str = Query(...)):
    """巴菲特式基本面分析(个股)：护城河(财务质量)+估值+安全边际+研究优先级标签。
    ETF 不适用。不给买卖指令(方法论要求)，输出研究优先级，买卖由用户定。"""
    res = bt_buf.analyze(code)
    return _wrap(res, {"bt_disclaimer": "基于公开财务摘要的机械评分，护城河来源需读年报人工判断；研究优先级非买卖信号，盈亏自负。"})


@app.get("/api/buffett/top")
def buffett_top(n: int = Query(10, ge=1, le=50),
                order: str = Query("valuation_desc"),  # valuation_desc/valuation_asc/priority
                min_turnover: float = Query(1e9, ge=0),
                shortlist_k: int = Query(40, ge=5, le=80)):
    """巴菲特分析 Top-N：可买入(可交易) shortlist → 逐个财务分析 → 按估值/优先级排序取 Top。
    较慢(每个标的拉一次财务摘要)。order=valuation_desc=当前估值高(贵)+可买入 Top10。"""
    codes = bt_buf.shortlist_by_turnover(min_turnover, shortlist_k)
    if not codes:
        return _wrap({"error": "无可买入 shortlist，先 /api/refresh 拉个股 spot"},
                      {"bt_disclaimer": bt_buf.__doc__ or ""})
    results = bt_buf.analyze_many(codes)
    top = bt_buf.rank_top(results, order, n, min_turnover, shortlist_k)
    return _wrap(top, {
        "n": n, "order": order, "scanned": len(results), "shortlist_k": shortlist_k,
        "bt_disclaimer": "可买入=排除ST/涨停/停牌+成交额达标；估值标签基于财务摘要机械评分，非买卖指令，盈亏自负。",
    })


def _tdx_quote_analysis(q: dict, in_session: bool) -> dict:
    """把 TDX 五档快照整理为结构化盘口观察报告。

    这是实时盘口代理，不等同机构/主力资金流；缺字段不填零，评分按可用
    因子重归一，避免盘后空五档被误判为卖方。
    """
    def _f(v):
        try:
            f = float(v)
            return None if math.isnan(f) or math.isinf(f) else f
        except (TypeError, ValueError):
            return None

    price = _f(q.get("price"))
    bvol, svol = _f(q.get("b_vol")), _f(q.get("s_vol"))
    active_ratio = None
    active_net_amount = None
    inner_outer_ratio = None
    if bvol is not None and svol is not None and bvol + svol > 0:
        active_ratio = (bvol - svol) / (bvol + svol)
        inner_outer_ratio = bvol / svol if svol > 0 else None
        if price is not None:
            active_net_amount = (bvol - svol) * 100.0 * price

    bid_depth, ask_depth = 0.0, 0.0
    bid_qty, ask_qty = 0.0, 0.0
    for i in range(1, 6):
        bp, ap = _f(q.get(f"bid{i}")), _f(q.get(f"ask{i}"))
        bv, av = _f(q.get(f"bid_vol{i}")), _f(q.get(f"ask_vol{i}"))
        if bv is not None:
            bid_qty += bv
            bid_depth += (bp or 0.0) * bv * 100.0
        if av is not None:
            ask_qty += av
            ask_depth += (ap or 0.0) * av * 100.0
    depth_total = bid_depth + ask_depth
    order_imbalance = ((bid_depth - ask_depth) / depth_total
                       if depth_total > 0 else None)
    depth_ratio = bid_depth / ask_depth if ask_depth > 0 else None
    low, high = _f(q.get("low")), _f(q.get("high"))
    intraday_position = ((price - low) / (high - low)
                         if price is not None and low is not None and high is not None
                         and high > low else None)

    # 方向因素转换到 0-1；盘后仍展示主动成交，但五档/日内位置不入观察分。
    factors = {
        "active_trade": (active_ratio + 1.0) / 2.0 if active_ratio is not None else None,
        "order_imbalance": (order_imbalance + 1.0) / 2.0
        if in_session and order_imbalance is not None else None,
        "inner_outer": (active_ratio + 1.0) / 2.0 if active_ratio is not None else None,
        "intraday_position": intraday_position if in_session else None,
    }
    weights = {"active_trade": 0.35, "order_imbalance": 0.35,
               "inner_outer": 0.15, "intraday_position": 0.15}
    valid = {k: v for k, v in factors.items() if v is not None}
    denom = sum(weights[k] for k in valid)
    score = round(sum(weights[k] * v for k, v in valid.items()) / denom * 100, 2) if denom else None
    if score is None:
        label = "数据不足"
    elif score >= 60:
        label = "偏买方"
    elif score <= 40:
        label = "偏卖方"
    else:
        label = "中性"

    missing = [k for k, v in factors.items() if v is None]
    return {
        "code": q.get("code"), "price": price,
        "active_buy_volume": bvol, "active_sell_volume": svol,
        "active_net_ratio": active_ratio,
        "active_net_amount": active_net_amount,
        "inner_outer_ratio": inner_outer_ratio,
        "bid_depth_amount": bid_depth or None, "ask_depth_amount": ask_depth or None,
        "bid_depth_ratio": depth_ratio,
        "order_imbalance": order_imbalance,
        "liquidity_depth": (math.log(bid_qty + ask_qty)
                            if bid_qty + ask_qty > 0 else None),
        "intraday_position": intraday_position,
        "quote_observation_score": score, "label": label,
        "factor_scores": {k: round(v * 100, 2) if v is not None else None
                           for k, v in factors.items()},
        "factor_status": {k: ("ok" if v is not None else "missing") for k, v in factors.items()},
        "data_quality": {
            "source": "tdx", "in_session": in_session,
            "quote_available": price is not None,
            "is_stale": not in_session,
            "missing_fields": missing,
            "note": ("盘中盘口快照" if in_session else "盘后/非交易时段，五档与日内位置不纳入评分"),
        },
    }


def _resolve_stock_code(value: str) -> tuple[str, str | None]:
    """把代码或中文名称解析为 spot 中的代码；名称按包含关系模糊匹配。"""
    raw = str(value or "").strip()
    if not raw:
        return raw, None
    pure = pytdx_client._pure_code(raw)
    if len(pure) == 6 and pure.isdigit():
        return raw, pure
    pat = f"%{raw}%"
    try:
        rows = db.query_rows("stock_spot",
                             where="name LIKE ? OR code LIKE ?",
                             params=(pat, pat), limit=10)
    except Exception:
        rows = []
    if not rows:
        return raw, None
    exact = next((r for r in rows if str(r.get("name") or "") == raw), None)
    row = exact or rows[0]
    code = str(row.get("code") or "").strip()
    return raw, code or None


@app.get("/api/tdx/quote-analysis")
def tdx_quote_analysis(code: str = Query(...)):
    """通达信实时盘口结构化观察报告，不等同主力资金流；支持代码/名称。"""
    raw_code, resolved = _resolve_stock_code(code)
    if not resolved:
        return _wrap({"code": raw_code, "quote_available": False,
                      "error": "未找到匹配的股票代码",
                      "data_quality": {"source": "tdx", "quote_available": False,
                                        "is_stale": True, "missing_fields": ["code"]},
                      "quote_observation_score": None, "label": "代码未匹配"},
                     {"cand_disclaimer": "通达信盘口机械观察，非主力资金流，非买卖信号，盈亏自负。"})
    q = pytdx_client.get_quote([resolved])
    if not q:
        return _wrap({"code": code, "quote_available": False,
                      "data_quality": {"source": "tdx", "quote_available": False,
                                        "is_stale": True, "missing_fields": ["quote"]},
                      "quote_observation_score": None, "label": "数据不足"},
                     {"cand_disclaimer": "通达信盘口机械观察，非主力资金流，非买卖信号，盈亏自负。"})
    from backtest.quality import _is_in_session
    report = _tdx_quote_analysis(q[0], _is_in_session())
    return _wrap(report, {"cand_disclaimer": "通达信盘口机械观察，非主力资金流，非买卖信号，盈亏自负。"})


@app.get("/api/tdx/quote")
def tdx_quote(code: str = Query(...)):
    """通达信实时五档行情(盘中实时,免key直取)。支持代码/中文名称。"""
    _, resolved = _resolve_stock_code(code)
    if not resolved:
        return _wrap({"error": "未找到匹配的股票代码"}, {
            "cand_disclaimer": "通达信实时行情机械快照,非买卖信号,盈亏自负。"})
    q = pytdx_client.get_quote([resolved])
    if not q:
        return _wrap({"error": "通达信未连接或无此标的，稍后重试"}, {
            "cand_disclaimer": "通达信实时行情机械快照,非买卖信号,盈亏自负。"})
    return _wrap(q[0], {
        "cand_disclaimer": "通达信实时行情机械快照,非买卖信号,盈亏自负。"})


@app.get("/api/tdx/company-info")
def tdx_company_info(code: str = Query(...),
                     category: str = Query("龙虎榜单")):
    """通达信公司信息文本块(按需取,16 类)，支持代码/中文名称。
    category ∈ 龙虎榜单/主力追踪/股东研究/财务分析/公司概况/股本结构/研究报告 等。
    注意:通达信"龙虎榜单"类别实含【融资融券/资金流向/涨跌幅异动/大宗交易】,
    并非游资席位龙虎榜(后者走 /api/smart-money/seats)。第一版返回原始文本,
    前端预格式显示。机械汇总,非荐股非买卖信号。"""
    _, resolved = _resolve_stock_code(code)
    if not resolved:
        return _wrap({"code": code, "category": category, "ok": False,
                      "content": "", "err": "未找到匹配的股票代码"}, {
            "cand_disclaimer": "通达信公司信息机械汇总,非荐股非买卖信号,盈亏自负。"})
    res = pytdx_client.get_company_info(resolved, category)
    return _wrap(res, {
        "cand_disclaimer": "通达信公司信息机械汇总,非荐股非买卖信号,盈亏自负。"})


@app.get("/api/stock-analysis")
def stock_analysis(code: str = Query(...)):
    """个股深度分析卡：聚合 基本面(buffett)+主力动向+研报+千股千评+技术信号+风险预筛。
    多维机械分析,研究优先级非买卖信号,盈亏自负。"""
    from collections import defaultdict
    import concurrent.futures as _cf
    card = {"code": code}
    # 0. 实时五档行情(通达信直取,盘中实时;spot 慢/缺时兜底)
    try:
        q = pytdx_client.get_quote([code])
        if q:
            card["latest_price"] = q[0].get("price")
            card["quote"] = q[0]
        else:
            card["quote_error"] = "通达信未连接或无此标的"
    except Exception as e:
        card["quote_error"] = f"{type(e).__name__}: {str(e)[:80]}"
    # 1-5. 并发取独立子域(各 worker 返 fragment,主线程合并;写不同 key 无竞争)。
    #      单源失败独立兜底不拖垮整卡,行为与原串行版一致。score 仍在 buffett worker 内算(依赖 ratios)。
    def _num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    def _buffett():
        try:
            ba = bt_buf.analyze(code)
            frag = {"name": ba.get("name"), "fundamentals": ba}
            rt = ba.get("ratios") or {}
            score = 0.0
            roe = _num(rt.get("leverage_adj_roe"))
            score += 25 if roe and roe > 20 else (20 if roe and roe > 15 else (15 if roe and roe > 10 else 5))
            gm = _num(rt.get("gross_margin_avg"))
            score += 15 if gm and gm > 50 else (10 if gm and gm > 30 else 5)
            dr = _num(rt.get("debt_ratio_latest"))
            score += 15 if dr is not None and dr < 40 else (10 if dr is not None and dr < 60 else 5)
            fc = _num(rt.get("fcf_to_netincome"))
            score += 15 if fc and fc > 0.7 else (10 if fc and fc > 0.3 else 5)
            moat = _num(ba.get("moat_score"))
            score += 15 if moat and moat >= 4 else (10 if moat and moat >= 3 else 5)
            vt = (ba.get("valuation_tag") or ba.get("valuation") or "")
            score += 15 if any(w in str(vt) for w in ("便宜", "低估", "低估")) else (10 if "合理" in str(vt) else 5)
            score -= 10 * len(ba.get("red_flags") or [])
            frag["score"] = max(0, min(100, round(score, 1)))
            return frag
        except Exception as e:
            return {"fundamentals": {"error": str(e)}}

    def _smart_money():
        try:
            rows = db.query_rows("smart_money_action", where="code = ?",
                                 params=(code,), order_by="date DESC", limit=200)
            ch = defaultdict(lambda: [0.0, 0])
            daily = defaultdict(float)
            for r in rows:
                c = r.get("channel")
                a = r.get("amount")
                dd = r.get("date")
                if c and a is not None:
                    ch[c][0] += a
                    ch[c][1] += 1
                if dd and a is not None:
                    daily[dd] += a or 0
            return {"smart_money": {
                "channels": [{"channel": k, "net": v[0], "count": v[1]} for k, v in ch.items()],
                "daily": [{"date": d, "net": daily[d]} for d in sorted(daily)],
                "latest_date": rows[0].get("date") if rows else None,
                "total_rows": len(rows)}}
        except Exception as e:
            return {"smart_money": {"error": str(e)}}

    def _research():
        try:
            rr = research_data.query_reports(code=code, days=180, limit=10)
            return {"research": {"reports": rr.get("rows", []), "total": rr.get("total", 0)}}
        except Exception as e:
            return {"research": {"error": str(e)}}

    def _comments():
        try:
            cm = research_data.fetch_comments(code)
            return {"comments": cm[0] if isinstance(cm, tuple) else cm}
        except Exception as e:
            return {"comments": {"error": str(e)}}

    def _signals():
        try:
            sc = bt_sig.scan_signals("stock", [code])
            return {"signals": sc.get("rows", []), "signals_error": sc.get("error")}
        except Exception as e:
            return {"signals": {"error": str(e)}}

    with _cf.ThreadPoolExecutor(max_workers=5) as _ex:
        _futs = [_ex.submit(_buffett), _ex.submit(_smart_money), _ex.submit(_research),
                 _ex.submit(_comments), _ex.submit(_signals)]
        for _f in _cf.as_completed(_futs):
            card.update(_f.result())
    # 6. 多因子机械预判(偏多/偏空/中性):加权聚合 基本面/资金面/技术面/机构评级/估值/内部人
    #    每因子带权重+连续强度 strength∈[-1,1]（替原 ±1 三态，保留区分度）。
    #    contrib = weight × strength；score∈[-1,1]→label+confidence。非买卖建议，仅机械归类。
    #    权重为经验先验，未经回归校准（基本面从0.35挪0.05给内部人，合计仍=1.0）。
    WEIGHTS = {"基本面评分": 0.30, "资金面": 0.20, "技术面": 0.20,
              "机构评级": 0.15, "估值": 0.10, "内部人": 0.05}
    bull, bear, reasons, contribs = [], [], [], []

    def _push(factor, d, detail, strength=None):
        """记一条因子：reasons 带 weight/strength；bull/bear 收展示串；contribs 算加权贡献。
        strength∈[-1,1] 连续；None 时按 dir 退化为 ±1/0（触发型因子兼容）。"""
        w = WEIGHTS.get(factor, 0)
        if strength is None:
            strength = 1.0 if d == "偏多" else (-1.0 if d == "偏空" else 0.0)
        strength = max(-1.0, min(1.0, float(strength)))
        reasons.append({"factor": factor, "dir": d, "detail": detail,
                        "weight": w, "strength": round(strength, 3)})
        if strength > 0:
            bull.append(f"{factor}:{detail}")
        elif strength < 0:
            bear.append(f"{factor}:{detail}")
        contribs.append({"factor": factor, "dir": d, "weight": w,
                         "strength": round(strength, 3),
                         "contrib": round(w * strength, 3)})

    # 基本面评分（连续强度：(s-50)/50，59 vs 39 不再同档中性）
    s = card.get("score")
    if s is not None:
        strength = (float(s) - 50) / 50
        d = "偏多" if strength > 0.15 else ("偏空" if strength < -0.15 else "中性")
        _push("基本面评分", d, f"{s}/100", strength=strength)
    # 估值（连续强度：tanh(安全边际×3)，MoS 正即偏多）
    ba = card.get("fundamentals") or {}
    mos = ba.get("margin_of_safety")
    if mos is not None:
        strength = math.tanh(float(mos) * 3)
        d = "偏多" if strength > 0.15 else ("偏空" if strength < -0.15 else "中性")
        _push("估值", d, f"安全边际{round(mos*100)}%", strength=strength)
    else:
        vt = str(ba.get("valuation_tag") or ba.get("valuation") or "")
        if any(w in vt for w in ("便宜", "低估")):
            _push("估值", "偏多", vt)
        elif any(w in vt for w in ("贵", "高估")):
            _push("估值", "偏空", vt)
        else:
            _push("估值", "中性", vt or "无")
    # 资金面（用 behavior_series 连续性：streak_inflow/accel，替原 raw 净额合计）
    try:
        beh = sm_query.behavior_series(code, 30)
        si = beh.get("streak_inflow") or 0
        so = beh.get("streak_outflow") or 0
        accel = beh.get("margin_accel")
        if si >= 5 and (accel is None or accel >= 0):
            strength = math.tanh(si / 8)
            _push("资金面", "偏多", f"连续净流入{si}日", strength=strength)
        elif so >= 5:
            strength = -math.tanh(so / 8)
            _push("资金面", "偏空", f"连续净流出{so}日", strength=strength)
        elif si > 0 or so > 0:
            _push("资金面", "中性", f"流入{si}/流出{so}日")
        else:
            _push("资金面", "中性", "无连续流向")
    except Exception:
        _push("资金面", "中性", "数据缺失")
    # 技术信号（连续强度：命中数/3，触发即偏多）
    try:
        sig_rows = card.get("signals") if isinstance(card.get("signals"), list) else []
        trig = []
        for sr in sig_rows:
            for s2 in (sr.get("signals") or []):
                t = s2.get("type") if isinstance(s2, dict) else str(s2)
                if t:
                    trig.append(t)
        if trig:
            strength = min(len(trig) / 3, 1.0)
            _push("技术面", "偏多", ",".join(trig), strength=strength)
        else:
            _push("技术面", "中性", "无触发")
    except Exception:
        _push("技术面", "中性", "数据缺失")
    # 机构评级（研报：买入/增持数量→强度）
    try:
        reps = (card.get("research") or {}).get("reports", [])
        ratings = [str(r.get("rating") or r.get("评级") or "") for r in reps]
        buy_kw = [x for x in ratings if any(w in x for w in ("买入", "增持", "推荐", "强烈"))]
        sell_kw = [x for x in ratings if any(w in x for w in ("减持", "卖出", "回避"))]
        if buy_kw:
            strength = min(len(buy_kw) / 3, 1.0)
            _push("机构评级", "偏多", ",".join(set(buy_kw)), strength=strength)
        elif sell_kw:
            strength = -min(len(sell_kw) / 3, 1.0)
            _push("机构评级", "偏空", ",".join(set(sell_kw)), strength=strength)
        else:
            _push("机构评级", "中性", f"{len(reps)}条" if reps else "无")
    except Exception:
        _push("机构评级", "中性", "数据缺失")
    # 内部人（高管增减持近30日净额方向，巴菲特看重管理层真金白银买入）
    try:
        mgmt_rows = db.query_rows("smart_money_action",
                                  where="code = ? AND channel = ? AND date >= ?",
                                  params=(code, "高管增减持",
                                          (_dt.datetime.now() - _dt.timedelta(days=30)).strftime("%Y-%m-%d")),
                                  limit=0)
        net_mgmt = sum((r.get("amount") or 0) for r in mgmt_rows)
        if net_mgmt > 0:
            _push("内部人", "偏多", f"高管净增持{net_mgmt:.0f}")
        elif net_mgmt < 0:
            _push("内部人", "偏空", f"高管净减持{abs(net_mgmt):.0f}")
        else:
            _push("内部人", "中性", "无高管变动")
    except Exception:
        _push("内部人", "中性", "数据缺失")
    score = round(sum(c["contrib"] for c in contribs), 3)
    label = "偏多" if score > 0.15 else ("偏空" if score < -0.15 else "中性")
    confidence = round(min(abs(score), 1.0) * 100)  # 连续 score→confidence 含义提升
    card["outlook"] = {"label": label, "score": score, "confidence": confidence,
                        "weights": WEIGHTS, "contribs": contribs,
                        "bullish": bull, "bearish": bear, "reasons": reasons,
                        "note": "多因子加权机械预判,非买卖建议,不荐股不承诺收益,盈亏自负"}
    return _wrap(card, {"bt_disclaimer": "基于公开数据的多维机械分析+多因子预判,研究优先级非买卖信号,盈亏自负。"})


@app.get("/api/history")
def history_route(code: str = Query(...), universe: str = Query("stock"),
                 start: str = Query("20230101"), end: str = Query("20240601")):
    """返回单个标的的历史日线(供前端画K线)。个人本地分析用。"""
    table, key = history._UNIVERSE[universe][0], history._UNIVERSE[universe][2]
    rows = db.query_rows(table, where=f"{key} = ?", params=(code,))
    if not rows:
        return _wrap({"error": "无历史数据，先 /api/backtest/fetch"}, {"code": code})
    df = pd.DataFrame(rows)
    dts = pd.to_datetime(df["date"], errors="coerce")
    df = df[(dts >= pd.to_datetime(start)) & (dts <= pd.to_datetime(end))]
    df = df.sort_values("date")
    return _wrap({
        "code": code, "dates": df["date"].tolist(),
        "ohlc": df[["open", "high", "low", "close"]].astype(float).round(4).to_dict("records")
                if not df.empty else [],
        "volume": df["volume"].astype(float).round(0).tolist() if "volume" in df and not df.empty else [],
    }, {"count": len(df)})


@app.post("/api/backtest/walkforward")
def bt_walkforward(req: BTEvalReq):
    """walk-forward：训练段 vs 测试段 IC 衰减 + 过拟合告警。"""
    close = bt_eval.load_panel(req.universe, req.codes, req.start, req.end, "close")
    if close.empty:
        return _wrap({"error": "无历史数据，先 /api/backtest/fetch"},
                     {"bt_disclaimer": BT_DISCLAIMER})
    amount = bt_eval.load_panel(req.universe, req.codes, req.start, req.end, "amount")
    factor = bt_eval.compute_factor(close, req.factor,
                                    params={"n": req.n}, amount=amount)
    wf = bt_robust.rolling_walk_forward(factor, close, n=req.n)
    return _wrap(wf, {"bt_disclaimer": BT_DISCLAIMER})


@app.get("/")
def root():
    return {"msg": "A股板块/ETF 筛选器(本地) 已启动", "docs": "/docs",
            "web": "/web/index.html", "disclaimer": DISCLAIMER}


# 托管前端静态页(同源，免 CORS)；访问 http://host:8000/web/index.html
_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
if _WEB_DIR.is_dir():
    app.mount("/web", StaticFiles(directory=str(_WEB_DIR)), name="web")
