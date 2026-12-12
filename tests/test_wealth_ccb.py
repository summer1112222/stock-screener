# -*- coding: utf-8 -*-
"""data/wealth.py 建设银行采集(spec 增补,2026-12-08 实录)——全 mock 不触网。

接口: GET finance.ccb.com/tran/WCCMainPlatV5(NLCQ11),legacy TLS + 绕代理;
92 字段样本为 2026-12-08 北京地区实录(建信理财海嘉QDII)。
Review Focus: 两银行 DELETE 隔离(防 nbcb 采集清掉 ccb 数据)。
"""
import json
from pathlib import Path

import pytest
import requests

import data.db as db
import data.wealth as wealth

CCB_ITEM = {
    "IvsmPd_ECD": "JXHJQDMYAR100801A",
    "Fnd_Nm": "建信理财海嘉QDII（全球配置）固收类按日开放式美元产品A",
    "Fnd_ShrtNm": "海嘉QD全球配置固收按日美元A",
    "Co_Nm": "建信理财有限责任公司",
    "Ivs_StDt": "20261216",
    "Ivs_CODt": "20991231",
    "Ivs_Trm": "26679",
    "LCS_Cd": "每日申赎",
    "Exg_Pft_Cmnt": "中国建设银行3个月美元定期存款利率（年化）",
    "PfCmpBss": "中国建设银行3个月美元定期存款利率（年化）",
    "Rs_StDt": "20261208",
    "Rs_EdDt": "20261214",
    "Rsk_Grd_Cd": "02",
    "CcyCd": "840",
    "Unit_Ast_NetVal": "1.000000",
    "NetVal_Dt": "20261208",
    "Rmrk_2": "客户收益@|产品费用@销售费0.15%/年",
    "IvsChmtPdPfCmpBss_Dsc": "产品主要投资于境内外银行存款、存单等固定收益类资产",
}


class _R:
    def __init__(self, payload):
        self.status_code = 200
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return json.loads(self.text)


def _page(items, total):
    return {"PROD_INFO_GRP": items, "TOTAL_REC": str(total),
            "TOTAL_PAGE": str((total + 9) // 10)}


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def _patch_ccb(monkeypatch, pages):
    """mock 建行会话:列表页种 cookie + NLCQ11 按 (状态,页) 分发。

    pages: {"1": [第1页payload, 第2页...]} —— 缺省状态返回空页
    (PROD_INFO_GRP=[] TOTAL_REC=0,守卫不触发)。记录 (url, params)。"""
    calls = []

    class _S:
        def __init__(self):
            self.cookies = {}
            self.trust_env = False

        def mount(self, *a, **k):
            pass

        def get(self, url, params=None, headers=None, timeout=None):
            calls.append((url, params))
            if "product_list.html" in url:
                return _R({"ok": 1})
            st = str(params.get("Sel_StCd"))
            pg = int(params.get("PAGE_JUMP"))
            seq = pages.get(st) or []
            item = seq[pg - 1] if pg - 1 < len(seq) else {
                "PROD_INFO_GRP": [], "TOTAL_REC": 0}
            if isinstance(item, Exception):
                raise item
            return _R(item)

        def __call__(self):
            return self
    inst = _S()
    monkeypatch.setattr(wealth, "_ccb_session", lambda: inst)
    monkeypatch.setattr(wealth, "_CCB_PAGE_SLEEP", 0)
    return calls


# ---------- _parse_ccb_product ----------

def test_parse_ccb_product():
    row = wealth._parse_ccb_product(CCB_ITEM, "2026-12-09")
    assert row["code"] == "JXHJQDMYAR100801A"
    assert row["bank"] == "ccb"
    assert row["name"].startswith("建信理财海嘉")
    assert row["issuer"] == "建信理财有限责任公司"
    assert row["risk_level"] == 2
    assert row["risk_name"] == "中低风险"  # Rsk_Grd_Cd '02' → int 2 → 名称
    assert row["product_class"] == "0"  # 每日申赎 → 活钱近似
    assert row["deadline_days"] is None  # 开放式(2099/超长期限)天数置空
    assert row["deadline_show"] == "开放式"
    assert row["ipo_start"] == "2026-12-08"
    assert row["ipo_end"] == "2026-12-14"
    assert row["end_date"] == "2099-12-31"
    assert row["rate_seven"] is None
    assert row["benchmark_show"].startswith("中国建设银行")


def test_parse_ccb_product_class_heuristic():
    closed = dict(CCB_ITEM, LCS_Cd="封闭式", Rsk_Grd_Cd="02", Ivs_Trm="397")
    assert wealth._parse_ccb_product(closed, "d")["product_class"] == "1"
    risky = dict(CCB_ITEM, LCS_Cd="封闭式", Rsk_Grd_Cd="03", Ivs_Trm="397")
    assert wealth._parse_ccb_product(risky, "d")["product_class"] == "2"


def test_parse_ccb_benchmark_from_text():
    item = dict(CCB_ITEM, Exg_Pft_Cmnt="业绩比较基准 2.85%-3.25%（年化）")
    row = wealth._parse_ccb_product(item, "d")
    assert row["benchmark_low"] == 0.0285
    assert row["benchmark_high"] == 0.0325
    item2 = dict(CCB_ITEM, Exg_Pft_Cmnt="业绩比较基准 2.50%")
    row2 = wealth._parse_ccb_product(item2, "d")
    assert row2["benchmark_low"] == row2["benchmark_high"] == 0.025
    # 纯文本基准(无数字) → None 诚实缺失
    row3 = wealth._parse_ccb_product(CCB_ITEM, "d")
    assert row3["benchmark_num"] is None and row3["benchmark_low"] is None


# ---------- fetch/collect ----------

def test_fetch_ccb_products_pages(monkeypatch):
    p1 = _page([dict(CCB_ITEM, IvsmPd_ECD=f"CCB{i}") for i in range(200)],
               205)  # 满页 200 才翻页(REC_IN_PAGE=200)
    p2 = _page([dict(CCB_ITEM, IvsmPd_ECD="CCBX") for _ in range(5)], 205)
    calls = _patch_ccb(monkeypatch, {"1": [p1, p2]})
    rows, ok, err = wealth.fetch_ccb_products()
    assert ok is True, err
    assert len(rows) == 205
    api_calls = [c for c in calls if "WCCMainPlatV5" in c[0]
                 and str(c[1].get("Sel_StCd")) == "1"]
    assert api_calls[1][1]["PAGE_JUMP"] == "2"  # St=1 状态内翻页递增


def test_fetch_ccb_whole_batch_fail(monkeypatch):
    p1 = _page([dict(CCB_ITEM, IvsmPd_ECD=f"CCB{i}") for i in range(200)],
               400)
    _patch_ccb(monkeypatch, {"1": [p1, requests.ConnectionError("p2")]})
    rows, ok, err = wealth.fetch_ccb_products()
    assert ok is False and rows == []


def test_collect_ccb_products_upserts(fresh_db, monkeypatch):
    items = [dict(CCB_ITEM, IvsmPd_ECD=f"CCB{i}") for i in range(3)]
    _patch_ccb(monkeypatch, {"1": [_page(items, 3)]})
    n, ok, err = wealth.collect_ccb_products()
    assert ok is True and n == 3
    rows = db.query_rows("wealth_product")
    assert len(rows) == 3
    assert all(r["bank"] == "ccb" for r in rows)


def test_nbcb_collect_does_not_delete_ccb(tmp_path, monkeypatch):
    """Review Focus: 两银行 DELETE 隔离——nbcb 采集不得清 ccb 快照。"""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    db.upsert_rows("wealth_product", [
        {"code": "CCB1", "name": "建行产品", "product_class": "1",
         "fetch_date": wealth._today(), "bank": "ccb"},
    ])
    nbcb_page = json.loads((Path(__file__).parent / "fixtures"
                            / "wealth_onsale_page.json").read_text(
                                encoding="utf-8"))
    calls = []

    def fake_post(url, params=None, json=None, headers=None, timeout=None):
        calls.append(1)
        return type("R", (), {"status_code": 200, "json": lambda s: nbcb_page})()
    monkeypatch.setattr(wealth.requests, "post", fake_post)
    monkeypatch.setattr(wealth, "_PAGE_SLEEP", 0)
    monkeypatch.setattr(wealth.time, "sleep", lambda s: None)
    n, ok, err = wealth.collect_products()
    assert ok is True and n == 3
    rows = db.query_rows("wealth_product")
    banks = {r["bank"] for r in rows}
    assert "ccb" in banks and "nbcb" in banks  # 建行行保留
    ccb_rows = [r for r in rows if r["bank"] == "ccb"]
    assert len(ccb_rows) == 1
