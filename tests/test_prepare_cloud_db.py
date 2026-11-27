# -*- coding: utf-8 -*-
"""Task 5 云端 DB 种子准备脚本单测：VACUUM 瘦身 + list_track 老样本裁剪,幂等缺表不崩。"""
import sqlite3


def _make_db(path, with_track=True, old_date="2026-09-01", new_date="2026-11-25"):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE spot (code TEXT, name TEXT, latest_price REAL)"
    )
    conn.execute("INSERT INTO spot VALUES ('600519','贵州茅台',1500.0)")
    # 制造体积:反复写大行再删(让 freelist 出现碎片供 VACUUM 回收)
    for i in range(200):
        conn.execute("INSERT INTO spot VALUES (?,?,?)", (f"bulk{i:04d}", "x" * 2000, 1.0))
    conn.execute("DELETE FROM spot WHERE name LIKE 'xxxx%'")
    conn.commit()
    if with_track:
        conn.execute(
            "CREATE TABLE list_track (id INTEGER PRIMARY KEY, module TEXT, mode TEXT,"
            " date TEXT, code TEXT, name TEXT, score REAL, meta_json TEXT)"
        )
        conn.execute(
            "INSERT INTO list_track (module, mode, date, code, name, score, meta_json)"
            " VALUES ('quality','main',?, '600519','贵州茅台',1.0,'{}')",
            (old_date,),
        )
        conn.execute(
            "INSERT INTO list_track (module, mode, date, code, name, score, meta_json)"
            " VALUES ('quality','main',?, '000001','平安银行',0.9,'{}')",
            (new_date,),
        )
    conn.commit()
    conn.close()


def test_old_track_rows_pruned_new_kept(tmp_path, monkeypatch):
    from scripts import prepare_cloud_db as p

    db = tmp_path / "seed.db"
    _make_db(str(db), with_track=True)
    report = p.prepare(str(db))
    conn = sqlite3.connect(str(db))
    dates = [r[0] for r in conn.execute("SELECT DISTINCT date FROM list_track")]
    conn.close()
    assert dates == ["2026-11-25"]
    assert report["pruned_rows"] == 1


def test_empty_db_no_crash(tmp_path):
    from scripts import prepare_cloud_db as p

    db = tmp_path / "empty.db"
    conn = sqlite3.connect(str(db))
    conn.close()
    report = p.prepare(str(db))
    assert report["pruned_rows"] == 0
    assert db.exists()


def test_idempotent_second_run(tmp_path):
    from scripts import prepare_cloud_db as p

    db = tmp_path / "seed.db"
    _make_db(str(db), with_track=True)
    p.prepare(str(db))
    report2 = p.prepare(str(db))
    assert report2["pruned_rows"] == 0
    conn = sqlite3.connect(str(db))
    n = conn.execute("SELECT COUNT(*) FROM list_track").fetchone()[0]
    conn.close()
    assert n == 1


def test_report_has_sizes_mb(tmp_path):
    from scripts import prepare_cloud_db as p

    db = tmp_path / "seed.db"
    _make_db(str(db), with_track=True)
    report = p.prepare(str(db))
    assert "before_mb" in report and "after_mb" in report
    assert report["after_mb"] <= report["before_mb"]


def test_cutoff_date_default_60_days():
    from scripts import prepare_cloud_db as p

    cutoff = p._cutoff_date()
    assert cutoff <= "2026-11-27"
    assert cutoff >= "2026-09-28"
