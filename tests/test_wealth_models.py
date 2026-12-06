# -*- coding: utf-8 -*-
"""wealth_product/wealth_nav 两表定义与建表(设计 docs/superpowers/specs/2026-12-06-nbcb-wealth-design.md §4.2)。"""
import data.db as db
import data.models as models


def _fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    db.init_db()


def test_wealth_tables_created(tmp_path, monkeypatch):
    _fresh_db(tmp_path, monkeypatch)
    assert db.query_rows("wealth_product") == []
    assert db.query_rows("wealth_nav") == []


def test_wealth_table_fields_registered():
    assert "wealth_product" in models.TABLE_FIELDS
    assert "wealth_nav" in models.TABLE_FIELDS
    assert models.TABLE_FIELDS["wealth_product"] == {
        "code", "name", "short_name", "ta_code", "issuer", "risk_level",
        "risk_name", "product_class", "type_name", "benchmark_num",
        "benchmark_show", "benchmark_low", "benchmark_high", "deadline_days",
        "deadline_show", "min_amount", "ipo_start", "ipo_end", "end_date",
        "tot_limit", "per_use_limit", "rate_seven", "rate_thirty",
        "max_retract", "labels", "exp_msg", "fetch_date",
    }
    assert models.TABLE_FIELDS["wealth_nav"] == {
        "code", "nav_date", "unit_nav", "cum_nav", "seven_day_yield",
        "issuer", "source",
    }


def test_wealth_upsert_roundtrip(tmp_path, monkeypatch):
    """upsert_rows 白名单写入 + PK(code,nav_date) REPLACE 幂等。"""
    _fresh_db(tmp_path, monkeypatch)
    db.upsert_rows("wealth_product", [{
        "code": "ZJN2610267A", "name": "宁银理财 | 晶耀固定收益类封闭式人民币理财267号-A",
        "risk_level": 2, "product_class": "2", "benchmark_low": 0.022,
        "benchmark_high": 0.022, "deadline_days": 397, "rate_seven": None,
        "fetch_date": "2026-12-06", "未知列": "应被白名单丢弃",
    }])
    rows = db.query_rows("wealth_product")
    assert len(rows) == 1
    assert rows[0]["code"] == "ZJN2610267A"
    assert "未知列" not in rows[0]

    db.upsert_rows("wealth_nav", [
        {"code": "ZJN2610267A", "nav_date": "2026-12-03", "unit_nav": 1.0123,
         "source": "nbcb官网"},
        {"code": "ZJN2610267A", "nav_date": "2026-12-03", "unit_nav": 1.0130,
         "source": "nbcb官网"},  # 同 PK 第二遍 REPLACE
    ])
    nav = db.query_rows("wealth_nav")
    assert len(nav) == 1
    assert nav[0]["unit_nav"] == 1.0130
