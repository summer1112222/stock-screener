# -*- coding: utf-8 -*-
"""排序有效性周报单测：纯函数合成数据，不触网不触库。
合规：只渲染历史收益统计事实，非预测非荐股非买卖点。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from datetime import date

from scripts.weekly_diagnosis import report_path, verdict, render_report, collect, main


def _mk_hva():
    """最小 head_vs_all 形状(对齐 diagnose_ranking.head_vs_all 返回)。"""
    def st(n, med, wr):
        return {"n": n, "median": med, "win_rate": wr}
    return {
        "all": {"ret_k1": st(50, 0.005, 0.5), "ret_k3": st(50, 0.01, 0.52), "ret_k5": st(50, 0.02, 0.55)},
        "top10": {"ret_k1": st(30, 0.015, 0.6), "ret_k3": st(30, 0.03, 0.6), "ret_k5": st(30, 0.04, 0.62)},
        "top20": {"ret_k1": st(40, 0.01, 0.55), "ret_k3": st(40, 0.02, 0.57), "ret_k5": st(40, 0.03, 0.58)},
    }


def _mk_modules():
    hva = _mk_hva()
    dec = {"mom_5_1": {"deciles": {i: {"n": 10, "median": 0.01 * (i + 1), "win_rate": 0.5}
                                   for i in range(5)}}}
    pen = {"quality_pct": {"high": {"n": 25, "median": 0.02, "win_rate": 0.6},
                           "low": {"n": 25, "median": 0.005, "win_rate": 0.45}}}
    return {
        "nextday": {"n": 120, "default": hva, "custom": None,
                    "factor_deciles": dec, "penetration": pen},
        "quality": {"n": 80, "default": hva, "custom": hva,
                    "quality_structure": {"2026-09-18": {"n": 5}, "2026-09-19": {"n": 4}}},
        "smart_money": {"n": 200, "default": hva, "custom": None, "penetration": pen},
    }


def test_report_path_iso_week():
    assert report_path(date(2026, 11, 24)).name == "2026-W48.md"
    # 跨年边界:2027-01-01(周五)按 ISO 归 2026 年第 53 周
    assert report_path(date(2027, 1, 1)).name == "2026-W53.md"


def test_verdict_distinct():
    v = verdict(_mk_hva())
    assert v["top10_k3_median"] == 0.03
    assert v["all_k3_median"] == 0.01
    assert v["diff"] == 0.02
    assert v["conclusion"] == "头部有区分度"


def test_verdict_insufficient_samples():
    hva = {"all": {"ret_k3": {"n": 0, "median": None, "win_rate": None}}}
    assert verdict(hva)["conclusion"] == "样本不足"
    assert verdict(None)["conclusion"] == "样本不足"


def test_verdict_borderline_and_negative():
    hva = {"all": {"ret_k3": {"n": 50, "median": 0.01, "win_rate": 0.5}},
           "top10": {"ret_k3": {"n": 30, "median": 0.013, "win_rate": 0.5}}}
    assert verdict(hva)["conclusion"] == "区分度边际弱"
    hva2 = {"all": {"ret_k3": {"n": 50, "median": 0.01, "win_rate": 0.5}},
            "top10": {"ret_k3": {"n": 30, "median": 0.008, "win_rate": 0.5}}}
    assert verdict(hva2)["conclusion"] == "头部无区分度"


def test_render_report_empty_module():
    md = render_report({"nextday": {"n": 0, "default": None, "custom": None,
                                    "factor_deciles": None, "penetration": None}},
                       date(2026, 11, 24))
    assert "无追踪样本" in md
    assert "2026-W48" in md


def test_render_report_has_disclaimer_and_sections():
    md = render_report(_mk_modules(), date(2026, 11, 24))
    assert "历史统计事实，非预测" in md
    for kw in ("nextday", "quality", "smart_money", "default组", "头部 vs 整体", "样本窗口"):
        assert kw in md
    # 每个非空模块的默认组结论都要渲染出来
    assert "头部有区分度" in md


def test_collect_bad_meta_json(monkeypatch):
    """坏 meta_json 不崩;as_of 截断未来日期样本。"""
    rows = [
        {"module": "nextday", "mode": "today", "date": "2026-11-20", "rank": 1,
         "code": "600000", "ret_k1": 0.01, "ret_k3": 0.02, "meta_json": "not-json{"},
        {"module": "nextday", "mode": "today", "date": "2026-12-01", "rank": 2,  # 未来日期,截掉
         "code": "600001", "ret_k1": 0.01, "ret_k3": 0.02, "meta_json": "{}"},
    ]
    monkeypatch.setattr("scripts.weekly_diagnosis.db.query_rows", lambda *a, **k: rows)
    out = collect(("nextday",), as_of=date(2026, 11, 24))
    assert out["nextday"]["n"] == 1  # 未来行被截断
    # 坏 meta_json 不抛异常,因子分档段为空结构
    assert out["nextday"]["factor_deciles"]["mom_5_1"]["deciles"] == {}
    # 每日按 rank 取头部仍可算(唯一一行为 top10)
    assert out["nextday"]["default"]["top10"]["ret_k3"]["n"] == 1


def test_main_writes_idempotent(monkeypatch, tmp_path):
    """空样本诚实渲染;同 ISO 周重跑覆盖同一文件不重复。"""
    monkeypatch.setattr("scripts.weekly_diagnosis.db.query_rows", lambda *a, **k: [])
    p1 = main(["--out-dir", str(tmp_path)])
    assert p1.exists()
    assert "无追踪样本" in p1.read_text(encoding="utf-8")
    p2 = main(["--out-dir", str(tmp_path)])
    assert p2 == p1
    assert len(list(tmp_path.glob("*.md"))) == 1  # 幂等:同周只一个文件


def test_as_of_utc_sunday_night_maps_to_cst_monday():
    """UTC 容器周日凌晨-早晨跑 cron 时,as_of 须按北京时区归日(归错 ISO 周的根因)。

    场景(deferred minors #1):UTC 2026-12-13 22:00(周日)= 北京 2026-12-14 06:00
    (周一) → 应归周一,周报落 2026-W51 而非 W50。
    """
    from datetime import datetime, timezone
    from scripts import weekly_diagnosis as wd
    from zoneinfo import ZoneInfo

    d = wd._as_of(datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc))
    assert d == date(2026, 12, 14)
    assert d.isocalendar()[1] == 51  # W51,非 W50

    # 真实系统有 tzdata 时,naive/未注入路径也按 CST 折算
    if ZoneInfo("Asia/Shanghai") is not None:
        d2 = wd._as_of()  # 真实时钟
        assert isinstance(d2, date)


def test_as_of_falls_back_when_no_tzdata(monkeypatch):
    """无 tzdata(_CST=None)退 naive 取日期不崩(同 data/calendar 惯例)。"""
    from datetime import datetime, timezone
    from scripts import weekly_diagnosis as wd

    monkeypatch.setattr(wd, "_CST", None)
    d = wd._as_of(datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc))
    assert d == date(2026, 12, 14)  # 直接取 UTC 日期(退化为容器本地语义)
