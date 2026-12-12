# -*- coding: utf-8 -*-
"""data/wealth.py 南京银行 PDF 采集(2026-12-09 侦察)——全 mock 不触网。

路径:理财销售文件公告列表(静态 UUID 分页)→详情页→PDF 附件→pypdf 文本
→"第一条 产品基本要素"正则解析。fixture 用真实 PDF 提取文本。
南银为存续累积型(公告=发行时销售文件),collect 无 DELETE 语义差异。
"""
from pathlib import Path

import pytest
import requests

import data.db as db
import data.wealth as wealth

PDF_TEXT = (Path(__file__).parent / "fixtures" / "njcb_pdf_text.txt").read_text(
    encoding="utf-8")

_LIST_HTML = """
<html><body>
<a href="/njcb/2026-12/08/article_2026120817095435343.html">南银理财鼎瑞悦稳6号销售文件</a>
<a href="/njcb/2026-12/07/article_2026120700000000001.html">南银理财珠联璧合2004销售文件</a>
<a tagname="/njcb/grjr/_301379/lc73/zycp/558542/559192/e6b25c36-2.html" onclick="x(this,'x')">下一页</a>
</body></html>
"""
_PAGE2_HTML = """
<html><body>
<a href="/njcb/2026-12/06/article_2026120600000000002.html">宁银理财某产品</a>
</body></html>
"""
_DETAIL_HTML = """
<html><body><a href="/njcb/2026-12/08/abc123/2026120817094996366.pdf">附件</a></body></html>
"""


class _R:
    def __init__(self, text="", content=b""):
        self.status_code = 200
        self.text = text
        self.content = content
        self.encoding = "utf-8"
        self.apparent_encoding = "utf-8"


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def _patch_get(monkeypatch, seq):
    """seq: [(url片段, 响应或Exception)];未命中 AssertionError。"""
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        for pat, resp in seq:
            if pat in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"unexpected url: {url}")
    monkeypatch.setattr(wealth._NJCB_REQ, "get", fake_get)
    return calls


# ---------- _parse_njcb_pdf_text ----------

def test_parse_njcb_pdf_text():
    row = wealth._parse_njcb_pdf_text(PDF_TEXT, "2026-12-09")
    assert row["code"] == "ZZ700322500712"
    assert row["bank"] == "njcb"
    assert row["name"] == ("南银理财鼎瑞悦稳（最低持有60天）6号"
                           "公募人民币理财产品")
    assert row["product_class"] == "1"  # 固收类
    assert row["risk_level"] == 2
    assert row["risk_name"] == "中低风险"
    assert row["deadline_days"] == 3650  # "10 年"
    assert row["benchmark_low"] == 0.026
    assert row["benchmark_high"] == 0.026
    assert row["benchmark_show"] == "2.60%"
    assert row["deadline_show"] == "10 年"


def test_parse_njcb_product_class_heuristic():
    cash = PDF_TEXT.replace("固定收益类", "现金管理类")
    assert wealth._parse_njcb_pdf_text(cash, "d")["product_class"] == "0"
    mix = PDF_TEXT.replace("固定收益类", "混合类")
    assert wealth._parse_njcb_pdf_text(mix, "d")["product_class"] == "2"


def test_parse_njcb_benchmark_range():
    """区间型:'…（年化）2.13%-2.38%' → low=0.0213/high=0.0238。"""
    rng = PDF_TEXT.replace("业绩比较基准（年化） 2.60%",
                           "业绩比较基准（年化）2.13%-2.38%")
    row = wealth._parse_njcb_pdf_text(rng, "d")
    assert row["benchmark_low"] == 0.0213
    assert row["benchmark_high"] == 0.0238
    assert row["benchmark_show"] == "2.13%-2.38%"


def test_parse_njcb_benchmark_sanity_filter():
    """公式型基准:'…为 7 天通知存款基准利率 +0.3%' → 数值 None,
    show 保留公式文本(利率前缀检查防把加点 0.3% 误当基准)。"""
    formula = PDF_TEXT.replace(
        "业绩比较基准（年化） 2.60%",
        "业绩比较基准（年化）为中国人民银行发布的 7 天通知存款基准利率"
        " +0.3%")
    row = wealth._parse_njcb_pdf_text(formula, "d")
    assert row["benchmark_low"] is None
    assert row["benchmark_num"] is None
    assert row["benchmark_show"] and "通知存款" in row["benchmark_show"]


def test_parse_njcb_bad_text_returns_none():
    assert wealth._parse_njcb_pdf_text("无要素的文本", "d") is None


# ---------- fetch/collect ----------

def test_fetch_njcb_products(monkeypatch):
    monkeypatch.setattr(wealth, "_NJCB_SLEEP", 0)
    monkeypatch.setattr(wealth, "_pdf_text_from_bytes",
                        lambda data: PDF_TEXT if data else "")
    _patch_get(monkeypatch, [
        ("559192/index.html", _R(text=_LIST_HTML)),
        ("article_2026120817095435343", _R(text=_DETAIL_HTML)),
        (".pdf", _R(content=b"fake-pdf-bytes")),
        ("article_2026120700000000001", _R(text=_DETAIL_HTML)),
    ])
    rows, ok, err = wealth.fetch_njcb_products(max_products=2)
    assert ok is True, err
    assert len(rows) == 2
    assert rows[0]["code"] == "ZZ700322500712"
    assert all(r["bank"] == "njcb" for r in rows)


def test_fetch_njcb_skips_failed_pdf(monkeypatch):
    """单条 PDF 失败跳过,至少一条成功即 ok。"""
    monkeypatch.setattr(wealth, "_NJCB_SLEEP", 0)
    monkeypatch.setattr(wealth, "_pdf_text_from_bytes",
                        lambda data: PDF_TEXT if data else "")
    _patch_get(monkeypatch, [
        ("559192/index.html", _R(text=_LIST_HTML)),
        ("article_2026120817095435343", _R(text=_DETAIL_HTML)),
        (".pdf", _R(content=b"pdf")),
        ("article_2026120700000000001", requests.Timeout("pdf cold")),
    ])
    rows, ok, err = wealth.fetch_njcb_products(max_products=2)
    assert ok is True
    assert len(rows) == 1


def test_collect_njcb_products_no_delete(fresh_db, monkeypatch):
    """南银存续累积语义:采集不得清历史行(无 DELETE)。"""
    db.upsert_rows("wealth_product", [
        {"code": "ZZOLD0001", "name": "旧公告产品", "product_class": "1",
         "fetch_date": "2026-12-01", "bank": "njcb"},
    ])
    monkeypatch.setattr(wealth, "_NJCB_SLEEP", 0)
    monkeypatch.setattr(wealth, "_pdf_text_from_bytes",
                        lambda data: PDF_TEXT if data else "")
    _patch_get(monkeypatch, [
        ("559192/index.html", _R(text=_LIST_HTML)),
        ("article_2026120817095435343", _R(text=_DETAIL_HTML)),
        (".pdf", _R(content=b"pdf")),
    ])
    n, ok, err = wealth.collect_njcb_products(max_products=1)
    assert ok is True and n == 1
    rows = db.query_rows("wealth_product")
    codes = {r["code"] for r in rows}
    assert "ZZOLD0001" in codes  # 历史行保留(累积语义)
    assert "ZZ700322500712" in codes


def test_nbcb_collect_does_not_delete_njcb(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    db.upsert_rows("wealth_product", [
        {"code": "ZZOLD0001", "name": "南银旧品", "product_class": "1",
         "fetch_date": wealth._today(), "bank": "njcb"},
    ])
    nbcb_page = json.loads((Path(__file__).parent / "fixtures"
                            / "wealth_onsale_page.json").read_text(
                                encoding="utf-8"))

    def fake_post(url, params=None, json=None, headers=None, timeout=None):
        return type("R", (), {"status_code": 200,
                              "json": lambda s: nbcb_page})()
    monkeypatch.setattr(wealth.requests, "post", fake_post)
    monkeypatch.setattr(wealth, "_PAGE_SLEEP", 0)
    monkeypatch.setattr(wealth.time, "sleep", lambda s: None)
    n, ok, _ = wealth.collect_products()
    assert ok is True
    banks = {r["bank"] for r in db.query_rows("wealth_product")}
    assert "njcb" in banks and "nbcb" in banks
