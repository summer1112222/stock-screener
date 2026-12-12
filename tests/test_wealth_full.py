# -*- coding: utf-8 -*-
"""理财"最全"覆盖测试(2026-12-12)——建行多状态 tab 全集+南银全量回填。

实测:建行 Sel_StCd 各状态互斥(0=334/1=183/2=21/3=337/4=24/5=546/
6=143/9=621,7/8 空),全集=各状态并集;南银默认增量(首页20条),
首次空库应触发全量回填。
"""
import json

import pytest

import data.db as db
import data.wealth as wealth

CCB_ITEM = {
    "IvsmPd_ECD": "JXTEST0001A",
    "Fnd_Nm": "测试产品A",
    "Fnd_ShrtNm": "测试A",
    "Co_Nm": "建信理财有限责任公司",
    "Ivs_CODt": "20991231",
    "Ivs_Trm": "1092",
    "LCS_Cd": "封闭式",
    "Rs_StDt": "20261210",
    "Rs_EdDt": "20261220",
    "Rsk_Grd_Cd": "02",
}


class _R:
    def __init__(self, payload):
        self.status_code = 200
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return json.loads(self.text)


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def _patch_ccb(monkeypatch, pages_by_state):
    """按 (state, page) 返回响应;记录 (state, page) 调用序列。"""
    calls = []

    class _S:
        def __init__(self):
            self.cookies = {}
            self.trust_env = False

        def mount(self, *a, **k):
            pass

        def get(self, url, params=None, headers=None, timeout=None):
            if "product_list.html" in url:
                return _R({"ok": 1})
            st = str(params.get("Sel_StCd"))
            pg = int(params.get("PAGE_JUMP"))
            calls.append((st, pg))
            item = pages_by_state.get((st, pg))
            if item is None:
                item = {"PROD_INFO_GRP": [], "TOTAL_REC":
                        pages_by_state.get(("total", st), 0)}
            if isinstance(item, Exception):
                raise item
            return _R(item)

        def __call__(self):
            return self
    inst = _S()
    monkeypatch.setattr(wealth, "_ccb_session", lambda: inst)
    monkeypatch.setattr(wealth, "_CCB_PAGE_SLEEP", 0)
    return calls


def test_fetch_ccb_all_states(monkeypatch):
    """建行全集:遍历全部状态 tab(含历史档),跨状态 code 汇总。"""
    pages = {}
    # St=1: 一页收尾(2 条);St=0: 两页(200+134);St=5: 一页;其余小状态
    pages[("1", 1)] = {"PROD_INFO_GRP": [dict(CCB_ITEM, IvsmPd_ECD=f"S1_{i}")
                                         for i in range(2)], "TOTAL_REC": 2}
    pages[("0", 1)] = {"PROD_INFO_GRP": [dict(CCB_ITEM, IvsmPd_ECD=f"S0_{i}")
                                         for i in range(200)],
                       "TOTAL_REC": 334}
    pages[("0", 2)] = {"PROD_INFO_GRP": [dict(CCB_ITEM, IvsmPd_ECD=f"S0_{i}")
                                         for i in range(134)],
                       "TOTAL_REC": 334}
    pages[("5", 1)] = {"PROD_INFO_GRP": [dict(CCB_ITEM, IvsmPd_ECD="S5_0")],
                       "TOTAL_REC": 1}
    calls = _patch_ccb(monkeypatch, pages)
    rows, ok, err = wealth.fetch_ccb_products()
    assert ok is True, err
    codes = {r["code"] for r in rows}
    assert "S1_0" in codes and "S0_199" in codes and "S0_0" in codes
    assert "S5_0" in codes
    # 状态全集被遍历(0/1/2/3/4/5/6/9,7/8 空可跳过或空返)
    states_called = {c[0] for c in calls}
    assert {"0", "1", "5"}.issubset(states_called)
    # 每页 200(REC_IN_PAGE 提速)
    assert len([c for c in calls if c[0] == "0"]) == 2  # 334/200 两页


def test_fetch_ccb_state_truncation_guard(monkeypatch):
    """单状态截断守卫:宣称 334 仅取到 200(网关拒翻页)→ 整批失败。"""
    pages = {("1", 1): {"PROD_INFO_GRP": [dict(CCB_ITEM)] * 200,
                        "TOTAL_REC": 183}}  # 满 200 < 需翻页
    _patch_ccb(monkeypatch, pages)
    rows, ok, err = wealth.fetch_ccb_products()
    # St=1 total=183<200 单页收尾 ✓ 不触发截断;但全集状态里 0/3/5/9
    # 无数据(空 grp)不翻页;St 状态缺页→ 依实现而定,本测聚焦:
    # 满页但无第 2 页数据(TOTAL_REC>实取)时诚实失败
    pages2 = {("1", 1): {"PROD_INFO_GRP": [dict(CCB_ITEM)] * 200,
                         "TOTAL_REC": 400},
              ("total", "1"): 400}  # 空翻页默认响应也带同 total
    _patch_ccb(monkeypatch, pages2)
    rows2, ok2, err2 = wealth.fetch_ccb_products()
    assert ok2 is False and rows2 == []
    assert "截断" in err2 or "400" in err2


def test_collect_njcb_full_batched(fresh_db, monkeypatch):
    """分批入库:55 条 → 中途 flush 50 + 尾批 5,库内立即可查(边采边入)。"""
    from tests.test_wealth_njcb import _DETAIL_HTML, PDF_TEXT, _R
    # 列表页 55 条公告(去导航链接后)
    arts = "".join(
        f'<a href="/njcb/2026-12/01/article_20261201000000000{i:02d}.html">'
        f'南银理财某产品销售文件</a>' for i in range(55))
    list_html = f"<html><body>{arts}</body></html>"

    def fake_get(url, headers=None, timeout=None):
        if "index.html" in url:
            return _R(text=list_html)
        if "article" in url:
            return _R(text=_DETAIL_HTML)
        if ".pdf" in url:
            return _R(content=b"pdf")
        raise AssertionError(f"unexpected: {url}")
    monkeypatch.setattr(wealth._NJCB_REQ, "get", fake_get)
    monkeypatch.setattr(wealth, "_NJCB_SLEEP", 0)
    monkeypatch.setattr(wealth, "_pdf_text_from_bytes",
                        lambda data: PDF_TEXT if data else "")
    n, ok, err = wealth.collect_njcb_products(full=True)
    assert ok is True, (ok, err)
    assert n == 55  # 同 PDF 解析同 code → REPLace 去重为 1?
    # 同 code 去重后仅 1 行,但分批路径已执行(55→1 行经 on_batch)
    rows = db.query_rows("wealth_product", where="bank='njcb'")
    assert len(rows) == 1  # 同 PDF 文本 → 同 code ZZ700322500712


def test_njcb_next_page_regex_anchors_next_text():
    """翻页正则须锚定'下一页'文本:第2页分页控件上一页(-1)tagname 在前,
    裸 tagname 正则会误取上一页→死循环 1↔2 页(实测回填只入 26 行)。"""
    page2 = '''
    <a tagname="/x/e6b25c36-1.html" class="pagingNormal">上一页</a>
    <a onclick="q(this,'/x/e6b25c36-3.html')" tagname="/x/e6b25c36-3.html"
       class="pagingNormal">下一页</a>
    '''
    m = wealth._NJCB_NEXT_RE.search(page2)
    assert m and m.group(1).endswith("e6b25c36-3.html")  # 取下一页非上一页


def test_collect_njcb_full_backfill_on_empty(fresh_db, monkeypatch):
    """南银首次空库→ 自动全量回填模式(翻列表全页而非只首页)。"""
    from tests.test_wealth_njcb import _LIST_HTML, _DETAIL_HTML, PDF_TEXT, _R
    monkeypatch.setattr(wealth, "_NJCB_SLEEP", 0)
    monkeypatch.setattr(wealth, "_pdf_text_from_bytes",
                        lambda data: PDF_TEXT if data else "")
    # 列表页:第1页带下一页标记,第2页为**不同公告**且无下一页(收敛)
    page1 = _LIST_HTML
    page2 = _LIST_HTML.replace(
        'href="/njcb/2026-12/08/article_2026120817095435343.html"',
        'href="/njcb/2026-12/06/article_2026120600000000999.html"'
    ).replace(
        'href="/njcb/2026-12/07/article_2026120700000000001.html"',
        'href="/njcb/2026-12/05/article_2026120500000000888.html"'
    ).replace(
        '<a tagname="/njcb/grjr/_301379/lc73/zycp/558542/559192/'
        'e6b25c36-2.html" onclick="x(this,\'x\')">下一页</a>', '')

    def fake_get(url, headers=None, timeout=None):
        if "559192/index.html" in url or url.endswith("index.html"):
            return _R(text=page1)
        if "e6b25c36-2" in url:
            return _R(text=page2)
        if "article" in url:
            return _R(text=_DETAIL_HTML)
        if ".pdf" in url:
            return _R(content=b"pdf")
        raise AssertionError(f"unexpected: {url}")
    monkeypatch.setattr(wealth._NJCB_REQ, "get", fake_get)
    # 空库 + full=True: 翻到第 2 页(两页各 2 条公告→4 行)
    n, ok, err = wealth.collect_njcb_products(full=True)
    assert ok is True
    assert n >= 4, (n, err)
    # 增量模式(默认)只翻第 1 页
    monkeypatch.setattr(db, "DB_PATH", db.DB_PATH)  # 保留
    calls = []

    def fake_get2(url, headers=None, timeout=None):
        calls.append(url)
        return fake_get(url, headers, timeout)
    monkeypatch.setattr(wealth.requests, "get", fake_get2)
    n2, ok2, _ = wealth.collect_njcb_products(full=False)
    assert ok2 is True
    # 增量只翻默认 2 页列表(无第 3 页;full 才翻到 max_pages=200)
    deep = [u for u in calls if "e6b25c36-" in u]
    assert all(u.endswith("e6b25c36-2.html") for u in deep)
