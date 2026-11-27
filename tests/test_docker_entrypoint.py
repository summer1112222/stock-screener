# -*- coding: utf-8 -*-
"""docker-entrypoint.sh 行为测试：cron 链路失败不拖死服务（服务可用优先）。

用 PATH 注入假 crontab/cron/uvicorn（stdout marker 代替真服务），
不依赖 Docker、不触网。sh 不可用时跳过（Windows CI 环境守卫）。
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ENTRY = REPO / "docker-entrypoint.sh"

SH = shutil.which("sh")


def _fake_bin(tmp_path: Path) -> Path:
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    return d


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, newline="\n", encoding="utf-8")
    path.chmod(0o755)


def _run_entry(tmp_path: Path) -> subprocess.CompletedProcess:
    marker = tmp_path / "uvicorn_ran"
    d = _fake_bin(tmp_path)
    _write_exec(d / "uvicorn", f"#!/bin/sh\ntouch '{marker.as_posix()}'\n")
    env = os.environ.copy()
    env["PATH"] = str(d) + os.pathsep + env.get("PATH", "")
    r = subprocess.run(
        [SH, str(ENTRY)], env=env, capture_output=True, text=True, timeout=30
    )
    r.marker = marker  # type: ignore[attr-defined]
    return r


@pytest.mark.skipif(SH is None, reason="sh 不在 PATH(非 Git Bash 环境)")
def test_crontab_and_cron_failure_do_not_kill_service(tmp_path):
    """REFRESH_CRON 非法/平台无 cron 权限时,uvicorn 仍须起(容器不进崩溃循环)。"""
    d = _fake_bin(tmp_path)
    _write_exec(d / "crontab", "#!/bin/sh\nexit 1\n")  # 非法行 → crontab 返回非零
    _write_exec(d / "cron", "#!/bin/sh\nexit 1\n")  # 守护化失败
    _write_exec(d / "uvicorn", f"#!/bin/sh\ntouch '{(tmp_path / 'uvicorn_ran').as_posix()}'\n")
    env = os.environ.copy()
    env["PATH"] = str(d) + os.pathsep + env.get("PATH", "")
    env["REFRESH_CRON"] = '"10 16 * * * echo 带引号的非法粘帖"'
    r = subprocess.run(
        [SH, str(ENTRY)], env=env, capture_output=True, text=True, timeout=30
    )
    assert (tmp_path / "uvicorn_ran").exists(), (
        f"entrypoint 在 cron 链路失败后未起服务 rc={r.returncode} "
        f"stderr={r.stderr!r}"
    )
    assert r.returncode == 0


@pytest.mark.skipif(SH is None, reason="sh 不在 PATH(非 Git Bash 环境)")
def test_happy_path_writes_crontab_and_starts_service(tmp_path):
    """正常链路:默认 cron 行写入 crontab,cron 起来,uvicorn exec。"""
    d = _fake_bin(tmp_path)
    tabfile = tmp_path / "crontab_received"
    _write_exec(d / "crontab", f"#!/bin/sh\ncat > '{tabfile.as_posix()}'\n")
    _write_exec(d / "cron", "#!/bin/sh\nexit 0\n")
    _write_exec(d / "uvicorn", f"#!/bin/sh\ntouch '{(tmp_path / 'uvicorn_ran').as_posix()}'\n")
    env = os.environ.copy()
    env["PATH"] = str(d) + os.pathsep + env.get("PATH", "")
    r = subprocess.run(
        [SH, str(ENTRY)], env=env, capture_output=True, text=True, timeout=30
    )
    tab = tabfile.read_text(encoding="utf-8")
    assert "16" in tab and "/api/refresh" in tab
    assert (tmp_path / "uvicorn_ran").exists()
    assert r.returncode == 0


@pytest.mark.skipif(SH is None, reason="sh 不在 PATH(非 Git Bash 环境)")
def test_default_cron_line_is_observable(tmp_path):
    """默认 cron 行输出接 PID1 stdout(uvicorn=容器日志),采集失败可见不落黑洞。

    镜像无 syslog 守护进程,vixie-cron 自身日志无处落;curl 静默重定向 /dev/null
    会让 16:10 采集失败完全不可见(Task 6 排障盲区)。
    """
    d = _fake_bin(tmp_path)
    tabfile = tmp_path / "crontab_received"
    _write_exec(d / "crontab", f"#!/bin/sh\ncat > '{tabfile.as_posix()}'\n")
    _write_exec(d / "cron", "#!/bin/sh\nexit 0\n")
    _write_exec(d / "uvicorn", "#!/bin/sh\nexit 0\n")
    env = os.environ.copy()
    env["PATH"] = str(d) + os.pathsep + env.get("PATH", "")
    env.pop("REFRESH_CRON", None)
    subprocess.run([SH, str(ENTRY)], env=env, capture_output=True, timeout=30)
    tab = tabfile.read_text(encoding="utf-8")
    assert "/proc/1/fd/1" in tab, f"默认 cron 行未接容器日志: {tab!r}"
    assert "/dev/null" not in tab, f"默认 cron 行仍输出到黑洞: {tab!r}"


@pytest.mark.skipif(SH is None, reason="sh 不在 PATH(非 Git Bash 环境)")
def test_refresh_cron_env_overrides_default(tmp_path):
    """REFRESH_CRON 环境变量整体覆盖默认行。"""
    d = _fake_bin(tmp_path)
    tabfile = tmp_path / "crontab_received"
    _write_exec(d / "crontab", f"#!/bin/sh\ncat > '{tabfile.as_posix()}'\n")
    _write_exec(d / "cron", "#!/bin/sh\nexit 0\n")
    _write_exec(d / "uvicorn", "#!/bin/sh\nexit 0\n")
    env = os.environ.copy()
    env["PATH"] = str(d) + os.pathsep + env.get("PATH", "")
    env["REFRESH_CRON"] = "30 15 * * * curl -s -X POST http://localhost:8000/api/refresh"
    subprocess.run([SH, str(ENTRY)], env=env, capture_output=True, timeout=30)
    assert "30 15" in tabfile.read_text(encoding="utf-8")
