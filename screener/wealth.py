# -*- coding: utf-8 -*-
"""宁波银行理财产品三档机械排序(spec §4.3,纯读库零触网)。

分档(pre-flight 实测裁决,响应 product_class 值域 0/1/2/3/5):
- live(活钱) = "0" 现金类,排序 rate_seven 降序缺则基准兜底;
- fixed(固收) = "1"固收+"3"结构,期限区间过滤+三期限桶内基准分位排序;
- aggressive(进取) = "2"混合及权益+"5"固收+(含权益仓位),基准分位排序。

宁银产品(ta_code=="NY")join wealth_nav:净值点≥20 才算 real_annual/
nav_vol,不足诚实 None(净值从首用日积累);代销他家净值缺失诚实 None。

这是按因子的机械排序观察清单,不是推荐买入;业绩比较基准不代表实际
收益和未来表现,理财有风险。挂 cand_disclaimer(路由层)。
"""
from datetime import date

import pandas as pd

import data.db as db

# 分档 → product_class 集合(pre-flight 实测:0现金/1固收/2混合权益/3结构/5固收+)
_GROUP_CLASSES = {
    "live": {"0"},
    "fixed": {"1", "3"},
    "aggressive": {"2", "5"},
}
# 期限桶分界(固收档,桶内横截面可比,跨桶基准绝对值不可比)
_BUCKET_EDGES = [-1, 180, 400, 10**9]
_MIN_NAV_POINTS = 20  # real_annual 最少净值点(spec 实施决策)


def _today() -> str:
    return date.today().isoformat()


def _nan_none(df: pd.DataFrame) -> list[dict]:
    """NaN→None 守卫(starlette allow_nan=False 会 500,仓库惯例)。"""
    return df.astype(object).where(pd.notna(df), None).to_dict("records")


def _nav_metrics(nav_rows: list[dict]) -> dict[str, dict]:
    """按 code 聚合净值序列 → {code: {real_annual, nav_vol, points}}。

    净值点 < _MIN_NAV_POINTS → 指标 None(诚实缺失,不伪造);
    首末日期同日(span<=0)→ real_annual None 防除零。
    """
    if not nav_rows:
        return {}
    df = pd.DataFrame(nav_rows)
    df["nav_date"] = pd.to_datetime(df["nav_date"])
    out: dict[str, dict] = {}
    for code, g in df.groupby("code"):
        g = g.sort_values("nav_date")
        pts = len(g)
        first, last = g.iloc[0], g.iloc[-1]
        real_annual = None
        nav_vol = None
        if pts >= _MIN_NAV_POINTS:
            span = (last["nav_date"] - first["nav_date"]).days
            u0, u1 = first["unit_nav"], last["unit_nav"]
            if span and span > 0 and u0 and u1 and u1 > 0 and u0 > 0:
                real_annual = float((u1 / u0) ** (365.0 / span) - 1)
            chg = pd.to_numeric(g["unit_nav"], errors="coerce").pct_change()
            if chg.notna().sum() >= 2:
                nav_vol = float(chg.std())
        out[str(code)] = {
            "real_annual": real_annual, "nav_vol": nav_vol, "points": pts,
        }
    return out


def wealth_rank(group: str = "fixed", days_min: int = 90, days_max: int = 400,
                risk_max: int | None = None, issuer: str | None = None,
                keyword: str | None = None, limit: int = 50,
                bank: str | None = None) -> dict:
    """三档机械排序(多银行) → 观察清单(机械排序非推荐)。

    bank: None=全部 / 'nbcb' 宁波银行 / 'ccb' 建设银行。
    返回 {group, items, total, data_coverage, stale, fetch_date, note}。
    """
    group = group if group in _GROUP_CLASSES else "fixed"
    rows = db.query_rows("wealth_product")
    out = {
        "group": group, "items": [], "total": 0,
        "data_coverage": {"nav_total": 0, "nav_covered": 0},
        "stale": False, "fetch_date": None, "note": "",
    }
    if not rows:
        out["note"] = "无产品数据,请先触发采集(/api/wealth?refresh=true)"
        return out

    df = pd.DataFrame(rows)
    if bank:
        df = df[df["bank"] == bank]
    fetch_date = max(str(x) for x in df["fetch_date"].dropna()) \
        if df["fetch_date"].notna().any() else None
    out["fetch_date"] = fetch_date
    out["stale"] = fetch_date != _today()

    # ---- 分档与共用过滤 ----
    df = df[df["product_class"].isin(_GROUP_CLASSES[group])]
    if group == "fixed":
        # 期限过滤:仅滤"有值且出界"的行;None 保留(南银封闭式期限
        # 为中文/区间格式解析不到,缺失≠不符合,诚实不过滤)
        days = pd.to_numeric(df["deadline_days"], errors="coerce")
        if days_min is not None:
            df = df[days.isna() | (days >= days_min)]
        if days_max is not None:
            df = df[days.isna() | (days <= days_max)]
    df = df[(df["per_use_limit"].isna())
            | (pd.to_numeric(df["per_use_limit"], errors="coerce") > 0)]
    if risk_max is not None:
        df = df[pd.to_numeric(df["risk_level"], errors="coerce") <= risk_max]
    if issuer:
        df = df[df["issuer"] == issuer]
    if keyword:
        kw = str(keyword).lower()
        # regex=False: keyword 来自前端自由输入,含正则元字符按字面匹配
        # (Review I1 防御,当前 pandas 3.0 未复现 500 但跨版本不赌)
        mask = (df["name"].astype(str).str.lower()
                .str.contains(kw, na=False, regex=False)
                | df["short_name"].astype(str).str.lower().str.contains(
                    kw, na=False, regex=False)
                | df["code"].astype(str).str.lower().str.contains(
                    kw, na=False, regex=False))
        df = df[mask]

    out["total"] = len(df)
    if df.empty:
        out["note"] = "当前过滤条件下无产品"
        return out

    # ---- 排序 ----
    bench = pd.to_numeric(df["benchmark_high"], errors="coerce")
    if group == "live":
        rate = pd.to_numeric(df["rate_seven"], errors="coerce")
        df = df.assign(sort_key=rate.fillna(bench), rank_pct=None, bucket=None)
        df = df.sort_values("sort_key", ascending=False, na_position="last")
    elif group == "fixed":
        days = pd.to_numeric(df["deadline_days"], errors="coerce")
        buckets = pd.cut(days, bins=_BUCKET_EDGES, labels=False)
        df = df.assign(bucket=buckets, rank_pct=None)
        df["rank_pct"] = df.groupby("bucket", dropna=False)[
            "benchmark_high"].rank(pct=True, ascending=True)
        df = df.sort_values(["bucket", "rank_pct"], ascending=[True, False],
                            na_position="last")
    else:  # aggressive
        df = df.assign(bucket=None)
        df["rank_pct"] = df["benchmark_high"].rank(pct=True, ascending=True)
        df = df.sort_values("rank_pct", ascending=False, na_position="last")

    # ---- 附列 ----
    today = date.today()
    ipo_end = pd.to_datetime(df["ipo_end"], errors="coerce")
    df = df.assign(ipo_closing=ipo_end.apply(
        lambda d: bool(pd.notna(d)
                       and 0 <= (d.date() - today).days <= 3)))

    nav_rows = db.query_rows("wealth_nav")
    nav_metrics = _nav_metrics(nav_rows)
    ny_mask = df["ta_code"] == "NY"
    out["data_coverage"] = {
        "nav_total": int(ny_mask.sum()),
        "nav_covered": int(sum(
            1 for c in df.loc[ny_mask, "code"]
            if nav_metrics.get(str(c), {}).get("points", 0)
            >= _MIN_NAV_POINTS)),
    }
    metrics_col = df["code"].map(
        lambda c: nav_metrics.get(str(c), {}))
    df = df.assign(
        real_annual=metrics_col.map(lambda m: m.get("real_annual")),
        nav_vol=metrics_col.map(lambda m: m.get("nav_vol")),
        nav_points=metrics_col.map(lambda m: m.get("points")),
    )

    if limit and limit > 0:
        df = df.head(limit)
    elif limit is not None and limit <= 0:
        df = df.head(50)  # 负/零值钳到默认,防 limit=-1 全表倾泻(Review M6)
    out["items"] = _nan_none(df)
    return out
