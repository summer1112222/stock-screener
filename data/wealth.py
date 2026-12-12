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
        "bank": "nbcb",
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
    # spot 型全量快照:成功采集后清除**本银行**非本次批次的旧行(Review I2)——
    # DELETE 按 bank 隔离(勿清另一家银行的快照);批次日期快照防跨午夜误删。
    with db.get_conn() as conn:
        conn.execute(
            "DELETE FROM wealth_product WHERE bank = 'nbcb' "
            "AND fetch_date != ?", (batch_date,))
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


# ==================================================================
# 建设银行理财产品采集(2026-12-08 实录,spec 增补)——同表入 wealth_product,
# bank='ccb' 区分。接口:GET finance.ccb.com/tran/WCCMainPlatV5(TXCODE=NLCQ11),
# 明文 JSON 无签名;参数 Chnl_ID=10060009/FndCo_Agnc_Sale_InsID=005/
# Crt_Chnl_ID=9999999999/PD_Sl_Obj_Cd=01/Txn_BO_ID=9位地区码(北京110000000)。
# 坑:finance.ccb.com 是 legacy TLS 老服务器(需 SSL_OP_LEGACY_SERVER_CONNECT
# 定制 adapter)且必须 trust_env=False 绕系统代理(7897 对它 TLS 超时)。
# ==================================================================
_CCB_BASE = ("https://finance.ccb.com/tran/WCCMainPlatV5"
             "?CCB_IBSVersion=V5&SERVLET_NAME=WCCMainPlatV5")
_CCB_PAGE_SLEEP = 1.0  # 分页间隔(测试置 0)
_CCB_MAX_PAGES = 40
_CCB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
           "AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/158.0.0.0 Safari/537.36")


def _ccb_session() -> requests.Session:
    """建行专用会话:legacy TLS + 绕系统代理(两坑均为实测)。"""
    from requests.adapters import HTTPAdapter
    from urllib3.util.ssl_ import create_urllib3_context

    class LegacyAdapter(HTTPAdapter):
        def init_poolmanager(self, *a, **k):
            ctx = create_urllib3_context()
            ctx.options |= 0x4  # SSL_OP_LEGACY_SERVER_CONNECT
            k["ssl_context"] = ctx
            return super().init_poolmanager(*a, **k)

    s = requests.Session()
    s.trust_env = False  # 系统代理对 finance.ccb.com TLS 超时
    s.mount("https://", LegacyAdapter())
    return s


def _norm_ccb_date(s) -> str | None:
    """建行日期 '20261216' → '2026-12-16'。"""
    s = str(s or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return None


def _bench_from_text(text) -> tuple:
    """基准文本抽数值:'…2.85%-3.25%（年化）'→(0.0285,0.0325);
    单值 '2.50%'→(0.025,0.025);无数字(纯文字基准如'3个月定存利率')
    →(None,None) 诚实缺失。"""
    import re as _re
    s = str(text or "")
    m = _re.findall(r"(\d+\.?\d*)\s*%", s)
    if not m:
        return None, None
    vals = [round(float(x) / 100, 6) for x in m]
    if len(vals) == 1:
        return vals[0], vals[0]
    return vals[0], vals[-1]


def _parse_ccb_product(item: dict, fetch_date: str) -> dict:
    """建行 92 字段 → wealth_product 行(核心子集映射)。

    product_class 近似启发式(建行无现金/固收分类码,ruling 记录):
    每日申赎(LCS_Cd)→"0"活钱;Rsk_Grd_Cd>=3→"2"进取;其余→"1"固收。
    基准多为文字描述(如'3个月美元定存利率(年化)'),数值尽力抽取,
    抽不到诚实 None。起购金额在 Rmrk 文本中无结构化字段,置 None。
    """
    lcs = str(item.get("LCS_Cd") or "")
    risk = str(item.get("Rsk_Grd_Cd") or "").strip()
    risk_level = int(risk) if risk.isdigit() else None
    if "每日申赎" in lcs:
        product_class = "0"
    elif (risk_level or 0) >= 3:
        product_class = "2"
    else:
        product_class = "1"
    low, high = _bench_from_text(item.get("Exg_Pft_Cmnt"))
    # 开放式产品(长期限/2099 到期)期限天数无意义:days 置 None
    # 防活钱档排序/展示出现"26826 天";show 显示"开放式"
    _trm = _num(item.get("Ivs_Trm"))
    _open_ended = _trm is not None and (
        _trm > 30000 or str(item.get("Ivs_CODt") or "").startswith("2099"))
    return {
        "code": item.get("IvsmPd_ECD"),
        "name": item.get("Fnd_Nm"),
        "short_name": item.get("Fnd_ShrtNm"),
        "ta_code": None,
        "issuer": item.get("Co_Nm"),
        "risk_level": risk_level,
        "risk_name": {"1": "低风险", "2": "中低风险", "3": "中风险",
                      "4": "中高风险", "5": "高风险"}.get(
                          str(risk_level) if risk_level is not None else ""),
        "product_class": product_class,
        "type_name": None,
        "benchmark_num": low if low is not None else None,
        "benchmark_show": item.get("Exg_Pft_Cmnt"),
        "benchmark_low": low,
        "benchmark_high": high,
        "deadline_days": None if _open_ended else _trm,
        "deadline_show": ("开放式" if _open_ended else
                          (f"{int(_trm)}天" if _trm is not None else None)),
        "min_amount": None,
        "ipo_start": _norm_ccb_date(item.get("Rs_StDt")),
        "ipo_end": _norm_ccb_date(item.get("Rs_EdDt")),
        "end_date": _norm_ccb_date(item.get("Ivs_CODt")),
        "tot_limit": _num(item.get("BnNm_Sz_UpLm_Val")),
        "per_use_limit": _num(item.get("SplLmt")),
        "rate_seven": None,
        "rate_thirty": None,
        "max_retract": None,
        "labels": lcs or None,
        "exp_msg": " ".join(filter(None, [
            item.get("Exg_Pft_Cmnt"),
            item.get("IvsChmtPdPfCmpBss_Dsc"),
            item.get("Rmrk_2")])) or None,
        "fetch_date": fetch_date,
        "bank": "ccb",
    }


_CCB_STATES = ("0", "1", "2", "3", "4", "5", "6", "9")  # 实测非空状态(7/8 空)
_CCB_REC_IN_PAGE = 200  # 每页条数(实测 200 可行,10 太慢)


def fetch_ccb_products(txn_bo_id: str = "110000000",
                       fetch_date: str | None = None
                       ) -> tuple[list[dict], bool, str]:
    """建行产品**全集**拉取(2026-12-12 实测升级)→ (rows, ok, err)。

    遍历全部 Sel_StCd 状态 tab(实测互斥:0=334/1=在售183/2=21/3=337/
    4=24/5=546/6=143/9=621,合计 2209 含历史档;**状态中文语义未探明**,
    全集=各状态并集,售罄/到期产品由排序层 per_use_limit>0 过滤);
    Txn_BO_ID 实测不影响总数(列表本身全国,地区码仅销售区域标记)。
    每状态独立整批失败守卫。"""
    if fetch_date is None:
        fetch_date = _today()
    s = _ccb_session()
    h = {"user-agent": _CCB_UA,
         "referer": ("https://finance.ccb.com/cn/finance/products/"
                     "product_list.html"),
         "x-requested-with": "XMLHttpRequest"}
    try:
        s.get("https://finance.ccb.com/cn/finance/products/"
              "product_list.html", headers=h, timeout=_TIMEOUT)
    except Exception:  # 种 cookie 失败不致命,继续尝试
        pass
    all_rows: list[dict] = []
    for st in _CCB_STATES:
        st_rows: list[dict] = []
        st_total = 0
        for page in range(1, _CCB_MAX_PAGES + 1):
            p = {"TXCODE": "NLCQ11", "Sel_StCd": st, "Fcn_Cd": "0",
                 "Txn_BO_ID": txn_bo_id, "Chnl_ID": "10060009",
                 "FndCo_Agnc_Sale_InsID": "005",
                 "Crt_Chnl_ID": "9999999999", "PD_Sl_Obj_Cd": "01",
                 "REC_IN_PAGE": str(_CCB_REC_IN_PAGE),
                 "PAGE_JUMP": str(page)}
            try:
                r = s.get(_CCB_BASE, params=p, headers=h, timeout=_TIMEOUT)
                data = r.json()
            except Exception as e:
                return [], False, (f"建行状态{st}第{page}页请求失败: "
                                   f"{type(e).__name__}: {e}")
            grp = data.get("PROD_INFO_GRP")
            if grp is None:
                return [], False, (f"建行状态{st}第{page}页无 "
                                   f"PROD_INFO_GRP(网关拒绝?)")
            st_rows.extend(_parse_ccb_product(x, fetch_date) for x in grp)
            try:
                st_total = int(data.get("TOTAL_REC") or 0)
            except (TypeError, ValueError):
                st_total = 0
            if len(grp) < _CCB_REC_IN_PAGE or (
                    st_total and len(st_rows) >= st_total):
                break
            time.sleep(_CCB_PAGE_SLEEP)
        if st_total and len(st_rows) < st_total:
            return [], False, (f"建行状态{st}宣称{st_total}条仅取到"
                               f"{len(st_rows)}条(疑似截断,稍后重试)")
        all_rows.extend(st_rows)
    return all_rows, True, ""


def collect_ccb_products() -> tuple[int, bool, str]:
    """建行全量拉取 → 入库 wealth_product(bank='ccb') → (行数, ok, err)。"""
    db.init_db()
    batch_date = _today()
    try:
        rows, ok, err = fetch_ccb_products(fetch_date=batch_date)
    except Exception as e:
        return 0, False, f"collect_ccb_products 异常: {type(e).__name__}: {e}"
    if not ok:
        return 0, False, err
    n = db.upsert_rows("wealth_product", rows)
    with db.get_conn() as conn:
        conn.execute(
            "DELETE FROM wealth_product WHERE bank = 'ccb' "
            "AND fetch_date != ?", (batch_date,))
        conn.commit()
    return n, True, ""


# ==================================================================
# 南京银行理财产品采集(2026-12-09 侦察)——PDF 慢速路径:
# 理财销售文件公告列表(静态 UUID 分页 index/e6b25c36-N.html)→详情页→
# PDF 附件(~600KB/34页)→pypdf 文本→"第一条 产品基本要素"正则解析。
# **语义差异:南银公告=发行时销售文件,产品存续期内有效——存续累积型,
# 无 DELETE**(不按 fetch_date 清旧行);增量=每日拉首页新公告几条秒级,
# 一次性回填用 collect_njcb_products(max_products=None, max_pages=很多)。
# ==================================================================
_NJCB_LIST = ("https://www.njcb.com.cn/njcb/grjr/_301379/lc73/zycp/"
              "558542/559192/index.html")
_NJCB_ARTICLE_RE = re.compile(r'href=["\']([^"\']*article_[^"\']+)["\']')
_NJCB_PDF_RE = re.compile(r'href=["\']([^"\']*\.pdf)["\']')
_NJCB_NEXT_RE = re.compile(r'tagname="([^"]+-\d+\.html)"[^>]*>\s*'
                           r'下一页')  # 锚定"下一页"文本:第2页起分页控件
# 上一页(-N)tagname 在前,裸 tagname 正则会误取上一页死循环 1↔2 页
_NJCB_SLEEP = 1.0  # 单链接间隔(公告站宽容,礼貌限速)


def _pdf_text_from_bytes(data: bytes) -> str:
    """PDF 字节 → 全文文本(pypdf 逐页拼接;失败返空串)。"""
    import io as _io

    import pypdf
    try:
        rd = pypdf.PdfReader(_io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in rd.pages)
    except Exception:
        return ""


_NJCB_RISK_MAP = {"低风险": 1, "中低风险": 2, "中风险": 3,
                  "中高风险": 4, "高风险": 5}


def _parse_njcb_term(term: str) -> int | None:
    """'10 年'→3650 / '60 天'→60 / '6 个月'→180;解析不了 None。"""
    m = re.match(r"(\d+)\s*(年|月|天|日)", str(term or "").strip())
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return n * 365 if unit == "年" else (n * 30 if unit == "月" else n)


def _parse_njcb_pdf_text(text: str, fetch_date: str) -> dict | None:
    """南银销售文件 PDF 文本 → wealth_product 行(要素表正则解析)。

    解析失败(无产品编码/名称)返 None,调用方跳过。
    product_class 近似:现金管理类→"0";混合/权益→"2";余(固收)→"1"。
    """
    if not text:
        return None
    m_code = re.search(r"理财产品代码\s+([A-Za-z0-9]+)", text)
    m_name = re.search(r"产品名称\s+(.{4,80}?)\s+产品类型", text, re.S)
    if not m_code or not m_name:
        return None
    name = re.sub(r"\s+", "", m_name.group(1))
    ptype = re.search(r"产品类型\s+(.{2,40}?)\s+募集方式", text, re.S)
    ptype_s = re.sub(r"\s+", "", ptype.group(1)) if ptype else ""
    if "现金管理" in ptype_s:
        product_class = "0"
    elif "混合" in ptype_s or "权益" in ptype_s:
        product_class = "2"
    else:
        product_class = "1"
    m_risk = re.search(r"风险等级为(低风险|中低风险|中风险|中高风险|"
                       r"高风险)", text)
    risk = _NJCB_RISK_MAP.get(m_risk.group(1)) if m_risk else None
    m_term = re.search(r"理财期限\s+(\d+\s*[年月天日])", text)
    term_s = m_term.group(1).strip() if m_term else None
    deadline_days = _parse_njcb_term(term_s) if term_s else None
    # 基准双形态(实测):数值型"…（年化）2.13%"与公式型"…为 7 天通知
    # 存款基准利率+0.3%"——数值优先(范围过滤+前文'利率'检查防把公式
    # 加点 0.3% 当基准),公式型仅保留展示文本数值诚实 None。
    bench = None
    bench_high = None
    bench_show = None
    flat = re.sub(r"\s+", " ", text)
    # 区间型优先:"业绩比较基准（年化）2.13%-2.38%" / "为年化 2.13%-2.38%"
    m_range = re.search(r"业绩比较基准[（(]?(?:\s*年化)?[）)]?\s*"
                        r"(?:为\s*(?:年化\s*)?)?"
                        r"(\d+(?:\.\d+)?)\s*%?\s*[-—~]\s*"
                        r"(\d+(?:\.\d+)?)\s*%", flat)
    m_num = re.search(r"业绩比较基准[（(]?(?:\s*年化)?[）)]?\s*"
                      r"(?:为\s*(?:年化\s*)?)?"
                      r"(\d+(?:\.\d+)?)\s*%", flat)
    if m_range:
        lo = round(float(m_range.group(1)) / 100, 6)
        hi = round(float(m_range.group(2)) / 100, 6)
        pre = flat[max(0, m_range.start() - 30):m_range.start()]
        if 0.001 <= lo <= 0.2 and 0.001 <= hi <= 0.2 and "利率" not in pre:
            bench, bench_high = lo, hi
            bench_show = (f"{m_range.group(1)}%-{m_range.group(2)}%")
    elif m_num:
        v = round(float(m_num.group(1)) / 100, 6)
        pre = flat[max(0, m_num.start() - 30):m_num.start()]
        if 0.001 <= v <= 0.2 and "利率" not in pre:
            bench = v
            bench_high = v
            bench_show = f"{m_num.group(1)}%"
    if bench is None:
        m_formula = re.search(r"业绩比较基准[（(]?(?:\s*年化)?[）)]?\s*为\s*"
                              r"([^。]{10,80})", flat)
        if m_formula:
            bench_show = m_formula.group(1).strip()[:60] or None
    # 币种字段暂不落库(wealth_product 无列),文本里供 exp 语义参考
    return {
        "code": m_code.group(1),
        "name": name,
        "short_name": name[:20],
        "ta_code": None,
        "issuer": "南银理财",
        "risk_level": risk,
        "risk_name": m_risk.group(1) if m_risk else None,
        "product_class": product_class,
        "type_name": ptype_s or None,
        "benchmark_num": bench,
        "benchmark_show": bench_show,
        "benchmark_low": bench,
        "benchmark_high": bench_high,
        "deadline_days": deadline_days,
        "deadline_show": term_s,
        "min_amount": None,
        "ipo_start": None,
        "ipo_end": None,
        "end_date": None,
        "tot_limit": None,
        "per_use_limit": None,
        "rate_seven": None,
        "rate_thirty": None,
        "max_retract": None,
        "labels": None,
        "exp_msg": ("业绩比较基准不是预期收益率,不代表未来表现和实际收益,"
                    "不构成收益承诺。理财非存款、产品有风险。"),
        "fetch_date": fetch_date,
        "bank": "njcb",
    }


# 南银专用直连会话(trust_env=False 绕系统代理——实测回填走代理 7897
# 时 PDF 下载慢速/连接堆积 CLOSE_WAIT,直连正常)
_NJCB_REQ = requests.Session()
_NJCB_REQ.trust_env = False


def fetch_njcb_products(max_products: int | None = 20, max_pages: int = 2,
                        fetch_date: str | None = None,
                        on_batch=None) -> tuple[list[dict], bool, str]:
    """公告列表翻页 → 详情页 → PDF → 要素行 → (rows, ok, err)。

    max_products=None 不限(全量回填);单条失败跳过,至少一条成功即 ok。
    on_batch(rows): 分批回调(每攒 50 行调用并清空缓冲,返回值忽略)——
    全量回填数小时**边采边入库**,中途失败已入库的分批不丢、进度可见。
    """
    if fetch_date is None:
        fetch_date = _today()
    headers = {"user-agent": _CCB_UA}
    links: list[str] = []
    list_url = _NJCB_LIST
    for _ in range(max_pages):
        try:
            r = _NJCB_REQ.get(list_url, headers=headers, timeout=_TIMEOUT)
            r.encoding = "utf-8"  # 南银站固定 UTF-8,apparent_encoding 摇摆致翻页中断
        except Exception:  # 列表页失败即止(首页失败才整体失败)
            break
        page_links = _NJCB_ARTICLE_RE.findall(r.text)
        for lnk in page_links:
            u = lnk if lnk.startswith("http") else (
                "https://www.njcb.com.cn" + lnk)
            if u not in links:
                links.append(u)
        if max_products and len(links) >= max_products:
            links = links[:max_products]
            break
        m_next = _NJCB_NEXT_RE.search(r.text)
        if not m_next:
            break
        nxt = m_next.group(1)
        list_url = nxt if nxt.startswith("http") else (
            "https://www.njcb.com.cn" + nxt)
        time.sleep(_NJCB_SLEEP)
    if not links:
        return [], False, "公告列表页无链接(页面结构变化?)"

    rows: list[dict] = []
    errs = []
    for link in links:
        try:
            dr = _NJCB_REQ.get(link, headers=headers, timeout=_TIMEOUT)
            dr.encoding = "utf-8"
            m_pdf = _NJCB_PDF_RE.search(dr.text)
            if not m_pdf:
                errs.append(f"{link[-30:]}: 无PDF附件")
                continue
            pdf_url = m_pdf.group(1)
            pdf_url = pdf_url if pdf_url.startswith("http") else (
                "https://www.njcb.com.cn" + pdf_url)
            pr = _NJCB_REQ.get(pdf_url, headers=headers, timeout=60)
            row = _parse_njcb_pdf_text(
                _pdf_text_from_bytes(pr.content), fetch_date)
            if row:
                rows.append(row)
                if on_batch and len(rows) >= 50:
                    on_batch(rows)
                    rows = []
            else:
                errs.append(f"{link[-30:]}: PDF无要素表")
        except Exception as e:
            errs.append(f"{link[-30:]}: {type(e).__name__}")
        time.sleep(_NJCB_SLEEP)
    ok = True  # 分批模式下已入库批次即成功;整体由调用方按累计判定
    if on_batch and rows:
        on_batch(rows)  # 尾批 flush
        rows = []
    return rows, ok, "; ".join(errs)[:400] if errs else ""


def collect_njcb_products(max_products: int | None = 20,
                          max_pages: int = 2,
                          full: bool = False) -> tuple[int, bool, str]:
    """南银公告 PDF 采集 → 入库(bank='njcb',**存续累积无 DELETE**)。

    full=True: 全量回填(翻全部列表页,数千条公告,后台跑数小时);
    默认增量(首页新公告几条)。首次空库由 server 启动 daemon 触发
    full 回填(库内 njcb 行数不足视为未回填)。"""
    if full:
        max_products = None
        max_pages = 200
    db.init_db()
    total = [0]  # 分批累计(闭包可变)

    def _batch_upsert(batch: list[dict]) -> None:
        total[0] += db.upsert_rows("wealth_product", batch)

    try:
        rows, ok, err = fetch_njcb_products(
            max_products=max_products, max_pages=max_pages,
            on_batch=_batch_upsert if full else None)
    except Exception as e:
        # 全量模式分批已入库的部分保留(存续累积无 DELETE,不丢)
        if full and total[0]:
            return total[0], True, f"中途异常已入库 {total[0]} 行: {e}"
        return 0, False, f"collect_njcb_products 异常: {type(e).__name__}: {e}"
    if not ok:
        return total[0], bool(total[0]), err
    n = total[0] + (db.upsert_rows("wealth_product", rows)
                    if rows else 0)
    return n, True, err


# ==================================================================
# 存款挂牌利率表(2026-12-10,spec 增补)——宁波/南银自动采集,建行静态录入
# (建行官网利率页为异步渲染无法直采,以 2026-09 挂牌利率手工录入,
# source 诚实标注;利率表变化低频年一两次)。横比视图 deposit_compare。
# ==================================================================
_TERM_DAYS = {"活期": 0, "一天": 1, "七天": 7, "三个月": 90, "六个月": 180,
              "半年": 180, "一年": 365, "二年": 730, "三年": 1095,
              "五年": 1825, "协定": 0}
# 类目标题行 → category(行扫描时切换上下文)
_DEPOSIT_CAT_PATTERNS = [
    (re.compile(r"活期存款"), "活期"),
    (re.compile(r"整存整取"), "整存整取"),
    (re.compile(r"零存整取|整存零取|存本取息"), "零存整取"),
    (re.compile(r"协定存款"), "协定存款"),
    (re.compile(r"通知存款"), "通知存款"),
    (re.compile(r"定活两便"), "定活两便"),
]
_NBCB_DEPOSIT_URL = ("https://www.nbcb.com.cn/home_page/jrxx/ckll/"
                     "cmbckll/")
_NJCB_DEPOSIT_LIST = ("https://www.njcb.com.cn/njcb/index/khfw3/jrxx84/"
                      "cdll/index.html")
# 建行 2026-09 挂牌(城乡居民,官网异步渲染不可直采,静态录入)
_CCB_STATIC_DEPOSITS = [
    ("活期", "活期", 0.05), ("整存整取", "三个月", 0.65),
    ("整存整取", "六个月", 0.85), ("整存整取", "一年", 0.95),
    ("整存整取", "二年", 1.05), ("整存整取", "三年", 1.25),
    ("整存整取", "五年", 1.30), ("协定存款", "协定", 0.10),
]


def _parse_deposit_table(html: str, bank: str, fetch_date: str,
                         source: str) -> list[dict]:
    """利率表 HTML → wealth_deposit 行(行扫描,类目标题切换上下文)。"""
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S)
    out = []
    category = None
    for tr in rows:
        tds = [re.sub(r"<[^>]+>|\s|&nbsp;", "", c)
               for c in re.findall(r"<t[d][^>]*>(.*?)</t[d]>", tr, re.S)]
        if not tds or not any(tds):
            continue
        first = tds[0]
        matched_cat = False
        for pat, cat in _DEPOSIT_CAT_PATTERNS:
            if pat.search(first):
                category = cat
                matched_cat = True
                break
        if matched_cat:
            # "一、活期存款 0.05"同值行(类目+利率合一)
            if len(tds) >= 2 and _num(tds[1]) is not None:
                out.append({
                    "bank": bank, "category": category, "term": "活期"
                    if category == "活期" else "协定",
                    "term_days": _TERM_DAYS.get(
                        "活期" if category == "活期" else "协定", 0),
                    "rate": round(_num(tds[1]) / 100, 6),
                    "min_amount": None, "source": source,
                    "fetch_date": fetch_date})
            continue
        # 期限行:首列是期限词,次列是利率
        if category and len(tds) >= 2:
            term = first
            rate = _num(tds[1])
            if term in _TERM_DAYS and rate is not None:
                out.append({
                    "bank": bank, "category": category, "term": term,
                    "term_days": _TERM_DAYS[term],
                    "rate": round(rate / 100, 6), "min_amount": None,
                    "source": source, "fetch_date": fetch_date})
    return out


def collect_nbcb_deposits() -> tuple[int, bool, str]:
    """宁波银行存款利率表(官网公示页静态表格) → 入库。"""
    db.init_db()
    fd = _today()
    try:
        r = requests.get(_NBCB_DEPOSIT_URL, headers={
            "user-agent": _CCB_UA}, timeout=_TIMEOUT)
        r.encoding = "utf-8"
    except Exception as e:
        return 0, False, f"宁波利率页失败: {type(e).__name__}: {e}"
    # 页面含 3 张表(个人/单位/保证金),只取第一张=个人存款利率表
    tables = re.findall(r"<table[^>]*>.*?</table>", r.text, re.S)
    table_html = tables[0] if tables else r.text
    rows = _parse_deposit_table(table_html, "nbcb", fd, "nbcb官网")
    if not rows:
        return 0, False, "宁波利率表解析 0 行(页面结构变化?)"
    with db.get_conn() as conn:
        conn.execute("DELETE FROM wealth_deposit WHERE bank = 'nbcb' AND category != '大额存单'",)
        conn.commit()
    n = db.upsert_rows("wealth_deposit", rows)
    return n, True, ""


def collect_njcb_deposits() -> tuple[int, bool, str]:
    """南京银行存款利率表(利率栏目 article 静态页) → 入库。"""
    db.init_db()
    fd = _today()
    headers = {"user-agent": _CCB_UA}
    try:
        r = requests.get(_NJCB_DEPOSIT_LIST, headers=headers,
                         timeout=_TIMEOUT)
        r.encoding = r.apparent_encoding or "utf-8"
        links = re.findall(r'href="([^"]*article[^"]*)"[^>]*>\s*'
                           r'([^<]{0,30}存款利率[^<]{0,10})', r.text)
        if not links:
            return 0, False, "南银利率栏目无'存款利率'公告链接"
        url = links[0][0]
        url = url if url.startswith("http") else (
            "https://www.njcb.com.cn" + url)
        ar = requests.get(url, headers=headers, timeout=_TIMEOUT)
        ar.encoding = ar.apparent_encoding or "utf-8"
    except Exception as e:
        return 0, False, f"南银利率表失败: {type(e).__name__}: {e}"
    rows = _parse_deposit_table(ar.text, "njcb", fd, "njcb官网")
    if not rows:
        return 0, False, "南银利率表解析 0 行(页面结构变化?)"
    with db.get_conn() as conn:
        conn.execute("DELETE FROM wealth_deposit WHERE bank = 'njcb' AND category != '大额存单'",)
        conn.commit()
    n = db.upsert_rows("wealth_deposit", rows)
    return n, True, ""


def collect_ccb_deposits() -> tuple[int, bool, str]:
    """建行挂牌利率静态录入(官网利率页异步渲染不可直采,诚实标注)。"""
    db.init_db()
    fd = _today()
    rows = [{
        "bank": "ccb", "category": cat, "term": term,
        "term_days": _TERM_DAYS.get(term, 0), "rate": round(rate / 100, 6),
        "min_amount": None,
        "source": "静态录入(2026-09挂牌,官网异步渲染不可直采)",
        "fetch_date": fd,
    } for cat, term, rate in _CCB_STATIC_DEPOSITS]
    with db.get_conn() as conn:
        conn.execute("DELETE FROM wealth_deposit WHERE bank = 'ccb' AND category != '大额存单'",)
        conn.commit()
    n = db.upsert_rows("wealth_deposit", rows)
    return n, True, ""


# 大额存单手工种子(2026-12-11 三家 App 实录,用户报数录入)——进 git
# 使新库/部署自动恢复;INSERT OR IGNORE 语义保证用户后续手工更新优先
_MANUAL_DEPOSIT_SEEDS = [
    ("nbcb", "一年", 365, 0.0155, 200000),
    ("njcb", "一年", 365, 0.0145, 200000),
    ("ccb", "一年", 365, 0.0135, 200000),
    ("nbcb", "三年", 1095, 0.0190, 200000),
    ("njcb", "三年", 1095, 0.0175, 200000),
    ("ccb", "三年", 1095, 0.0165, 200000),
    ("nbcb", "半年", 180, 0.0130, 200000),
    ("njcb", "半年", 180, 0.0120, 200000),
    ("ccb", "半年", 180, 0.0110, 200000),
    ("nbcb", "三个月", 90, 0.0110, 200000),
    ("njcb", "三个月", 90, 0.0100, 200000),
    ("ccb", "三个月", 90, 0.0090, 200000),
    ("nbcb", "一个月", 30, 0.0095, 200000),
    ("njcb", "一个月", 30, 0.0085, 200000),
    ("ccb", "一个月", 30, 0.0075, 200000),
    ("nbcb", "二年", 730, 0.0170, 200000),
    ("njcb", "二年", 730, 0.0160, 200000),
    ("ccb", "二年", 730, 0.0150, 200000),
]


def seed_manual_deposits() -> int:
    """大额存单种子入库(仅库中无该键时写入,幂等,不覆盖手工更新)。"""
    db.init_db()
    fd = _today()
    n = 0
    with db.get_conn() as conn:
        for bank, term, days, rate, min_amt in _MANUAL_DEPOSIT_SEEDS:
            cur = conn.execute(
                "INSERT OR IGNORE INTO wealth_deposit "
                "(bank, category, term, term_days, rate, min_amount, "
                "source, fetch_date) VALUES (?, '大额存单', ?, ?, ?, ?, "
                "'手工录入', ?)",
                (bank, term, days, rate, min_amt, fd))
            n += cur.rowcount if cur.rowcount > 0 else 0
        conn.commit()
    return n


def collect_deposits() -> dict:
    """三家存款利率表采集汇总(refresh_all 接线入口)。

    附带幂等 seed 大额存单手工种子(INSERT OR IGNORE 不覆盖手工更新)。"""
    seed_manual_deposits()
    out = {}
    for name, fn in (("nbcb", collect_nbcb_deposits),
                     ("njcb", collect_njcb_deposits),
                     ("ccb", collect_ccb_deposits)):
        try:
            n, ok, err = fn()
            out[name] = {"rows": n, "ok": ok, "err": err[:80]}
        except Exception as e:
            out[name] = {"rows": 0, "ok": False,
                         "err": f"{type(e).__name__}: {e}"[:80]}
    return out


def deposit_compare() -> dict:
    """存款利率横比视图:同 (category, term_days) 跨行并排+最优行。

    term 名按 term_days 归一("半年"/"六个月"并一行)。机械汇总,
    以银行实际执行利率为准,非投资建议。
    """
    rows = db.query_rows("wealth_deposit")
    groups: dict[tuple, dict] = {}
    for r in rows:
        key = (r["category"], r["term_days"] or 0)
        g = groups.setdefault(key, {"category": r["category"],
                                    "term_days": r["term_days"] or 0,
                                    "term": r["term"], "rates": {},
                                    "min_amounts": {}, "sources": {}})
        g["rates"][r["bank"]] = r["rate"]
        if r.get("min_amount") is not None:
            g["min_amounts"][r["bank"]] = r["min_amount"]
        g["sources"][r["bank"]] = r["source"]
    items = []
    for g in sorted(groups.values(), key=lambda x: (
            0 if x["category"] == "活期" else 1, x["term_days"] or 0)):
        rates = g["rates"]
        best = max(rates, key=lambda b: rates[b]) if rates else None
        items.append({"category": g["category"], "term": g["term"],
                      "term_days": g["term_days"], "rates": rates,
                      "min_amounts": g.get("min_amounts") or {},
                      "best_bank": best})
    return {"items": items, "total": len(items),
            "note": "" if items else "无存款利率数据(先触发采集)"}
