# -*- coding: utf-8 -*-
"""云上数据源探针单测：mock PROBES 合成通道，不触网。
云上跑一次的东西，单通道挂/全挂都不崩、诚实写 err 进 JSON。"""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_probe_all_failures_no_crash(tmp_path, monkeypatch):
    from scripts import cloud_source_probe as p

    def dead():
        raise RuntimeError("blocked")

    monkeypatch.setattr(p, "PROBES", [("dead", dead)])
    out = tmp_path / "probe.json"
    res = p.run_probes(out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["dead"]["ok"] is False
    assert "blocked" in data["dead"]["err"]
    assert data["dead"]["ms"] >= 0
    assert res == data  # 返回值与落盘一致


def test_probe_ok_records_latency(tmp_path, monkeypatch):
    from scripts import cloud_source_probe as p

    monkeypatch.setattr(p, "PROBES", [("alive", lambda: 1)])
    out = tmp_path / "probe.json"
    p.run_probes(out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["alive"]["ok"] is True
    assert data["alive"]["err"] is None
    assert data["alive"]["ms"] >= 0


def test_probe_mixed_continues_on_failure(tmp_path, monkeypatch):
    """部分通道挂,后续通道继续探,不中断。"""
    from scripts import cloud_source_probe as p

    def boom():
        raise RuntimeError("x")

    monkeypatch.setattr(p, "PROBES", [("a", boom), ("b", lambda: 2), ("c", boom)])
    p.run_probes(tmp_path / "probe.json")
    data = json.loads((tmp_path / "probe.json").read_text(encoding="utf-8"))
    assert [data[k]["ok"] for k in ("a", "b", "c")] == [False, True, False]
