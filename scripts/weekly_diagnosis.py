# -*- coding: utf-8 -*-
"""排序有效性周报：把 diagnose_ranking 的只读诊断结果渲染为 markdown 周报落 docs/diagnosis/。

架构优化 B1(2026-11-24 设计方案):把"人工想起来才跑"的排序诊断升级为可 cron 的幂等周报,
报告即文件、零新表、只读 list_track、不触网、绝不进任何排序/筛选路径。
合规:只输出历史收益统计事实,非预测、非荐股、非买卖点、盈亏自负。
用法: python -m scripts.weekly_diagnosis [--out-dir DIR]
云端 cron 接线属上架方案(--out-dir /app/var/diagnosis 预留)。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from datetime import date, datetime

try:
    from zoneinfo import ZoneInfo

    #: 周报归属日期须按北京时区取:UTC 容器凌晨/早晨跑 cron 时 date.today() 会把
    #: 报告归错 ISO 周(云端 cron 接线必修项,同 data/calendar 时区坑先例)。
    _CST: "ZoneInfo | None" = ZoneInfo("Asia/Shanghai")
except Exception:
    _CST = None  # 无 tzdata(系统+pip 均无)→退 naive date 不崩

from data import db
from scripts.diagnose_ranking import (head_vs_all, factor_deciles,
                                      penetration_layers, quality_structure)
from backtest.tracker import split_by_default

_DISCLAIMER = "历史统计事实，非预测、非荐股、非买卖点，盈亏自负"
_KS = ("ret_k1", "ret_k3", "ret_k5")
_K_LABELS = {"ret_k1": "k1", "ret_k3": "k3", "ret_k5": "k5"}
_HEADS = ("top10", "top20")


def report_path(as_of: "date | None" = None, out_dir: "str | Path" = "docs/diagnosis") -> Path:
    """周报文件路径:ISO 年-周命名(同周重复运行覆盖同一文件,幂等)。"""
    d = as_of or date.today()
    iso = d.isocalendar()
    return Path(out_dir) / f"{iso[0]}-W{iso[1]:02d}.md"


def verdict(hva: "dict | None") -> dict:
    """头部 vs 整体区分度机械判定(top10 与全体的 ret_k3 中位数之差)。

    阈值(经验先验,docstring 披露):diff>0.005 有区分度;0<diff<=0.005 边际弱;
    diff<=0 无区分度;中位数缺失(收益未回填/样本空)诚实报"样本不足"。
    """
    def _med(which, k="ret_k3"):
        try:
            return hva[which][k]["median"]
        except (TypeError, KeyError):
            return None

    top10 = _med("top10")
    allv = _med("all")
    if top10 is None or allv is None:
        return {"top10_k3_median": top10, "all_k3_median": allv,
                "diff": None, "conclusion": "样本不足"}
    diff = round(top10 - allv, 6)
    if diff > 0.005:
        concl = "头部有区分度"
    elif diff > 0:
        concl = "区分度边际弱"
    else:
        concl = "头部无区分度"
    return {"top10_k3_median": top10, "all_k3_median": allv,
            "diff": diff, "conclusion": concl}


def _fmt(v, pct=False):
    if v is None:
        return "—"
    if pct:
        return f"{v:.0%}"
    if isinstance(v, float):
        return f"{v:+.4f}"
    return str(v)


def _md_table(header: list, rows: list) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def _hva_table(hva: dict) -> str:
    """头部 vs 整体表:top10/top20 × k1/k3/k5 的中位数/胜率对照。"""
    rows = []
    for h in _HEADS:
        for k in _KS:
            hs = hva.get(h, {}).get(k, {}) or {}
            as_ = hva.get("all", {}).get(k, {}) or {}
            rows.append([h, _K_LABELS[k],
                         _fmt(hs.get("median")), _fmt(as_.get("median")),
                         _fmt(None if hs.get("median") is None or as_.get("median") is None
                              else round(hs["median"] - as_["median"], 6)),
                         _fmt(hs.get("win_rate"), pct=True), _fmt(as_.get("win_rate"), pct=True),
                         hs.get("n", 0)])
    return _md_table(["分层", "k", "头部中位数", "整体中位数", "diff", "头部胜率", "整体胜率", "n"], rows)


def _fmt_deciles(fd: dict) -> str:
    """五因子分档:各因子 5 档 ret_k3 中位数序列(机械单调性肉眼可判)。"""
    rows = []
    for f, ent in fd.items():
        dec = (ent or {}).get("deciles") or {}
        med = [_fmt(dec.get(i, {}).get("median")) for i in range(5)]
        rows.append([f] + med)
    return _md_table(["因子(低→高档)", "档0中位", "档1中位", "档2中位", "档3中位", "档4中位"], rows)


def _fmt_penetration(pen: dict) -> str:
    """穿透分层:meta 数值键高/低两半的 ret_k3 对照。"""
    rows = []
    for k, ent in (pen or {}).items():
        hi = (ent or {}).get("high", {}) or {}
        lo = (ent or {}).get("low", {}) or {}
        rows.append([k, _fmt(hi.get("median")), _fmt(hi.get("win_rate"), pct=True), hi.get("n", 0),
                     _fmt(lo.get("median")), _fmt(lo.get("win_rate"), pct=True), lo.get("n", 0)])
    return _md_table(["键", "高半中位", "高半胜率", "高半n", "低半中位", "低半胜率", "低半n"], rows)


def _fmt_structure(qs: dict) -> str:
    """通过率结构:每日记录数(最多展示近 10 日,总量另计)。"""
    if not qs:
        return "（空）"
    days = sorted(qs.keys())
    recent = days[-10:]
    rows = [[d, qs[d].get("n", 0)] for d in recent]
    return (f"共 {len(days)} 个交易日(展示近 {len(recent)} 日)\n\n"
            + _md_table(["日期", "记录数"], rows))


def render_report(modules: dict, as_of: date) -> str:
    """渲染周报 markdown。modules 结构见 collect()。"""
    iso = as_of.isocalendar()
    lines = [
        f"# 排序有效性周报 {iso[0]}-W{iso[1]:02d}",
        "",
        f"- 生成日期: {as_of.isoformat()}",
        "- 样本窗口: list_track 全历史(截至今日,收益回填截至上次 /api/track/fill)",
        f"- 合规: {_DISCLAIMER}",
        "- 数据来源: list_track 只读诊断(diagnose_ranking 同口径);本报告不进任何排序/筛选路径",
        "",
    ]
    for m in ("nextday", "quality", "smart_money"):
        ent = modules.get(m) or {}
        n = ent.get("n", 0)
        lines.append(f"## {m}（{n} 行）")
        lines.append("")
        if not n:
            lines.append("无追踪样本")
            lines.append("")
            continue
        for g in ("default", "custom"):
            hva = ent.get(g)
            if not hva:
                continue
            v = verdict(hva)
            diff_s = "—" if v["diff"] is None else f"{v['diff']:+.4f}"
            lines.append(f"### {g}组")
            lines.append("")
            lines.append("**头部 vs 整体**（前视收益中位数/胜率，topN=每日按 rank 取头部）")
            lines.append("")
            lines.append(_hva_table(hva))
            lines.append("")
            lines.append(f"结论(top10 ret_k3): **{v['conclusion']}**(diff={diff_s})")
            lines.append("")
        if m == "nextday":
            if ent.get("factor_deciles"):
                lines.append("**五因子分档**（因子值 5 档 × ret_k3 中位数,单调性肉眼可判）")
                lines.append("")
                lines.append(_fmt_deciles(ent["factor_deciles"]))
                lines.append("")
            if ent.get("penetration"):
                lines.append("**穿透分层**（meta 标注键高/低两半 ret_k3 对照）")
                lines.append("")
                lines.append(_fmt_penetration(ent["penetration"]))
                lines.append("")
        elif m == "quality":
            if ent.get("quality_structure"):
                lines.append("**通过率结构**（每日记录数,样本枯竭/通过率代理）")
                lines.append("")
                lines.append(_fmt_structure(ent["quality_structure"]))
                lines.append("")
        elif m == "smart_money":
            if ent.get("penetration"):
                lines.append("**穿透分层**（meta 标注键高/低两半 ret_k3 对照）")
                lines.append("")
                lines.append(_fmt_penetration(ent["penetration"]))
                lines.append("")
    return "\n".join(lines)


def _load_capped(module: str, as_of_str: str) -> list:
    """读 list_track 该模块全量行并截至今日(保守:防未来日期样本混入)。"""
    rows = db.query_rows("list_track", where="module=?", params=(module,),
                         order_by="date ASC, rank ASC", limit=0)
    return [r for r in rows if (r.get("date") or "") <= as_of_str]


def collect(modules: tuple = ("nextday", "quality", "smart_money"),
            as_of: "date | None" = None) -> dict:
    """聚合三模块诊断数据,返回 render_report 的 modules 形参结构。

    只读 list_track;module 特有段(因子分档/穿透分层/通过率结构)对齐
    diagnose_ranking.main 的段逻辑,但 custom 组只做 head_vs_all。
    """
    as_of_str = (as_of or date.today()).isoformat()
    out: dict = {}
    for m in modules:
        rows = _load_capped(m, as_of_str)
        ent: dict = {"n": len(rows), "default": None, "custom": None,
                     "factor_deciles": None, "penetration": None,
                     "quality_structure": None}
        if rows:
            groups = split_by_default(rows)
            for g in ("default", "custom"):
                grows = groups.get(g) or []
                ent[g] = head_vs_all(grows) if grows else None
            if m == "nextday":
                ent["factor_deciles"] = factor_deciles(rows)
                ent["penetration"] = penetration_layers(rows)
            elif m == "quality":
                ent["quality_structure"] = quality_structure(rows)
            elif m == "smart_money":
                ent["penetration"] = penetration_layers(rows)
        out[m] = ent
    return out


def _as_of(now: "datetime | None" = None) -> date:
    """周报归属日:aware now 折算北京时区(UTC 容器周日凌晨=北京周一,归对 ISO 周);
    无 tzdata 退 naive 直接取日期(now 可注入测试)。"""
    if now is None:
        now = datetime.now(_CST) if _CST is not None else datetime.now()
    if now.tzinfo is not None and _CST is not None:
        return now.astimezone(_CST).date()
    return now.date()


def main(argv: list | None = None) -> Path:
    """CLI 入口:采集→渲染→落盘。返回周报文件路径(同 ISO 周幂等覆盖)。"""
    import argparse
    p = argparse.ArgumentParser(description="排序有效性周报(只读 list_track,合规:历史统计事实非预测)")
    p.add_argument("--out-dir", default="docs/diagnosis", help="输出目录(云端 cron 用 /app/var/diagnosis)")
    args = p.parse_args(argv)
    as_of = _as_of()
    modules = collect(as_of=as_of)
    md = render_report(modules, as_of)
    path = report_path(as_of=as_of, out_dir=args.out_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(md, encoding="utf-8")
    print(f"周报已落盘: {path}")
    return path


if __name__ == "__main__":
    main()
