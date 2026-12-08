# -*- coding: utf-8 -*-
"""/api/wealth 路由(spec §4.4)——TestClient + 全 mock 不触网不触真库。

Review Focus #4: collect 失败 → 降级走 DB 排序不 500。
"""
from fastapi.testclient import TestClient

import pytest

import api.server as server
from api.server import app

client = TestClient(app)

_CAND_DISCLAIMER = ("理财产品机械排序观察清单，非推荐非保本承诺，"
                    "业绩比较基准不代表实际收益和未来表现，理财有风险，盈亏自负")


def _rank_result():
    return {
        "group": "fixed", "items": [{"code": "X1", "name": "产品X1",
                                     "benchmark_show": "2.50%",
                                     "rank_pct": 0.9, "bucket": 1}],
        "total": 1, "data_coverage": {"nav_total": 0, "nav_covered": 0},
        "stale": False, "fetch_date": "2026-12-06", "note": "",
    }


@pytest.fixture
def mock_rank(monkeypatch):
    calls = {}

    def fake_rank(group="fixed", days_min=90, days_max=400, risk_max=None,
                  issuer=None, keyword=None, limit=50, bank=None):
        calls["last_group"] = group
        return _rank_result()
    monkeypatch.setattr(server, "_wealth_rank", fake_rank)
    return calls


def _mock_collect(monkeypatch, ret=(3, True, "")):
    calls = []

    def fake_collect():
        calls.append(1)
        return ret
    monkeypatch.setattr(server, "_wealth_collect_products", fake_collect)
    return calls


def test_wealth_route_wraps_disclaimer(mock_rank):
    r = client.get("/api/wealth")
    assert r.status_code == 200
    body = r.json()
    assert body["cand_disclaimer"] == _CAND_DISCLAIMER
    assert body["disclaimer"]  # 默认 disclaimer 仍在
    assert body["data"]["group"] == "fixed"
    assert body["data"]["items"][0]["code"] == "X1"


def test_wealth_route_group_passthrough(mock_rank, monkeypatch):
    _mock_collect(monkeypatch)
    r = client.get("/api/wealth",
                   params={"group": "live", "days_min": 30, "days_max": 60,
                           "risk_max": 2, "issuer": "宁银理财",
                           "keyword": "宁欣", "limit": 20})
    assert r.status_code == 200
    assert mock_rank["last_group"] == "live"


def test_wealth_route_refresh_triggers_collect(mock_rank, monkeypatch):
    calls = _mock_collect(monkeypatch)
    r = client.get("/api/wealth", params={"refresh": "true"})
    assert r.status_code == 200
    assert len(calls) == 1
    # refresh 缺省不触发
    client.get("/api/wealth")
    assert len(calls) == 1


def test_wealth_route_bank_passthrough(mock_rank, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        server, "_wealth_collect_ccb",
        lambda: (3, True, ""))

    def fake_rank(group="fixed", days_min=90, days_max=400, risk_max=None,
                  issuer=None, keyword=None, limit=50, bank=None):
        calls["bank"] = bank
        return _rank_result()
    monkeypatch.setattr(server, "_wealth_rank", fake_rank)
    r = client.get("/api/wealth", params={"bank": "ccb", "refresh": "true"})
    assert r.status_code == 200
    assert calls["bank"] == "ccb"


def test_wealth_route_collect_fail_degrades(mock_rank, monkeypatch):
    """Review Focus #4: 采集失败 → 仍 200 返回 DB 排序结果。"""
    _mock_collect(monkeypatch, ret=(0, False, "SSL 冷却"))
    r = client.get("/api/wealth", params={"refresh": "true"})
    assert r.status_code == 200
    body = r.json()
    assert body["data"]["items"][0]["code"] == "X1"  # 排序结果照常
    assert "SSL 冷却" in body["data"]["collect_error"]
