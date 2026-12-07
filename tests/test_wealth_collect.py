# -*- coding: utf-8 -*-
"""data/wealth.py 宁波银行在售产品采集(spec §3.1/§4.1)——全 mock 不触网。

fixture 用 2026-12-06 实录响应样本;Review Focus 前四坑位钉死:
区间基准解析/"--"字符串/整批失败守卫/网关失败降级。
"""
import json
from pathlib import Path

import pytest
import requests

import data.db as db
import data.wealth as wealth

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "wealth_onsale_page.json").read_text(
        encoding="utf-8"))


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def _resp(payload):
    """构造 requests.post 可用的假响应。"""
    class R:
        status_code = 200

        def json(self):
            return payload
    return R()


def _patch_post(monkeypatch, pages):
    """pages: 每页返回的 payload 列表(或 Exception 实例)。记录调用序号。"""
    calls = []

    def fake_post(url, params=None, json=None, headers=None, timeout=None):
        i = len(calls)
        calls.append((url, params))
        item = pages[i] if i < len(pages) else pages[-1]
        if isinstance(item, Exception):
            raise item
        return _resp(item)
    monkeypatch.setattr(wealth.requests, "post", fake_post)
    monkeypatch.setattr(wealth, "_PAGE_SLEEP", 0)
    monkeypatch.setattr(wealth.time, "sleep", lambda s: None)
    return calls


# ---------- _parse_product ----------

def test_parse_product_single_benchmark():
    row = wealth._parse_product(FIXTURE["body"]["list"][0], "2026-12-07")
    assert row["code"] == "ZJN2610267A"
    assert row["benchmark_low"] == 0.022
    assert row["benchmark_high"] == 0.022
    assert row["benchmark_num"] == 0.022
    assert row["benchmark_show"] == "2.20%"
    assert row["deadline_days"] == 397
    assert row["risk_level"] == 2
    assert row["ta_code"] == "NY"
    assert row["issuer"] == "宁银理财"
    assert row["labels"] == "非标加持"
    assert row["rate_seven"] is None  # "--" → None
    assert row["max_retract"] is None
    assert row["min_amount"] == 100000


def test_parse_product_range_benchmark():
    row = wealth._parse_product(FIXTURE["body"]["list"][1], "2026-12-07")
    assert row["benchmark_low"] == 0.0215
    assert row["benchmark_high"] == 0.0235
    assert row["benchmark_show"] == "2.15%-2.35%"
    assert row["product_class"] == "1"


def test_parse_product_dash_rates():
    row = wealth._parse_product(FIXTURE["body"]["list"][2], "2026-12-07")
    assert row["rate_seven"] is None
    assert row["rate_thirty"] is None
    assert row["labels"] == "非标加持||权益仓位上限5%"


# ---------- fetch_onsale_products ----------

def test_fetch_onsale_products_ok(monkeypatch):
    # 单页即 retNum==page_size? fixture retNum=3 < page_size → 1 页收敛
    calls = _patch_post(monkeypatch, [FIXTURE])
    rows, ok, err = wealth.fetch_onsale_products(page_size=500)
    assert ok is True and err == ""
    assert len(rows) == 3
    assert len(calls) == 1


def test_fetch_onsale_pages_fail_whole_batch(monkeypatch, fresh_db):
    """Review Focus #3: 第 2 页持续失败(重试耗尽) → 整批失败,绝不把半量当全量。"""
    calls = []

    def fake_post(url, params=None, json=None, headers=None, timeout=None):
        i = len(calls)
        calls.append(i)
        if i == 0:
            resp = json.loads(json.dumps(FIXTURE))
            resp["body"]["turnPageTotalNum"] = 9  # 宣称还有更多→会翻页
            return _resp(resp)
        raise requests.ConnectionError("boom on page 2")  # 持续失败
    monkeypatch.setattr(wealth.requests, "post", fake_post)
    monkeypatch.setattr(wealth, "_PAGE_SLEEP", 0)
    monkeypatch.setattr(wealth.time, "sleep", lambda s: None)
    upserts = []
    monkeypatch.setattr(db, "upsert_rows",
                        lambda t, r: upserts.append(t) or 0)
    rows, ok, err = wealth.fetch_onsale_products(page_size=3, max_pages=3)
    assert ok is False
    assert rows == []
    assert "2" in err  # 错误信息含页码
    assert upserts == []  # 半量不落库(由 collect_products 不调用保障)


def test_fetch_onsale_gateway_error(monkeypatch):
    bad = json.loads(json.dumps(FIXTURE))
    bad["head"]["H_STATUS"] = "999999"
    _patch_post(monkeypatch, [bad])
    rows, ok, err = wealth.fetch_onsale_products()
    assert ok is False and rows == []
    assert "999999" in err or "网关" in err


def test_fetch_onsale_multi_page_collects_all(monkeypatch):
    """两页各 3 条,第 1 页 retNum==page_size → 翻第 2 页,共 6 条。"""
    p1 = json.loads(json.dumps(FIXTURE))
    p1["body"]["retNum"] = 3
    p1["body"]["turnPageTotalNum"] = 5  # 5>3 → 翻第 2 页
    p2 = json.loads(json.dumps(FIXTURE))
    p2["body"]["retNum"] = 2
    p2["body"]["turnPageTotalNum"] = 5
    p2["body"]["list"] = p2["body"]["list"][:2]
    _patch_post(monkeypatch, [p1, p2])
    rows, ok, err = wealth.fetch_onsale_products(page_size=3)
    assert ok is True
    assert len(rows) == 5


def test_fetch_onsale_pagination_begin_pos(monkeypatch):
    """翻页参数守卫:turnPageBeginPos=起始行号(实测网关翻页由它控制,
    offSet 无效——固定 BeginPos=1 会每页拉同一批 500 条,2500 行实为
    500 唯一 code×5 页重复 REPLACE)。"""
    p1 = json.loads(json.dumps(FIXTURE))
    p1["body"]["retNum"] = 3
    p1["body"]["turnPageTotalNum"] = 5
    p2 = json.loads(json.dumps(FIXTURE))
    p2["body"]["retNum"] = 2
    p2["body"]["turnPageTotalNum"] = 5
    p2["body"]["list"] = p2["body"]["list"][:2]
    calls = _patch_post(monkeypatch, [p1, p2])
    wealth.fetch_onsale_products(page_size=3)
    assert len(calls) == 2
    assert calls[0][1]["turnPageBeginPos"] == 1      # 第 1 页起始行 1
    assert calls[1][1]["turnPageBeginPos"] == 4      # 第 2 页起始行 = (2-1)*3+1


# ---------- collect_products ----------

def test_fetch_onsale_retries_transient_ssl(monkeypatch):
    """限流实测(2026-12-06):瞬时 SSL 拒绝页级重试后成功。"""
    p1 = json.loads(json.dumps(FIXTURE))  # retNum=3 < page_size → 单页收敛
    calls = []
    sleeps = []
    monkeypatch.setattr(wealth.time, "sleep", lambda s: sleeps.append(s))

    def fake_post(url, params=None, json=None, headers=None, timeout=None):
        calls.append(len(calls))
        if len(calls) <= 2:
            raise requests.ConnectionError("SSLError transient")
        return _resp(p1)
    monkeypatch.setattr(wealth.requests, "post", fake_post)
    rows, ok, err = wealth.fetch_onsale_products(page_size=500)
    assert ok is True and len(rows) == 3
    assert len(calls) == 3  # 前两次失败,第三次成功


def test_parse_product_percent_rates():
    """Review I4: rateSeven 带百分号字符串 → 归一为小数(纯数值原样)。"""
    item = dict(FIXTURE["body"]["list"][0])
    item["rateSeven"] = "2.85%"
    item["rateThirty"] = "2.85"
    row = wealth._parse_product(item, "2026-12-07")
    assert row["rate_seven"] == 0.0285
    assert row["rate_thirty"] == 2.85


def test_collect_products_deletes_stale_rows(tmp_path, monkeypatch):
    """Review I2: spot 型全量快照——成功采集后清掉非本 fetch_date 的旧行,
    防已下架/募集结束产品永久残留继续参与排序。"""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    from datetime import date as _d, timedelta as _td
    yesterday = (_d.today() - _td(days=1)).isoformat()
    db.upsert_rows("wealth_product", [dict(
        code="GONE1", name="已下架", product_class="1", fetch_date=yesterday,
        per_use_limit=1e6)])
    _patch_post(monkeypatch, [FIXTURE])
    n, ok, err = wealth.collect_products()
    assert ok is True
    codes = {r["code"] for r in db.query_rows("wealth_product")}
    assert "GONE1" not in codes  # 旧行清除
    assert codes == {r["prdCode"] for r in FIXTURE["body"]["list"]}


def test_fetch_onsale_truncated_page_fails(monkeypatch):
    """限流截断守卫:首页 retNum<page_size 但 total 远大于 retNum(网关部分
    返回不报错)→ 整批失败,不得把半量当全量入库(容器实测 73/2500)。"""
    truncated = json.loads(json.dumps(FIXTURE))
    truncated["body"]["retNum"] = 3
    truncated["body"]["turnPageTotalNum"] = 2500  # 3 << 2500
    _patch_post(monkeypatch, [truncated])
    rows, ok, err = wealth.fetch_onsale_products(page_size=500)
    assert ok is False
    assert rows == []
    assert "3/2500" in err or "截断" in err


def test_fetch_onsale_fixed_fetch_date(monkeypatch):
    """跨午夜守卫:fetch_date 由批次快照统一传入,页间不得各自现取
    (实测:午夜跨页采集 2000 行 12-06+500 行 12-07,DELETE 非今日误删 2000)。"""
    p1 = json.loads(json.dumps(FIXTURE))
    p1["body"]["retNum"] = 3
    p1["body"]["turnPageTotalNum"] = 5
    p2 = json.loads(json.dumps(FIXTURE))
    p2["body"]["retNum"] = 2
    p2["body"]["turnPageTotalNum"] = 5
    p2["body"]["list"] = p2["body"]["list"][:2]
    _patch_post(monkeypatch, [p1, p2])
    rows, ok, err = wealth.fetch_onsale_products(page_size=3,
                                                  fetch_date="2026-12-06")
    assert ok is True
    assert len(rows) == 5
    assert all(r["fetch_date"] == "2026-12-06" for r in rows)


def test_collect_products_upserts(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    _patch_post(monkeypatch, [FIXTURE])
    n, ok, err = wealth.collect_products()
    assert ok is True and n == 3
    rows = db.query_rows("wealth_product")
    assert len(rows) == 3
    assert rows[0]["fetch_date"] == wealth._today()


def test_collect_products_fail_degrades(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    _patch_post(monkeypatch, [requests.Timeout("t")])
    n, ok, err = wealth.collect_products()
    assert ok is False and n == 0
    assert db.query_rows("wealth_product") == []
