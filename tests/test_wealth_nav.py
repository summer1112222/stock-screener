# -*- coding: utf-8 -*-
"""data/wealth.collect_nav 净值公告采集(spec §3.3/§4.1)——全 mock 不触网。

fixture 合成:列表页 HTML(含 2 条公告链接) → 详情页 HTML(含 zip 相对链接)
→ zip(CSV,中文列名)。真实 zip 结构验证顺延真网联调(EO_Bot JS 挑战),
列名别名宽松适配见 _NAV_COL_ALIASES。
"""
import io
import zipfile
from datetime import date, timedelta

import pytest
import requests

import data.db as db
import data.wealth as wealth

_LIST_HTML = """
<html><body>
<a href="/individual_client/grlccp/xxpl/jzgg/202612/t20261204_111.shtml">宁银理财公募现金管理类产品净值公告 2026-12-03</a>
<a href="/individual_client/grlccp/xxpl/jzgg/202612/t20261204_222.shtml">宁银理财公募封闭式产品净值公告 2026-12-03</a>
<a href="/individual_client/grlccp/xxpl/jzgg/202612/t20261203_333.shtml">宁银理财公募封闭式产品净值公告 2026-12-02</a>
</body></html>
"""
_DETAIL_HTML_1 = """
<html><body><a href="./W00001.zip">附件</a></body></html>
"""
_DETAIL_HTML_2 = """
<html><body><a href="./W00002.zip">附件</a></body></html>
"""


def _nav_csv_zip() -> bytes:
    csv_text = (
        "产品代码,产品名称,净值日期,单位净值,累计净值\n"
        "ZJN2610267A,晶耀封闭式267号-A,2026-12-03,1.0123,1.0123\n"
        "ZGN2613566A,宁欣封闭式3566号-A,2026-12-03,1.0055,1.0055\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("净值公告.csv", csv_text)
    return buf.getvalue()


def _nav_csv_zip2() -> bytes:
    csv_text = (
        "产品代码,产品名称,净值日期,单位净值,累计净值\n"
        "ZGN2613566A,宁欣封闭式3566号-A,2026-12-02,1.0050,1.0050\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("nav.csv", csv_text)
    return buf.getvalue()


class _R:
    def __init__(self, text="", content=b"", status=200):
        self.status_code = status
        self.text = text
        self.content = content

    def json(self):
        raise ValueError("not json")


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def _patch_get(monkeypatch, responses):
    """responses: (谓词, 响应) 列表;字符串=URL 包含,可传 callable 精确判。"""
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        for pattern, resp in responses:
            hit = pattern(url) if callable(pattern) else (pattern in url)
            if hit:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"unexpected url: {url}")
    monkeypatch.setattr(wealth.requests, "get", fake_get)
    return calls


def _is_list_page(url):
    return url.rstrip("/").endswith("jzgg")


def test_collect_nav_upserts(fresh_db, monkeypatch):
    monkeypatch.setattr(wealth, "_NAV_SLEEP", 0)
    calls = _patch_get(monkeypatch, [
        (_is_list_page, _R(text=_LIST_HTML)),
        ("t20261204_111", _R(text=_DETAIL_HTML_1)),
        ("W00001.zip", _R(content=_nav_csv_zip())),
        ("t20261204_222", _R(text=_DETAIL_HTML_2)),
        ("W00002.zip", _R(content=_nav_csv_zip2())),
    ])
    n, ok, err = wealth.collect_nav(max_links=2)
    assert ok is True, err
    assert n == 3  # 2 + 1 行(第二个 zip 只 1 行)
    # 详情页 URL 正确拼接(绝对路径,无 jzgg/jzgg 重复)
    detail = [u for u in calls if "t20261204_111" in u]
    assert detail and detail[0].count("jzgg/") == 1
    assert detail[0].startswith("https://www.nbcb.com.cn/")
    rows = db.query_rows("wealth_nav")
    assert len(rows) == 3
    by_key = {(r["code"], r["nav_date"]) for r in rows}
    assert ("ZJN2610267A", "2026-12-03") in by_key
    assert all(r["source"] == "nbcb官网" for r in rows)


def test_collect_nav_zip_download_fails(fresh_db, monkeypatch):
    """单链接失败跳过,已成功入库的行保留;至少一链接成功即 ok。"""
    monkeypatch.setattr(wealth, "_NAV_SLEEP", 0)
    _patch_get(monkeypatch, [
        (_is_list_page, _R(text=_LIST_HTML)),
        ("t20261204_111", _R(text=_DETAIL_HTML_1)),
        ("W00001.zip", requests.Timeout("download cold")),
        ("t20261204_222", _R(text=_DETAIL_HTML_2)),
        ("W00002.zip", _R(content=_nav_csv_zip2())),
    ])
    n, ok, err = wealth.collect_nav(max_links=2)
    assert ok is True  # 第二个链接成功
    assert n == 1
    assert "Timeout" in err or "W00001" in err  # 失败信息保留


def test_collect_nav_all_fail_not_ok(fresh_db, monkeypatch):
    monkeypatch.setattr(wealth, "_NAV_SLEEP", 0)
    _patch_get(monkeypatch, [
        (_is_list_page, requests.ConnectionError("list page down")),
    ])
    n, ok, err = wealth.collect_nav()
    assert ok is False and n == 0
    assert db.query_rows("wealth_nav") == []


def test_collect_nav_idempotent(fresh_db, monkeypatch):
    monkeypatch.setattr(wealth, "_NAV_SLEEP", 0)
    _patch_get(monkeypatch, [
        (_is_list_page, _R(text=_LIST_HTML)),
        ("t20261204_111", _R(text=_DETAIL_HTML_1)),
        ("W00001.zip", _R(content=_nav_csv_zip())),
        ("t20261204_222", _R(text=_DETAIL_HTML_2)),
        ("W00002.zip", _R(content=_nav_csv_zip2())),
    ])
    wealth.collect_nav(max_links=2)
    first = db.query_rows("wealth_nav")
    n, ok, _ = wealth.collect_nav(max_links=2)
    second = db.query_rows("wealth_nav")
    assert ok is True and n == 3
    assert len(first) == len(second)  # PK(code,nav_date) 幂等
