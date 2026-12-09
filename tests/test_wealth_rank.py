# -*- coding: utf-8 -*-
"""screener/wealth.py 三档机械排序(spec §4.3)——合成行入 tmp 库,零触网。

分档定义(pre-flight 实测裁决): live={"0"} 现金类 / fixed={"1","3"} 固收+结构
/ aggressive={"2","5"} 混合及权益+固收+(含权益仓位)。
Review Focus #5: 净值点<20 → real_annual=None 不伪造。
"""
from datetime import date, timedelta

import pytest

import data.db as db
import screener.wealth as swealth


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(swealth.db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def _today():
    return date.today().isoformat()


def _product(code, **kw):
    row = {
        "code": code, "name": f"产品{code}", "short_name": code,
        "ta_code": "NY", "issuer": "宁银理财", "risk_level": 2,
        "risk_name": "中低风险", "product_class": "1", "type_name": "非保本浮动",
        "benchmark_num": 0.02, "benchmark_show": "2.00%",
        "benchmark_low": 0.02, "benchmark_high": 0.02,
        "deadline_days": 300, "deadline_show": "300天", "min_amount": 1,
        "ipo_start": _today(), "ipo_end": (date.today() + timedelta(days=20)).isoformat(),
        "end_date": "2028-01-01", "tot_limit": 1e9, "per_use_limit": 1e7,
        "rate_seven": None, "rate_thirty": None, "max_retract": None,
        "labels": None, "exp_msg": "x", "fetch_date": _today(),
    }
    row.update(kw)
    return row


def _nav_series(code, n_points, start=1.0, end=1.05, days=365):
    """n_points 个净值点,首 start 末 end,跨度 days 天。"""
    rows = []
    d0 = date.today() - timedelta(days=days)
    for i in range(n_points):
        frac = i / (n_points - 1)
        rows.append({
            "code": code,
            "nav_date": (d0 + timedelta(days=round(frac * (days - 1)))).isoformat(),
            "unit_nav": round(start + frac * (end - start), 6),
            "cum_nav": round(start + frac * (end - start), 6),
            "seven_day_yield": None, "issuer": "宁银理财", "source": "nbcb官网",
        })
    return rows


def test_live_group_sorts_by_rate_seven(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("A", product_class="0", rate_seven=None, benchmark_high=0.02),
        _product("B", product_class="0", rate_seven=0.021),
        _product("C", product_class="0", rate_seven=0.025),
        _product("D", product_class="1"),  # 非现金类不进 live
    ])
    out = swealth.wealth_rank(group="live")
    codes = [x["code"] for x in out["items"]]
    assert codes == ["C", "B", "A"]  # rate_seven 降序,缺则基准兜底
    assert out["group"] == "live"
    assert out["total"] == 3


def test_fixed_group_days_filter(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("S", deadline_days=75),   # < days_min=90 被滤
        _product("M", deadline_days=200),
        _product("L", deadline_days=500),  # > days_max=400 被滤
        _product("N", deadline_days=None),  # 缺失不过滤(诚实保留)
    ])
    out = swealth.wealth_rank(group="fixed")
    codes = [x["code"] for x in out["items"]]
    assert "S" not in codes and "L" not in codes
    assert "M" in codes and "N" in codes


def test_fixed_group_bucket_rank(fresh_db):
    """同期限桶内基准分位排序;跨桶不比绝对值。"""
    db.upsert_rows("wealth_product", [
        # 桶2(181~400 天): 高基准应排桶内第一
        _product("F1", deadline_days=390, benchmark_high=0.030, benchmark_show="3.00%"),
        _product("F2", deadline_days=200, benchmark_high=0.020, benchmark_show="2.00%"),
        # 桶3(>400 天): 2.6% 绝对值更高,但跨桶不可比,只看桶内位次
        _product("F3", deadline_days=1092, benchmark_high=0.026, benchmark_show="2.60%"),
        _product("F4", deadline_days=1080, benchmark_high=0.022, benchmark_show="2.20%"),
    ])
    out = swealth.wealth_rank(group="fixed", days_min=None, days_max=None)
    items = {x["code"]: x for x in out["items"]}
    # F1 桶内 rank-pct 高于 F2
    assert items["F1"]["rank_pct"] > items["F2"]["rank_pct"]
    assert items["F3"]["rank_pct"] > items["F4"]["rank_pct"]
    # 桶列存在且分组正确
    assert items["F1"]["bucket"] == items["F2"]["bucket"] != items["F3"]["bucket"]
    # 全局排序:桶内头部优先(桶间顺序按桶内最优分位并列,不强求跨桶可比)
    assert out["items"][0]["code"] in ("F1", "F3")


def test_aggressive_group_includes_class_5(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("X2", product_class="2", benchmark_high=0.04),
        _product("X5", product_class="5", benchmark_high=0.035),
        _product("X1", product_class="1"),  # 固收不进进取档
    ])
    out = swealth.wealth_rank(group="aggressive")
    codes = {x["code"] for x in out["items"]}
    assert codes == {"X2", "X5"}


def test_real_annual_needs_20_points(fresh_db):
    """Review Focus #5: 19 点 None;20 点合成 1.00→1.05/365天 → ≈0.05。"""
    db.upsert_rows("wealth_product", [
        _product("P19", deadline_days=300), _product("P20", deadline_days=300),
    ])
    db.upsert_rows("wealth_nav", _nav_series("P19", 19))
    db.upsert_rows("wealth_nav", _nav_series("P20", 20))
    out = swealth.wealth_rank(group="fixed")
    items = {x["code"]: x for x in out["items"]}
    assert items["P19"]["real_annual"] is None
    assert items["P20"]["real_annual"] is not None
    assert abs(items["P20"]["real_annual"] - 0.05) < 1e-3


def test_stale_flag(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("ST", fetch_date=(date.today() - timedelta(days=1)).isoformat()),
    ])
    out = swealth.wealth_rank(group="fixed")
    assert out["stale"] is True
    db.upsert_rows("wealth_product", [_product("ST")])  # 今天的快照
    out2 = swealth.wealth_rank(group="fixed")
    assert out2["stale"] is False


def test_ipo_closing(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("IC", ipo_end=(date.today() + timedelta(days=2)).isoformat()),
        _product("NC", ipo_end=(date.today() + timedelta(days=30)).isoformat()),
    ])
    out = swealth.wealth_rank(group="fixed")
    items = {x["code"]: x for x in out["items"]}
    assert items["IC"]["ipo_closing"] is True
    assert items["NC"]["ipo_closing"] is False


def test_keyword_literal_not_regex(fresh_db):
    """Review I1: keyword 含正则元字符(如括号)按字面过滤,不得 re.error 500。"""
    db.upsert_rows("wealth_product", [
        _product("K1", name="宁欣日开(固收)18号"),
        _product("K2", name="晶耀封闭式267号"),
    ])
    out = swealth.wealth_rank(group="fixed", keyword="(固收)")
    assert {x["code"] for x in out["items"]} == {"K1"}


def test_bank_filter(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("N1", bank="nbcb"), _product("C1", bank="ccb"),
        _product("N2", bank="nbcb"),
    ])
    out = swealth.wealth_rank(group="fixed", bank="nbcb")
    assert {x["code"] for x in out["items"]} == {"N1", "N2"}
    out2 = swealth.wealth_rank(group="fixed", bank="ccb")
    assert {x["code"] for x in out2["items"]} == {"C1"}
    out3 = swealth.wealth_rank(group="fixed")  # 缺省=全部
    assert {x["code"] for x in out3["items"]} == {"N1", "C1", "N2"}


def test_empty_db_returns_empty(fresh_db):
    out = swealth.wealth_rank(group="fixed")
    assert out["items"] == []
    assert out["total"] == 0
    assert out["stale"] is False  # 空库不算 stale,靠 note 提示


def test_common_filters(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("R3", risk_level=3, issuer="浦银理财", ta_code="66"),
        _product("R1", risk_level=1, issuer="浦银理财", per_use_limit=0),
        _product("R2", risk_level=2, issuer="宁银理财", per_use_limit=5e6,
                 name="宁欣日开18号"),
    ])
    out = swealth.wealth_rank(group="fixed", risk_max=2)
    codes = {x["code"] for x in out["items"]}
    assert "R3" not in codes        # risk_max 过滤
    assert "R1" not in codes        # per_use_limit=0 售罄过滤
    assert "R2" in codes
    out2 = swealth.wealth_rank(group="fixed", issuer="宁银理财")
    assert {x["code"] for x in out2["items"]} == {"R2"}
    out3 = swealth.wealth_rank(group="fixed", keyword="宁欣")
    assert {x["code"] for x in out3["items"]} == {"R2"}


def test_data_coverage(fresh_db):
    db.upsert_rows("wealth_product", [
        _product("N1", ta_code="NY"), _product("N2", ta_code="NY"),
        _product("O1", ta_code="66", issuer="浦银理财"),
    ])
    db.upsert_rows("wealth_nav", _nav_series("N1", 20))
    out = swealth.wealth_rank(group="fixed")
    cov = out["data_coverage"]
    assert cov["nav_total"] == 2   # 宁银产品数
    assert cov["nav_covered"] == 1  # 有净值的产品数
