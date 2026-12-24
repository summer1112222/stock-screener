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


@pytest.mark.skipif(SH is None, reason="sh 不在 PATH(非 Git Bash 环境)")
def test_default_three_cron_lines(tmp_path):
    """B1' 云端轨道:默认 crontab 三行(refresh/daily_track/weekly_diagnosis),
    全部输出接 PID1 stdout,命令段无 %(vixie-cron 换行陷阱)。"""
    d = _fake_bin(tmp_path)
    tabfile = tmp_path / "crontab_received"
    _write_exec(d / "crontab", f"#!/bin/sh\ncat > '{tabfile.as_posix()}'\n")
    _write_exec(d / "cron", "#!/bin/sh\nexit 0\n")
    _write_exec(d / "uvicorn", "#!/bin/sh\nexit 0\n")
    env = os.environ.copy()
    env["PATH"] = str(d) + os.pathsep + env.get("PATH", "")
    for k in ("REFRESH_CRON", "TRACK_CRON", "WEEKLY_CRON"):
        env.pop(k, None)
    subprocess.run([SH, str(ENTRY)], env=env, capture_output=True, timeout=30)
    tab = tabfile.read_text(encoding="utf-8")
    assert "/api/refresh" in tab
    assert "scripts.daily_track" in tab
    assert "scripts.weekly_diagnosis" in tab
    assert "/app/var/diagnosis" in tab
    # 三条行都接容器日志,且命令段不含 %(cron 换行陷阱)
    assert tab.count("/proc/1/fd/1") >= 3
    for line in tab.splitlines():
        if line.strip() and not line.startswith("#"):
            assert "%" not in line, f"cron 命令段含 %: {line!r}"
    # 2026-12-24 云端实测坑:cron 作业 PATH 不含 /usr/local/bin(裸 python not found)
    # 且 cwd=/root 非 /app(-m scripts 找不到模块)——python 行必须 cd /app && 绝对路径
    for line in tab.splitlines():
        if "python -m scripts." in line:
            assert line.lstrip().startswith("0 ")  # 定时段
            assert "cd /app &&" in line, f"python cron 行缺 cd /app: {line!r}"
            assert "/usr/local/bin/python" in line, f"python cron 行缺绝对路径: {line!r}"


@pytest.mark.skipif(SH is None, reason="sh 不在 PATH(非 Git Bash 环境)")
def test_track_and_weekly_cron_env_override(tmp_path):
    """TRACK_CRON/WEEKLY_CRON 各自覆盖本行;REFRESH_CRON 只替换 refresh 行,
    track/weekly 默认行仍在(行为从'整体覆盖'收窄为'逐行覆盖')。"""
    d = _fake_bin(tmp_path)
    tabfile = tmp_path / "crontab_received"
    _write_exec(d / "crontab", f"#!/bin/sh\ncat > '{tabfile.as_posix()}'\n")
    _write_exec(d / "cron", "#!/bin/sh\nexit 0\n")
    _write_exec(d / "uvicorn", "#!/bin/sh\nexit 0\n")
    env = os.environ.copy()
    env["PATH"] = str(d) + os.pathsep + env.get("PATH", "")
    env["TRACK_CRON"] = "30 18 * * * python -m scripts.daily_track"
    env["WEEKLY_CRON"] = "0 22 * * 0 python -m scripts.weekly_diagnosis --out-dir /app/var/diagnosis"
    env["REFRESH_CRON"] = "15 16 * * * curl -s -X POST http://localhost:8000/api/refresh"
    subprocess.run([SH, str(ENTRY)], env=env, capture_output=True, timeout=30)
    tab = tabfile.read_text(encoding="utf-8")
    assert "30 18" in tab and "15 16" in tab
    assert "0 22" in tab
    assert tab.count("daily_track") == 1  # 覆盖生效,无默认行残留
    assert tab.count("weekly_diagnosis") == 1
