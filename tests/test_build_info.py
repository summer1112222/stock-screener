# -*- coding: utf-8 -*-
"""build-info 部署诊断路由 smoke 测试:结构 + 只读性(不触库不触网)。"""
from fastapi.testclient import TestClient

from api.server import app

client = TestClient(app)


def test_build_info_route_structure():
    r = client.get("/api/build-info")
    assert r.status_code == 200
    body = r.json()
    assert "disclaimer" in body
    data = body["data"]
    for key in (
        "build_id",
        "akshare",
        "screeener_db_env",
        "cwd",
        "seed_exists",
        "seed_size",
        "entrypoint_marker",
    ):
        assert key in data
    # 本地跑 server.py 时种子通常不在镜像位置,只验证类型语义
    assert isinstance(data["seed_exists"], bool)
    assert isinstance(data["seed_size"], int)
