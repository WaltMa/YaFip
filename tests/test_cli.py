"""启停工具的行为测试：全部隔离 runtime / 子进程 / 浏览器，不真起服务。"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from yafip import cli


class FakeThread:
    """同步执行 worker，避免测试里起真实守护线程。"""

    def __init__(self, target=None, name=None, daemon=None):
        self.target = target
        self.name = name
        self.daemon = daemon

    def start(self):
        self.target()


class FakePopen:
    def __init__(self, pid=4242, poll_result=None):
        self.pid = pid
        self._poll_result = poll_result
        self.args = None
        self.kwargs = None

    def poll(self):
        return self._poll_result


def _stub_runtime(monkeypatch, *, health=None, port=8203, run_info=None):
    """统一隔离 runtime 依赖，返回调用记录。"""
    calls = {"clear": [], "load_env": [], "migrate": []}
    monkeypatch.setattr(cli.runtime, "migrate_legacy_port", lambda root: calls["migrate"].append(root))
    monkeypatch.setattr(cli.runtime, "resolve_port", lambda root: port)
    if health is None:
        health = lambda p, timeout=None: None
    monkeypatch.setattr(cli.runtime, "health", health)
    monkeypatch.setattr(
        cli.runtime, "read_run_info", lambda root: run_info if run_info is not None else {}
    )
    monkeypatch.setattr(cli.runtime, "clear_run_info", lambda root, pid=None: calls["clear"].append(root))
    return calls


def test_log_writes_console_and_file(tmp_path, capsys):
    cli.log(tmp_path, "启动测试")
    out = capsys.readouterr().out
    assert "[yafip] 启动测试" in out
    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "启动测试" in text
    assert len(text.splitlines()) == 1


def test_log_ignores_write_failure(tmp_path, monkeypatch, capsys):
    def boom(self, *args, **kwargs):
        raise OSError("磁盘不可写")

    monkeypatch.setattr(Path, "open", boom)
    cli.log(tmp_path, "仍应输出到控制台")  # 不抛
    assert "仍应输出到控制台" in capsys.readouterr().out


def test_active_tasks_counts_only_nonterminal():
    assert cli._active_tasks(None) == 0
    assert cli._active_tasks({}) == 0
    assert cli._active_tasks({"tasks": {"SUCCESS": 9, "FAILED": 2}}) == 0
    assert cli._active_tasks(
        {"tasks": {"PENDING": 2, "RUNNING": "3", "STOPPING": 1, "SUCCESS": 9}}
    ) == 6


def test_open_browser_opens_and_swallows_error(monkeypatch):
    opened = []
    monkeypatch.setitem(sys.modules, "webbrowser", SimpleNamespace(open=opened.append))
    cli._open_browser("http://127.0.0.1:8203")
    assert opened == ["http://127.0.0.1:8203"]

    def boom(_url):
        raise RuntimeError("无浏览器")

    monkeypatch.setitem(sys.modules, "webbrowser", SimpleNamespace(open=boom))
    cli._open_browser("http://127.0.0.1:8203")  # 不抛


def test_open_when_ready_opens_browser_when_healthy(monkeypatch):
    _stub_runtime(monkeypatch, health=lambda p, timeout=None: {"status": "ok"})
    opened = []
    monkeypatch.setattr(cli, "_open_browser", opened.append)
    monkeypatch.setattr(cli.threading, "Thread", FakeThread)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    cli._open_when_ready(8203, "http://127.0.0.1:8203", timeout=0.01)
    assert opened == ["http://127.0.0.1:8203"]


def test_open_when_ready_times_out_without_browser(monkeypatch):
    _stub_runtime(monkeypatch)  # health 恒 None
    opened = []
    monkeypatch.setattr(cli, "_open_browser", opened.append)
    monkeypatch.setattr(cli.threading, "Thread", FakeThread)
    ticks = iter([0.0, 0.5, 1.1])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(ticks, 9.0))
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    cli._open_when_ready(8203, "http://127.0.0.1:8203", timeout=1.0)
    assert opened == []


def test_wait_ready_returns_true_on_first_health(monkeypatch):
    calls = []
    _stub_runtime(monkeypatch, health=lambda p, timeout=None: calls.append(timeout) or {"status": "ok"})
    assert cli._wait_ready(8203, None) is True
    assert calls == [1.0]


def test_wait_ready_confirms_health_after_launcher_exits(monkeypatch):
    answers = iter([None, {"status": "ok"}])
    _stub_runtime(monkeypatch, health=lambda p, timeout=None: next(answers))
    process = FakePopen(poll_result=0)
    assert cli._wait_ready(8203, process) is True


def test_wait_ready_times_out(monkeypatch):
    _stub_runtime(monkeypatch)  # health 恒 None
    ticks = iter([0.0, 0.5, 1.1])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(ticks, 9.0))
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    assert cli._wait_ready(8203, None, timeout=1.0) is False


def test_ensure_whitelist_logs_created_and_seeded(tmp_path, monkeypatch):
    import yafip.bootstrap as bootstrap

    results = iter(
        [
            SimpleNamespace(status="created", message="建库完成"),
            SimpleNamespace(status="seeded", message="种子已写入"),
            SimpleNamespace(status="existing", message="已存在"),
        ]
    )
    monkeypatch.setattr(bootstrap, "initialize", lambda root: next(results))
    for expected in ("建库完成", "种子已写入"):
        cli._ensure_whitelist(tmp_path)
    cli._ensure_whitelist(tmp_path)

    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "建库完成" in text and "种子已写入" in text
    assert "已存在" not in text


def test_ensure_whitelist_logs_failure_without_blocking(tmp_path, monkeypatch):
    import yafip.bootstrap as bootstrap

    def boom(_root):
        raise RuntimeError("初始化异常")

    monkeypatch.setattr(bootstrap, "initialize", boom)
    cli._ensure_whitelist(tmp_path)  # 不抛
    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "白名单初始化失败：初始化异常" in text


def test_start_when_already_running(tmp_path, monkeypatch):
    _stub_runtime(monkeypatch, health=lambda p, timeout=None: {"status": "ok"})
    opened = []
    monkeypatch.setattr(cli, "_open_browser", opened.append)

    assert cli.start(tmp_path, no_browser=False) == 0
    assert opened == ["http://127.0.0.1:8203"]
    assert "服务已在运行" in (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")

    opened.clear()
    assert cli.start(tmp_path, no_browser=True) == 0
    assert opened == []


def test_start_foreground_runs_server_main(tmp_path, monkeypatch):
    import yafip.server as server

    calls = _stub_runtime(monkeypatch)
    ensured = []
    opened_when_ready = []
    monkeypatch.setattr(cli, "_ensure_whitelist", lambda root: ensured.append(root))
    monkeypatch.setattr(cli, "_open_when_ready", lambda port, url: opened_when_ready.append((port, url)))
    monkeypatch.setattr(cli, "_open_browser", lambda url: pytest.fail("前台不应直接开浏览器"))
    monkeypatch.setattr(server, "main", lambda: 7)

    assert cli.start(tmp_path, background=False, no_browser=False) == 7
    assert ensured == [tmp_path]
    assert opened_when_ready == [(8203, "http://127.0.0.1:8203")]
    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "前台启动" in text and "服务已停止" in text
    assert calls["migrate"] == [tmp_path]


def test_start_foreground_no_browser_and_default_exit_code(tmp_path, monkeypatch):
    import yafip.server as server

    _stub_runtime(monkeypatch)
    opened_when_ready = []
    monkeypatch.setattr(cli, "_ensure_whitelist", lambda root: None)
    monkeypatch.setattr(cli, "_open_when_ready", lambda port, url: opened_when_ready.append(url))
    monkeypatch.setattr(server, "main", lambda: None)

    assert cli.start(tmp_path, background=False, no_browser=True) == 0
    assert opened_when_ready == []


@pytest.mark.parametrize("os_name", ["nt", "posix"])
def test_start_background_launches_detached_process(tmp_path, monkeypatch, os_name):
    _stub_runtime(monkeypatch)
    monkeypatch.setattr(cli, "_ensure_whitelist", lambda root: None)
    monkeypatch.setattr(cli, "_wait_ready", lambda port, process: True)
    monkeypatch.setattr(cli.runtime, "read_run_info", lambda root: {"pid": 999})
    opened = []
    monkeypatch.setattr(cli, "_open_browser", opened.append)
    process = FakePopen()
    monkeypatch.setattr(
        cli,
        "subprocess",
        SimpleNamespace(
            Popen=lambda args, **kwargs: (setattr(process, "args", args), setattr(process, "kwargs", kwargs), process)[2],
            DEVNULL=subprocess.DEVNULL,
            STDOUT=subprocess.STDOUT,
            DETACHED_PROCESS=getattr(subprocess, "DETACHED_PROCESS", 0),
            CREATE_NEW_PROCESS_GROUP=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        ),
    )
    monkeypatch.setattr(cli, "os", SimpleNamespace(name=os_name, environ=os.environ.copy()))

    assert cli.start(tmp_path, background=True, no_browser=False) == 0
    assert process.args == [sys.executable, "-m", "yafip.server"]
    assert process.kwargs["cwd"] == str(tmp_path)
    assert process.kwargs["env"]["YAFIP_HOME"] == str(tmp_path)
    assert process.kwargs["env"]["PYTHONUNBUFFERED"] == "1"
    if os_name == "nt":
        assert "creationflags" in process.kwargs
    else:
        assert process.kwargs["start_new_session"] is True
    assert opened == ["http://127.0.0.1:8203"]
    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "后台启动完成" in text and "PID 999" in text
    assert (tmp_path / "logs" / "yafip.console.log").exists()


def test_start_background_failure_returns_one(tmp_path, monkeypatch):
    _stub_runtime(monkeypatch)
    monkeypatch.setattr(cli, "_ensure_whitelist", lambda root: None)
    monkeypatch.setattr(cli, "_wait_ready", lambda port, process: False)
    monkeypatch.setattr(cli, "os", SimpleNamespace(name="posix", environ=os.environ.copy()))
    monkeypatch.setattr(
        cli,
        "subprocess",
        SimpleNamespace(
            Popen=lambda args, **kwargs: FakePopen(),
            DEVNULL=subprocess.DEVNULL,
            STDOUT=subprocess.STDOUT,
            DETACHED_PROCESS=0,
            CREATE_NEW_PROCESS_GROUP=0,
        ),
    )

    assert cli.start(tmp_path, background=True, no_browser=True) == 1
    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "后台启动失败" in text


def test_stop_when_not_running_clears_stale_run_info(tmp_path, monkeypatch):
    calls = _stub_runtime(monkeypatch)
    assert cli.stop(tmp_path) == 0
    assert calls["clear"] == [tmp_path]
    assert "服务未运行" in (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")


def test_stop_request_failure_returns_one(tmp_path, monkeypatch):
    _stub_runtime(monkeypatch, health=lambda p, timeout=None: {"tasks": {}})

    def boom(_port, force=False):
        raise RuntimeError("连接被拒绝")

    monkeypatch.setattr(cli.runtime, "request_stop", boom)
    assert cli.stop(tmp_path) == 1
    assert "停止请求失败：连接被拒绝" in (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")


def test_stop_graceful_without_active_tasks(tmp_path, monkeypatch):
    calls = _stub_runtime(monkeypatch)
    answers = iter([{"tasks": {}}, None])
    monkeypatch.setattr(cli.runtime, "health", lambda p, timeout=None: next(answers))
    monkeypatch.setattr(cli.runtime, "request_stop", lambda port, force=False: {"accepted": True})
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    assert cli.stop(tmp_path) == 0
    assert calls["clear"] == [tmp_path]
    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "无运行中任务" in text and "服务已停止" in text


def test_stop_force_reports_active_tasks_and_times_out(tmp_path, monkeypatch):
    _stub_runtime(monkeypatch, health=lambda p, timeout=None: {"tasks": {"RUNNING": 2}})
    monkeypatch.setattr(cli.runtime, "request_stop", lambda port, force=False: {"accepted": False})
    ticks = iter([0.0, 0.0, 31.0, 91.0])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(ticks, 999.0))
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    assert cli.stop(tmp_path, force=True) == 1
    text = (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")
    assert "已请求强制停止（运行中任务 2 个" in text
    assert "停止流程已在执行中" in text
    assert "仍在等待任务完成：2 个运行中" in text
    assert "强制停止等待超时" in text


def test_stop_graceful_reports_waiting_tasks(tmp_path, monkeypatch):
    _stub_runtime(monkeypatch)
    answers = iter([{"tasks": {"RUNNING": 3}}, None])
    monkeypatch.setattr(cli.runtime, "health", lambda p, timeout=None: next(answers))
    monkeypatch.setattr(cli.runtime, "request_stop", lambda port, force=False: {"accepted": True})
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    assert cli.stop(tmp_path) == 0
    assert "等待 3 个任务执行完成后退出" in (tmp_path / "logs" / "start_yafip.log").read_text(encoding="utf-8")


def test_stop_uses_port_from_run_info(tmp_path, monkeypatch):
    calls = _stub_runtime(monkeypatch, run_info={"port": "9999"})
    requested = []
    answers = iter([{"tasks": {}}, None])
    monkeypatch.setattr(cli.runtime, "health", lambda p, timeout=None: next(answers))
    monkeypatch.setattr(
        cli.runtime, "request_stop", lambda port, force=False: requested.append(port) or {"accepted": True}
    )
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    assert cli.stop(tmp_path) == 0
    assert requested == [9999]


def test_restart_stops_then_starts(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "stop", lambda root, force=False: calls.append(("stop", root)) or 0)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        cli,
        "start",
        lambda root, background=False, no_browser=False: calls.append(("start", background, no_browser)) or 7,
    )

    assert cli.restart(tmp_path, background=True, no_browser=True) == 7
    assert calls == [("stop", tmp_path), ("start", True, True)]


def test_restart_aborts_when_stop_fails(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "stop", lambda root, force=False: 3)
    monkeypatch.setattr(cli, "start", lambda *a, **k: calls.append("start"))

    assert cli.restart(tmp_path) == 3
    assert calls == []


def test_build_parser_accepts_all_commands():
    parser = cli.build_parser()
    assert isinstance(parser, argparse.ArgumentParser)

    start = parser.parse_args(["start", "-b", "--no-browser"])
    assert (start.command, start.background, start.no_browser) == ("start", True, True)
    stop = parser.parse_args(["stop", "--force"])
    assert (stop.command, stop.force) == ("stop", True)
    restart = parser.parse_args(["restart", "-b", "--no-browser"])
    assert (restart.command, restart.background, restart.no_browser) == ("restart", True, True)


@pytest.mark.parametrize(
    "argv,expected",
    [
        ([], ("start", False, False)),
        (["-b"], ("start", True, False)),
        (["start", "--background", "--no-browser"], ("start", True, True)),
    ],
)
def test_main_dispatches_start(tmp_path, monkeypatch, argv, expected):
    calls = []
    monkeypatch.setattr(cli.runtime, "resolve_root", lambda: tmp_path)
    monkeypatch.setattr(cli.runtime, "load_env", lambda root: calls.append(("env", root)))
    monkeypatch.setattr(
        cli,
        "start",
        lambda root, background, no_browser: calls.append(("start", root, background, no_browser)) or 0,
    )
    monkeypatch.setattr(cli, "stop", lambda *a, **k: pytest.fail("不应进入 stop"))
    monkeypatch.setattr(cli, "restart", lambda *a, **k: pytest.fail("不应进入 restart"))

    assert cli.main(argv) == 0
    assert calls[0] == ("env", tmp_path)
    assert calls[1] == ("start", tmp_path, *expected[1:])


def test_main_dispatches_stop_and_restart(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli.runtime, "resolve_root", lambda: tmp_path)
    monkeypatch.setattr(cli.runtime, "load_env", lambda root: None)
    monkeypatch.setattr(cli, "stop", lambda root, force: calls.append(("stop", force)) or 1)
    monkeypatch.setattr(
        cli,
        "restart",
        lambda root, background, no_browser: calls.append(("restart", background, no_browser)) or 2,
    )

    assert cli.main(["stop", "--force"]) == 1
    assert cli.main(["restart", "-b", "--no-browser"]) == 2
    assert calls == [("stop", True), ("restart", True, True)]
