# -*- coding: utf-8 -*-
"""宁波银行在售理财产品采集（公开披露接口机械采集，非投资建议）。

数据源(spec §3.1, 2026-12-06 Chrome DevTools 实录+curl 验证):
- POST https://e.nbcb.com.cn/zhongtai/finance/prds/p-onsale-channel
  网关头伪造即可(x-gw-nonce/x-gw-time 等),无 cookie 依赖无签名校验;
  分页 turnPageShowNum=500/页实测可行,全量 2199 只≈5 页;
  响应明文 JSON,H_STATUS=="000000" 为成功。
- 筛选参数须走 query string(body 里的被服务端忽略——pre-flight 实测);
  本模块按无筛选全量拉取,分档过滤在排序层按响应字段本地做。

合规边界:只读宁波银行官网公开披露数据,零登录态零账户数据;
约定 (rows, ok, err) 三元组,异常不抛崩,NaN→None 守卫。

接口限流(实测):连续快速请求触发 SSL handshake failure,
分页间 _PAGE_SLEEP 秒间隔(测试 monkeypatch 为 0)。
"""
import io
import re
import time
import uuid
import zipfile
from datetime import date
from urllib.parse import urljoin

import pandas as pd
import requests

import data.db as db

_ONSALE_URL = "https://e.nbcb.com.cn/zhongtai/finance/prds/p-onsale-channel"
_TIMEOUT = 20
_PAGE_SLEEP = 10.0  # 分页间隔(限流实测:2s 会被拒,10s 稳定过,5页全量≈50s)
_PAGE_RETRIES = 3  # 页级重试次数(瞬时 SSL 拒绝实测常见,指数退避)
_RETRY_BACKOFF = (10.0, 20.0, 30.0)


def _today() -> str:
    return date.today().isoformat()


def _gw_headers() -> dict:
    """构造网关头:伪造 nonce/时间戳即可,无签名校验(spec §3.1 实录)。"""
    ts = int(time.time() * 1000)
    return {
        "content-type": "application/json;charset=UTF-8",
        "x_gw_app_id": "1101",
        "x-gw-nonce": str(uuid.uuid4()),
        "x-gw-time": str(ts),
        "x-gw-time-offset": "0",
        "x-gw-data-encrypt-id": "110101",
        "x-gw-back-http-method": "GET",
        "x-requested-with": "XMLHttpRequest",
        "origin": "https://e.nbcb.com.cn",
        "referer": "https://e.nbcb.com.cn/nebank/?start=EXTWB01&extWealth=1",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/158.0.0.0 Safari/537.36",
    }


def _num(v):
    """数值清洗:None/'--'/空串/非数 → None;其余 float。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s or s == "--":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_benchmark(show: str | None, num):
    """业绩比较基准解析(spec Review Focus #1):

    - 单值 "2.20%" → low=high=0.022;
    - 区间 "2.15%-2.35%" → low=0.0215, high=0.0235;
    - 解析失败 → (None, None),benchmark_num 用 yieldNum 兜底。
    """
    if not show:
        return None, None
    s = str(show).replace("％", "%").strip()
    if "%" in s:
        parts = [p.strip().rstrip("%") for p in s.split("-")]
        try:
            vals = [round(float(p) / 100, 6) for p in parts]
        except ValueError:
            return None, None
        if len(vals) == 1:
            return vals[0], vals[0]
        if len(vals) == 2:
            return vals[0], vals[1]
    return None, None


def _parse_product(item: dict, fetch_date: str) -> dict:
    """接口单条产品 → wealth_product 行(spec §3.1 字段映射表)。

    fetch_date 由批次快照统一传入(跨午夜守卫:页间各自现取日期会
    导致 DELETE 非当日时误删午夜前的页,实测丢 2000/2500 行)。
    pfirstAmt 单位未定(样本 100000 与 1 两档,spec §5),原样存不换算。
    """
    low, high = _parse_benchmark(item.get("yieId"), item.get("yieldNum"))
    return {
        "code": item.get("prdCode"),
        "name": item.get("prdName"),
        "short_name": item.get("prdShortName"),
        "ta_code": item.get("taCode"),
        "issuer": item.get("taName"),
        "risk_level": _num(item.get("riskLevel")),
        "risk_name": item.get("riskName"),
        "product_class": item.get("prdClassify"),
        "type_name": item.get("typeName"),
        "benchmark_num": _num(item.get("yieldNum")),
        "benchmark_show": item.get("expectedRateShow") or item.get("yieId"),
        "benchmark_low": low,
        "benchmark_high": high,
        "deadline_days": _num(item.get("prdDeadlineSortInt")),
        "deadline_show": item.get("prdDeadlineShow"),
        "min_amount": _num(item.get("pfirstAmt")),
        "ipo_start": item.get("ipoStartDate"),
        "ipo_end": item.get("ipoEndDate"),
        "end_date": item.get("endDate"),
        "tot_limit": _num(item.get("totLimit")),
        "per_use_limit": _num(item.get("perUseLimit")),
        "rate_seven": _pct_num(item.get("rateSeven")),
        "rate_thirty": _pct_num(item.get("rateThirty")),
        "max_retract": _num(item.get("maxRetract")),
        "labels": item.get("prdLabel"),
        "exp_msg": item.get("expMsg"),
        "fetch_date": fetch_date,
    }


def _onsale_page(curr_page: int, page_size: int) -> tuple[list, int, bool, str]:
    """单页请求 → (list, total, ok, err)。

    翻页由 turnPageBeginPos(起始行号)控制——实测 offSet 参数对网关
    无效,固定 BeginPos=1 会每页拉同一批数据(500 唯一 code×5 页重复)。

    页级重试:瞬时失败(SSL 拒绝/超时,限流冷却实测)指数退避重试
    _PAGE_RETRIES 次;网关非 000000 属业务失败不重试。
    """
    begin_pos = (curr_page - 1) * page_size + 1  # 起始行号
    query = {
        "turnPageBeginPos": begin_pos, "turnPageShowNum": page_size,
        "prdNameOrCode": "", "offSet": curr_page, "currPage": curr_page,
    }
    body = {
        "turnPageBeginPos": begin_pos, "turnPageShowNum": str(page_size),
        "prdNameOrCode": "", "offSet": curr_page, "currPage": curr_page,
    }
    last_err = ""
    for attempt in range(_PAGE_RETRIES):
        try:
            r = requests.post(_ONSALE_URL, params=query, json=body,
                              headers=_gw_headers(), timeout=_TIMEOUT)
            data = r.json()
        except Exception as e:  # 网络/解析异常:退避后重试,不抛崩
            last_err = f"第{curr_page}页请求失败: {type(e).__name__}: {e}"
            if attempt < _PAGE_RETRIES - 1:
                time.sleep(_RETRY_BACKOFF[min(attempt, len(_RETRY_BACKOFF) - 1)])
            continue
        head = data.get("head") or {}
        if head.get("H_STATUS") != "000000":
            return [], 0, False, (f"第{curr_page}页网关非000000: "
                                  f"{head.get('H_STATUS')} {head.get('H_MSG')}")
        bodyd = data.get("body") or {}
        return bodyd.get("list") or [], bodyd.get("turnPageTotalNum") or 0, True, ""
    return [], 0, False, last_err


def fetch_onsale_products(page_size: int = 500, max_pages: int = 10,
                          fetch_date: str | None = None
                          ) -> tuple[list[dict], bool, str]:
    """分页拉全量在售产品 → (rows, ok, err)。

    fetch_date 缺省取调用时刻日期,**批次内统一**(跨午夜守卫)。
    Review Focus #3 整批失败守卫:任一页失败 → ([], False, err),
    绝不返回半量(防半量快照被排序层当成全集)。
    """
    if fetch_date is None:
        fetch_date = _today()
    all_rows: list[dict] = []
    total = 0
    for page in range(1, max_pages + 1):
        lst, total, ok, err = _onsale_page(page, page_size)
        if not ok:
            return [], False, err
        all_rows.extend(_parse_product(x, fetch_date) for x in lst)
        if len(lst) < page_size:
            break
        if len(all_rows) >= int(total or 0) > 0:
            break
        time.sleep(_PAGE_SLEEP)
    # 限流截断守卫(容器实测 73/2500 不报错):宣称 total 远大于实取行数
    # → 数据不完整,整批作废诚实失败(勿把半量当全量入库排序)
    if total and len(all_rows) < int(total):
        return [], False, (f"接口宣称{int(total)}条仅取到{len(all_rows)}条"
                           f"(疑似限流截断,稍后重试)")
    return all_rows, True, ""


def collect_products() -> tuple[int, bool, str]:
    """全量拉取 → 入库 wealth_product(spot 型全量快照) → (行数, ok, err)。

    batch_date 在采集开始时快照,DELETE 与写入同日期——采集跨午夜时
    旧行仍按本次批次日期判定(午夜前的页不会被误删)。
    """
    db.init_db()
    batch_date = _today()  # 批次日期快照(跨午夜守卫)
    try:
        rows, ok, err = fetch_onsale_products(fetch_date=batch_date)
    except Exception as e:  # 双保险:实现层不应抛,这里兜底不崩
        return 0, False, f"collect_products 异常: {type(e).__name__}: {e}"
    if not ok:
        return 0, False, err
    n = db.upsert_rows("wealth_product", rows)
    # spot 型全量快照:成功采集后清除非本次批次的旧行(Review I2)——
    # 已下架/募集结束的产品不残留继续参与排序;DELETE 用批次日期,
    # 采集跨午夜也不会误删本次午夜前拉到的页。
    with db.get_conn() as conn:
        conn.execute("DELETE FROM wealth_product WHERE fetch_date != ?",
                     (batch_date,))
        conn.commit()
    return n, True, ""


# ==================================================================
# 宁银理财净值公告采集(spec §3.3)——仅覆盖宁银自家产品;代销他家净值缺失
# 诚实 None(排序层 data_coverage 标注)。
# 官网 zip 附件下载受 EO_Bot JS 反爬挑战(requests 无法执行 JS 种 cookie),
# 真网可能整体失败——按 (0, False, err) 诚实返回,不阻塞产品列表主功能。
# ==================================================================
_NAV_LIST_URL = ("https://www.nbcb.com.cn/individual_client/grlccp/"
                 "xxpl/jzgg/")
_NAV_SLEEP = 1.5  # 链接间间隔(同域限流防护,测试置 0)
_LINK_RE = re.compile(r'href=["\']([^"\']*?jzgg/\d{6}/t\d+_\d+\.shtml)["\']')
_ZIP_RE = re.compile(r'href=["\']([^"\']*?W\d+\.zip)["\']')

# zip 内表列名 → 规范列(宽松别名,真实结构待真网联调校准)
_NAV_COL_ALIASES = {
    "code": ("产品代码", "产品登记编码", "代码", "产品编码", "登记编码"),
    "name": ("产品名称", "产品简称", "名称", "简称"),
    "nav_date": ("净值日期", "估值日期", "公告日期", "日期"),
    "unit_nav": ("单位净值", "份额净值", "最新净值"),
    "cum_nav": ("累计净值", "累计单位净值"),
    "seven_day_yield": ("七日年化收益率", "七日年化", "7日年化", "七日年化(%)"),
}


def _pct_num(v):
    """七日年化列清洗:'2.85%'→0.0285;纯数值原样;坏值 None。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("％", "%")
    if not s or s == "--":
        return None
    try:
        return float(s.rstrip("%")) / 100 if "%" in s else float(s)
    except ValueError:
        return None


def _map_nav_columns(df: pd.DataFrame) -> pd.DataFrame:
    """按别名把公告表列名映射到规范列;未命中的列丢弃。"""
    rename = {}
    for col in df.columns:
        key = str(col).strip()
        for std, aliases in _NAV_COL_ALIASES.items():
            if std in rename:
                continue
            if key in aliases:
                rename[col] = std
                break
    return df.rename(columns=rename)


def _parse_nav_table(name: str, raw: bytes) -> list[dict]:
    """zip 内单个表文件 → wealth_nav 行(空/解析失败返 [])。"""
    low = name.lower()
    if low.endswith(".csv"):
        df = pd.read_csv(io.BytesIO(raw), encoding="utf-8-sig", dtype=str)
    elif low.endswith((".xlsx", ".xls")):
        df = pd.read_excel(io.BytesIO(raw))
    else:
        return []
    df = _map_nav_columns(df)
    if "code" not in df.columns or "nav_date" not in df.columns:
        return []
    rows = []
    for _, r in df.iterrows():
        nav_date = pd.to_datetime(r.get("nav_date"), errors="coerce")
        if pd.isna(nav_date):
            continue
        rows.append({
            "code": str(r.get("code", "")).strip() or None,
            "nav_date": nav_date.strftime("%Y-%m-%d"),
            "unit_nav": _num(r.get("unit_nav")),
            "cum_nav": _num(r.get("cum_nav")),
            "seven_day_yield": _pct_num(r.get("seven_day_yield")),
            "issuer": "宁银理财",
            "source": "nbcb官网",
        })
    return [r for r in rows if r["code"]]


def _nav_headers() -> dict:
    return {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/158.0.0.0 Safari/537.36"}


def collect_nav(max_links: int = 10) -> tuple[int, bool, str]:
    """净值公告列表页 → 详情页 zip → 解压入库 → (行数, ok, err)。

    单链接失败跳过记 err;至少一链接成功即 ok=True。全失败 (0, False, err)。
    幂等(PK code+nav_date REPLACE),重跑不重复。
    """
    db.init_db()
    try:
        r = requests.get(_NAV_LIST_URL, headers=_nav_headers(),
                         timeout=_TIMEOUT)
        r.encoding = "utf-8"
        # 抓完整 href 路径(绝对/相对均可),urljoin 正确拼 base
        links = [m if m.startswith("http") else urljoin(_NAV_LIST_URL, m)
                 for m in dict.fromkeys(_LINK_RE.findall(r.text))]
        links = links[:max_links]
    except Exception as e:
        return 0, False, f"净值公告列表页失败: {type(e).__name__}: {e}"
    if not links:
        return 0, False, "净值公告列表页无链接(页面结构变化?)"

    total = 0
    errs = []
    for link in links:
        page_url = urljoin(_NAV_LIST_URL, link)
        try:
            pr = requests.get(page_url, headers=_nav_headers(),
                              timeout=_TIMEOUT)
            pr.encoding = "utf-8"
            m = _ZIP_RE.search(pr.text)
            if not m:
                errs.append(f"{link}: 无 zip 附件")
                continue
            zip_url = urljoin(page_url, m.group(1))
            zr = requests.get(zip_url, headers=_nav_headers(),
                              timeout=_TIMEOUT)
            zf = zipfile.ZipFile(io.BytesIO(zr.content))
            table_names = [x for x in zf.namelist()
                           if x.lower().endswith((".csv", ".xlsx", ".xls"))]
            rows = []
            for tname in table_names:
                rows.extend(_parse_nav_table(tname, zf.read(tname)))
            if rows:
                total += db.upsert_rows("wealth_nav", rows)
            else:
                errs.append(f"{link}: zip 无可解析净值行")
        except Exception as e:
            errs.append(f"{link}: {type(e).__name__}: {e}")
        time.sleep(_NAV_SLEEP)
    ok = total > 0
    return total, ok, "; ".join(errs)[:500] if errs else ""
