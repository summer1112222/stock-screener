# -*- coding: utf-8 -*-
"""云端 DB 种子准备（上架方案 Phase 0）：本地卷 screener.db 导出上云前的瘦身。

python -m scripts.prepare_cloud_db [db_path]

① VACUUM 回收碎片 ② 删 list_track 中 date < 近 60 自然日的行（保留近期追踪样本，
云端诊断/周报仍有数据可看）③ 打印前后体积（MB）。幂等可重跑；list_track 不存在则
跳过删减不崩（旧库可能没有该表）。只读不触网，不进任何排序路径；种子属一次性
运维操作，非投资建议。

date 列统一存 'YYYY-MM-DD' 文本，按字符串比较即可。
"""
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # noqa: E402

KEEP_DAYS = 60  # list_track 保留近 60 个自然日


def _cutoff_date() -> str:
    from datetime import date, timedelta

    return (date.today() - timedelta(days=KEEP_DAYS)).isoformat()


def prepare(db_path: str) -> dict:
    """VACUUM + list_track 裁剪，返回 {before_mb, after_mb, pruned_rows}。

    对运行中容器占用的活库（本机 a-screener 正跑时）建议先停容器或先把库拷出
    再跑——本函数的 VACUUM 需要独占，撞锁会抛 sqlite3.OperationalError（数据
    无损坏，DELETE 独立提交、重跑幂等）。WAL 库会先做 wal_checkpoint(TRUNCATE)，
    保证种子导出时单拷主文件不丢 WAL 内未落盘数据。
    """
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(f"db 不存在: {db_path}")
    if p.is_dir():
        raise ValueError(f"路径是目录,不是 db 文件: {db_path}")
    before_mb = round(p.stat().st_size / 1024 / 1024, 2)

    try:
        conn = sqlite3.connect(str(p))
        # 触发真实打开:非 SQLite 文件 connect 惰性成功,首查才抛
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as e:
        raise ValueError(f"不是合法 SQLite 库文件: {db_path} ({e})") from e
    try:
        pruned = 0
        has_track = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='list_track'"
        ).fetchone()
        if has_track:
            cur = conn.execute(
                "DELETE FROM list_track WHERE date < ?", (_cutoff_date(),)
            )
            pruned = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.commit()
        conn.execute("VACUUM")
        # VACUUM/DELETE 的写在 WAL 库均落 wal——终末 checkpoint 落回主文件并清零
        # wal,保证种子导出只拷 .db 不丢数据(非 WAL 库此 pragma 为无害 no-op)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    after_mb = round(p.stat().st_size / 1024 / 1024, 2)
    print(f"prepare_cloud_db: {db_path} {before_mb}MB → {after_mb}MB, "
          f"pruned list_track rows={pruned}")
    return {"before_mb": before_mb, "after_mb": after_mb, "pruned_rows": pruned}


def main() -> None:
    default = os.environ.get("SCREENER_DB") or "data/stock.db"
    db = sys.argv[1] if len(sys.argv) > 1 else default
    prepare(db)


if __name__ == "__main__":
    main()
