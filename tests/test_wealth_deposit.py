# -*- coding: utf-8 -*-
"""存款利率表采集与横比(spec 增补 2026-12-10)——全 mock 不触网。

宁波=官网利率公示页静态表格;南银=利率表 article 静态表格;
建行=挂牌利率静态录入(页面异步加载不可直采,诚实标注 source)。
fixture 均为真实页面表格片段。
"""

import pytest

import data.db as db
import data.wealth as wealth

NBCB_HTML = """
<html><body><table>
<tr><td>一、活期存款</td><td>0.050</td></tr>
<tr><td>二、整存整取</td><td>&nbsp;</td></tr>
<tr><td>三个月</td><td>0.800</td></tr>
<tr><td>半年</td><td>1.050</td></tr>
<tr><td>一年</td><td>1.250</td></tr>
<tr><td>三年</td><td>1.550</td></tr>
<tr><td>三、协定存款</td><td>0.400</td></tr>
<tr><td>四、通知存款</td><td>&nbsp;</td></tr>
<tr><td>一天</td><td>0.300</td></tr>
<tr><td>七天</td><td>0.550</td></tr>
</table></body></html>
"""
NJCB_HTML = """
<html><body><table>
<tr><td>（自2025年5月26日起执行）</td></tr>
<tr><td>存款种类</td><td>年利率（%）</td></tr>
<tr><td>一、活期存款</td><td>0.05</td></tr>
<tr><td>二、定期储蓄存款</td><td></td></tr>
<tr><td>（一）整存整取</td></tr>
<tr><td>三个月</td><td>0.7</td></tr>
<tr><td>半年</td><td>0.95</td></tr>
<tr><td>一年</td><td>1.15</td></tr>
<tr><td>三年</td><td>1.35</td></tr>
<tr><td>（二）零存整取、整存零取、存本取息</td><td></td></tr>
<tr><td>一年</td><td>0.7</td></tr>
</table></body></html>
"""


class _R:
    def __init__(self, text=""):
        self.status_code = 200
        self.text = text
        self.content = text.encode()
        self.encoding = "utf-8"
        self.apparent_encoding = "utf-8"


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def _patch_get(monkeypatch, seq):
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        for pat, resp in seq:
            if pat in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"unexpected: {url}")
    monkeypatch.setattr(wealth.requests, "get", fake_get)
    return calls


# ---------- 解析 ----------

def test_parse_deposit_table_nbcb():
    rows = wealth._parse_deposit_table(NBCB_HTML, "nbcb", "2026-12-10", "s")
    by_key = {(r["category"], r["term"]): r for r in rows}
    assert by_key[("活期", "活期")]["rate"] == 0.0005  # 0.050 → 小数
    assert by_key[("整存整取", "半年")]["rate"] == 0.0105
    assert by_key[("整存整取", "半年")]["term_days"] == 180
    assert by_key[("整存整取", "一年")]["term_days"] == 365
    assert by_key[("通知存款", "七天")]["rate"] == 0.0055
    assert by_key[("协定存款", "协定")]["rate"] == 0.004


def test_parse_deposit_table_njcb_context_categories():
    """南银表:类目标题行(（一）整存整取)切换上下文 category。"""
    rows = wealth._parse_deposit_table(NJCB_HTML, "njcb", "d", "s")
    by_key = {(r["category"], r["term"]): r for r in rows}
    assert by_key[("活期", "活期")]["rate"] == 0.0005
    assert by_key[("整存整取", "一年")]["rate"] == 0.0115
    assert by_key[("零存整取", "一年")]["rate"] == 0.007


# ---------- 采集 ----------

def test_collect_nbcb_deposits(fresh_db, monkeypatch):
    _patch_get(monkeypatch, [("ckll/cmbckll/", _R(text=NBCB_HTML))])
    n, ok, err = wealth.collect_nbcb_deposits()
    assert ok is True and n == 8, err  # 2 行纯类目标题不计
    rows = db.query_rows("wealth_deposit")
    assert all(r["bank"] == "nbcb" for r in rows)
    assert all(r["source"] == "nbcb官网" for r in rows)


def test_collect_njcb_deposits(fresh_db, monkeypatch):
    _patch_get(monkeypatch, [
        ("cdll/index.html", _R(text='<a href="/x/article_1.html">人民币存款利率表</a>')),
        ("article_1", _R(text=NJCB_HTML)),
    ])
    n, ok, err = wealth.collect_njcb_deposits()
    assert ok is True and n >= 5, err


def test_collect_ccb_deposits_static(fresh_db):
    n, ok, err = wealth.collect_ccb_deposits()
    assert ok is True and n >= 8
    rows = db.query_rows("wealth_deposit")
    ccb = [r for r in rows if r["bank"] == "ccb"]
    assert all("静态录入" in (r["source"] or "") for r in ccb)
    by = {(r["category"], r["term"]): r for r in ccb}
    assert by[("整存整取", "一年")]["rate"] == 0.0095


def test_deposit_compare(fresh_db):
    """横比视图:同期限多行利率并排 + 最优银行标注。"""
    db.upsert_rows("wealth_deposit", [
        {"bank": "nbcb", "category": "整存整取", "term": "一年",
         "term_days": 365, "rate": 0.0125, "source": "a",
         "fetch_date": "2026-12-10"},
        {"bank": "njcb", "category": "整存整取", "term": "一年",
         "term_days": 365, "rate": 0.0115, "source": "a",
         "fetch_date": "2026-12-10"},
        {"bank": "ccb", "category": "整存整取", "term": "一年",
         "term_days": 365, "rate": 0.0095, "source": "a",
         "fetch_date": "2026-12-10"},
    ])
    out = wealth.deposit_compare()
    row = next(r for r in out["items"] if r["term"] == "一年")
    assert row["rates"]["nbcb"] == 0.0125
    assert row["best_bank"] == "nbcb"


# ---------- 手工录入大额存单(POST /api/deposit) ----------

def test_deposit_manual_upsert(tmp_path, monkeypatch):
    """手工录入大额存单:落库 source='手工录入',横比视图自动出现
    (含起存额 min_amounts 透出)。"""
    from fastapi.testclient import TestClient
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    import api.server as server
    client = TestClient(server.app)
    r = client.post("/api/deposit", json={
        "bank": "nbcb", "term": "一年", "term_days": 365,
        "rate": 0.0145, "min_amount": 200000})
    assert r.status_code == 200
    rows = db.query_rows("wealth_deposit",
                         where="category = '大额存单'")
    assert len(rows) == 1
    assert rows[0]["source"] == "手工录入"
    assert rows[0]["rate"] == 0.0145
    assert rows[0]["min_amount"] == 200000
    # 横比出现大额存单档
    out = wealth.deposit_compare()
    row = next(x for x in out["items"] if x["category"] == "大额存单")
    assert row["rates"]["nbcb"] == 0.0145
    assert row["min_amounts"]["nbcb"] == 200000
    # 同键重复 POST = 覆盖更新(幂等)
    r2 = client.post("/api/deposit", json={
        "bank": "nbcb", "term": "一年", "term_days": 365,
        "rate": 0.0155, "min_amount": 200000})
    assert r2.status_code == 200
    assert len(db.query_rows("wealth_deposit",
                             where="category = '大额存单'")) == 1


def test_collect_does_not_delete_manual_rows(fresh_db):
    """关键守卫:自动采集的全量替换 DELETE 不得误删手工大额存单行
    (实测:容器一次 collect_deposits 把三家手工行全清)。"""
    db.upsert_rows("wealth_deposit", [
        {"bank": b, "category": "大额存单", "term": "一年",
         "term_days": 365, "rate": 0.015, "min_amount": 200000,
         "source": "手工录入", "fetch_date": wealth._today()}
        for b in ("nbcb", "njcb", "ccb")])
    monkey = None
    # 直调三家 collect(网络层 mock 不可达——用静态 ccb 与解析空跳过法:
    # nbcb/njcb 采集失败(0,False)不删;ccb 静态成功会执行 DELETE)
    wealth.collect_ccb_deposits()
    manual = db.query_rows("wealth_deposit", where="category='大额存单'")
    assert len(manual) == 3  # ccb 静态采集后手工行保留


def test_seed_manual_deposits_idempotent(fresh_db):
    """大额存单种子(2026-12-11 三家 App 实录)幂等入库;且**不覆盖**
    用户后续手工更新(INSERT OR IGNORE 语义)。"""
    n = wealth.seed_manual_deposits()
    assert n == 12  # 三家 × 3月/半年/一年/三年
    rows = db.query_rows("wealth_deposit", where="category='大额存单'")
    assert len(rows) == 12
    by = {(r["bank"], r["term"]): r["rate"] for r in rows}
    assert by[("nbcb", "一年")] == 0.0155
    assert by[("ccb", "三年")] == 0.0165
    # 幂等:再 seed 不重复
    assert wealth.seed_manual_deposits() == 0
    # 用户手工更新后,seed 不覆盖
    db.upsert_rows("wealth_deposit", [{
        "bank": "nbcb", "category": "大额存单", "term": "一年",
        "term_days": 365, "rate": 0.0165, "min_amount": 200000,
        "source": "手工录入", "fetch_date": "2026-12-12"}])
    assert wealth.seed_manual_deposits() == 0
    by2 = {(r["bank"], r["term"]): r["rate"]
           for r in db.query_rows("wealth_deposit",
                                  where="category='大额存单'")}
    assert by2[("nbcb", "一年")] == 0.0165  # 用户值保留


def test_deposit_manual_rejects_auto_categories(tmp_path, monkeypatch):
    """手工录入仅限大额存单——防误改自动采集行。"""
    from fastapi.testclient import TestClient
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    import api.server as server
    client = TestClient(server.app)
    r = client.post("/api/deposit", json={
        "bank": "nbcb", "term": "一年", "term_days": 365,
        "rate": 0.02, "category": "整存整取"})
    assert r.status_code == 400
    r2 = client.post("/api/deposit", json={
        "bank": "xx", "term": "一年", "term_days": 365, "rate": 0.02})
    assert r2.status_code == 400  # 未知银行拒绝
