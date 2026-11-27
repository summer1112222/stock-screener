# -*- coding: utf-8 -*-
"""云上数据源出口 IP 探针：在目标部署环境(微信云托管/CVM)跑一次，逐通道验证可用性。

上架方案 Phase 0(2026-11-21)：云端出口 IP 与家里不同(CVM 与云托管出口池也不同)，
家里被封的东财在云端可能是通的，反之亦然——先探再建。通道集合取诊断价值最高的
轻量调用(预算<3 分钟,不跑 refresh 类重采集)。结果写 JSON(目录优先 SCREENER_CACHE_DIR)，
stdout 打印各通道 ok/err/耗时。
合规：只做连通性探活，读公开行情数据，不荐股不预测；本脚本只读不写业务库。
用法: python -m scripts.cloud_source_probe [--out PATH]
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import json
import os
import time
from datetime import date


def _probe_tdx() -> int:
    """通达信 TCP 7709 直连(历史 K/财报/盘口主源,数据骨干)。"""
    from data import pytdx_client
    rows = pytdx_client.get_quote(["600519"])
    if not rows:
        raise RuntimeError("tdx get_quote 返回空(服务器池全不可达?)")
    return len(rows)


def _probe_ths_board() -> int:
    """THS 板块静态表(成分股降级链,东财被封时的板块兜底)。"""
    from data import board_stocks
    rows = board_stocks.fetch_constituents("银行", "行业", max_pages=1)
    if not rows:
        raise RuntimeError("THS 板块成分股返回空")
    return len(rows)


def _probe_em_board_names() -> int:
    """东财板块名接口(被封面验证:家里 IP 被封,云端待证)。"""
    import akshare as ak
    df = ak.stock_board_industry_name_em()
    if df is None or df.empty:
        raise RuntimeError("东财板块名接口返回空(大概率被封)")
    return len(df)


def _probe_northbound() -> int:
    """北向市场级净买(akshare hist_em,东财另一端点族)。"""
    from data.calendar import latest_trading_day
    from data.smart_money import _nb_market_total
    res = _nb_market_total(latest_trading_day())
    if res is None:
        raise RuntimeError("北向市场级行返回 None(端点不可用或当日无数据)")
    return 1


PROBES = [
    ("tdx_quote", _probe_tdx),
    ("ths_board", _probe_ths_board),
    ("em_board_names", _probe_em_board_names),
    ("northbound", _probe_northbound),
]


def run_probes(out_path: Path) -> dict:
    """逐通道探活：单通道失败记 {ok:False, err, ms} 继续，全挂不抛崩。

    ok 语义=拿到非空数据(诚实 None 返回的通道按无数据记失败)，
    与 data 层"优雅降级"不同——探针要的就是裸结论。
    """
    out: dict = {}
    for name, fn in PROBES:
        t0 = time.perf_counter()
        try:
            v = fn()
            ent = {"ok": True, "err": None, "ms": round((time.perf_counter() - t0) * 1000, 1),
                   "result": v, "probed_at": date.today().isoformat()}
        except Exception as e:  # noqa: BLE001  # 探针本意:任何失败都要诚实记录不崩
            ent = {"ok": False, "err": f"{type(e).__name__}: {e}",
                   "ms": round((time.perf_counter() - t0) * 1000, 1),
                   "result": None, "probed_at": date.today().isoformat()}
        out[name] = ent
        print(f"{name}: {'ok' if ent['ok'] else 'ERR'} {ent['ms']}ms {ent['err'] or ''}".rstrip())
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    n_ok = sum(1 for v in out.values() if v["ok"])
    print(f"探针完成: {n_ok}/{len(out)} 通道可用 → {out_path}")
    return out


def main(argv: list | None = None) -> dict:
    import argparse
    cache = os.environ.get("SCREENER_CACHE_DIR") or "data/cache"
    default_out = str(Path(cache) / "cloud_source_probe.json")
    p = argparse.ArgumentParser(description="云上数据源出口 IP 探活(只读,合规:非预测非荐股)")
    p.add_argument("--out", default=default_out, help="结果 JSON 路径(SCREENER_CACHE_DIR 优先)")
    args = p.parse_args(argv)
    return run_probes(Path(args.out))


if __name__ == "__main__":
    main()
