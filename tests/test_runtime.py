from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from yafip import runtime
from yafip.config import ConfigService
from yafip.core.db import Database, now_iso


def make_root_db(root):
    db = Database(root / "data" / "yafip.db")
    db.init_schema()
    config = ConfigService(db)
    config.seed_defaults()
    return db, config


def test_default_port_is_8203(tmp_path):
    db, config = make_root_db(tmp_path)
    assert config.get("server.port") == "8203"
    assert runtime.resolve_port(tmp_path) == 8203


def test_legacy_port_is_migrated(tmp_path):
    db = Database(tmp_path / "data" / "yafip.db")
    db.init_schema()
    db.execute(
        "INSERT INTO app_config(key, value, updated_at) VALUES('server.port','8765',?)",
        (now_iso(),),
    )
    config = ConfigService(db)
    config.seed_defaults()
    assert config.get("server.port") == "8203"


def test_port_migration_is_one_time(tmp_path):
    db, config = make_root_db(tmp_path)
    config.set_many({"server.port": "8765"})
    config.seed_defaults()
    assert config.get("server.port") == "8765"
    assert "_migration.server_port_8765" not in config.all()


def test_set_many_rejects_invalid_values(tmp_path):
    """值域校验：0 心跳/非法端口/负数并发等必须被拒绝，避免 SSE 死循环与不可用状态。"""
    db, config = make_root_db(tmp_path)
    from yafip.config import ConfigError

    cases = {
        "sse.heartbeat_sec": "0",          # 0 → SSE wait_for 立即超时，CPU 打满
        "sse.heartbeat_sec": "-5",
        "server.port": "abc",
        "server.port": "0",
        "server.port": "70000",
        "fetch.rpm": "0",
        "fetch.meta_rpm": "-3",
        "data.start_date": "2025/01/01",
        "whitelist.threshold_wan": "-1.0",
    }
    for key, value in cases.items():
        with pytest.raises(ConfigError):
            config.set_many({key: value})
        # 失败必须是原子：未落库、缓存未变
        assert config.get(key) != value or config.get(key) is None
    # 已下线配置键（task.max_workers 死配置）写入必须报「已废弃」
    with pytest.raises(ConfigError, match="已废弃"):
        config.set_many({"task.max_workers": "8"})
    config.set_many({"sse.heartbeat_sec": "1", "fetch.rpm": "1"})
    assert config.get_int("sse.heartbeat_sec") == 1


def test_env_port_overrides_config(tmp_path, monkeypatch):
    make_root_db(tmp_path)
    monkeypatch.setenv("YAFIP_PORT", "9123")
    assert runtime.resolve_port(tmp_path) == 9123


def test_load_env_file_and_real_env_wins(tmp_path):
    key = "YAFIP_TEST_FLAG"
    original = os.environ.get(key)
    (tmp_path / ".env").write_text(f"{key}=from_file\n", encoding="utf-8")
    try:
        os.environ.pop(key, None)
        runtime.load_env(tmp_path)
        assert os.environ[key] == "from_file"

        os.environ[key] = "from_env"
        runtime.load_env(tmp_path)
        assert os.environ[key] == "from_env"
    finally:
        if original is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = original


def test_run_info_roundtrip(tmp_path):
    runtime.write_run_info(tmp_path, 8203)
    info = runtime.read_run_info(tmp_path)
    assert info["pid"] == os.getpid()
    assert info["port"] == 8203
    assert info["url"] == "http://127.0.0.1:8203"

    runtime.clear_run_info(tmp_path, os.getpid())
    assert runtime.read_run_info(tmp_path) == {}


def test_resolve_root_prefers_yafip_home(tmp_path, monkeypatch):
    monkeypatch.setenv("YAFIP_HOME", str(tmp_path))
    assert runtime.resolve_root() == tmp_path.resolve()


def test_resolve_root_falls_back_when_no_web_marker(tmp_path, monkeypatch):
    monkeypatch.delenv("YAFIP_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    # 把模块文件伪装到无 web/index.html 的目录，验证最终兜底路径
    fake_file = tmp_path / "nested" / "src" / "yafip" / "runtime.py"
    monkeypatch.setattr(runtime, "__file__", str(fake_file))
    assert runtime.resolve_root() == tmp_path / "nested"


def test_load_env_skips_missing_and_unreadable_file(tmp_path, monkeypatch):
    monkeypatch.setenv("YAFIP_ENV_FILE", str(tmp_path / "missing.env"))
    runtime.load_env(tmp_path)  # 不存在：直接返回

    bad = tmp_path / "bad.env"
    bad.write_text("A=1\n", encoding="utf-8")
    monkeypatch.setenv("YAFIP_ENV_FILE", str(bad))

    def boom(*_args, **_kwargs):
        raise OSError("读取失败")

    monkeypatch.setattr(Path, "read_text", boom)
    runtime.load_env(tmp_path)  # 读失败：静默返回


def test_load_env_parses_export_quotes_and_ignores_invalid_lines(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 注释\n"
        "\n"
        "NO_EQUAL_SIGN\n"
        "export YAFIP_TEST_EXPORT=exported\n"
        'YAFIP_TEST_DOUBLE="双引号"\n'
        "YAFIP_TEST_SINGLE='单引号'\n"
        "BAD-KEY=ignored\n"
        "YAFIP_TEST_SPACED=  spaced  \n",
        encoding="utf-8",
    )
    monkeypatch.setenv("YAFIP_ENV_FILE", str(env_file))
    keys = [
        "YAFIP_TEST_EXPORT", "YAFIP_TEST_DOUBLE", "YAFIP_TEST_SINGLE",
        "YAFIP_TEST_SPACED", "BAD-KEY",
    ]
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    runtime.load_env(tmp_path)
    assert os.environ["YAFIP_TEST_EXPORT"] == "exported"
    assert os.environ["YAFIP_TEST_DOUBLE"] == "双引号"
    assert os.environ["YAFIP_TEST_SINGLE"] == "单引号"
    assert os.environ["YAFIP_TEST_SPACED"] == "spaced"
    assert "BAD-KEY" not in os.environ


def test_read_config_defaults_for_missing_or_broken_db(tmp_path):
    assert runtime.read_config(tmp_path, "server.port", "fallback") == "fallback"

    db_path = tmp_path / "data" / "yafip.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_text("not a sqlite database", encoding="utf-8")
    assert runtime.read_config(tmp_path, "server.port", "fallback") == "fallback"


def test_resolve_port_falls_back_on_invalid_values(tmp_path, monkeypatch):
    monkeypatch.setenv("YAFIP_PORT", "not-a-number")
    assert runtime.resolve_port(tmp_path) == runtime.DEFAULT_PORT

    monkeypatch.delenv("YAFIP_PORT", raising=False)
    db, _config = make_root_db(tmp_path)
    db.execute("UPDATE app_config SET value='bad-port' WHERE key='server.port'")
    db.close_all()
    assert runtime.resolve_port(tmp_path) == runtime.DEFAULT_PORT


def test_migrate_legacy_port_rewrites_old_default_once(tmp_path):
    from yafip.config import DEFAULTS, LEGACY_SERVER_PORT, PORT_MIGRATION_KEY

    db = Database(tmp_path / "data" / "yafip.db")
    db.init_schema()
    db.execute(
        "INSERT INTO app_config(key, value, updated_at) VALUES('server.port', ?, ?)",
        (LEGACY_SERVER_PORT, now_iso()),
    )
    db.close_all()

    runtime.migrate_legacy_port(tmp_path)
    assert runtime.read_config(tmp_path, "server.port") == DEFAULTS["server.port"]
    assert runtime.read_config(tmp_path, PORT_MIGRATION_KEY) == "1"

    # 已打标记后即使端口被改回旧值，也不再迁移
    db = Database(tmp_path / "data" / "yafip.db")
    db.execute("UPDATE app_config SET value=? WHERE key='server.port'", (LEGACY_SERVER_PORT,))
    db.close_all()
    runtime.migrate_legacy_port(tmp_path)
    assert runtime.read_config(tmp_path, "server.port") == LEGACY_SERVER_PORT


def test_migrate_legacy_port_skips_when_db_or_table_missing(tmp_path):
    runtime.migrate_legacy_port(tmp_path)  # 无 db 文件

    db = Database(tmp_path / "data" / "yafip.db")
    db.init_schema()
    db.execute("DROP TABLE app_config")
    db.close_all()
    runtime.migrate_legacy_port(tmp_path)  # sqlite 错误：静默返回


def test_clear_run_info_respects_pid_and_missing_file(tmp_path):
    runtime.write_run_info(tmp_path, 8203)
    runtime.clear_run_info(tmp_path, os.getpid() + 1)
    assert runtime.read_run_info(tmp_path) != {}

    runtime.clear_run_info(tmp_path, os.getpid())
    assert runtime.read_run_info(tmp_path) == {}
    runtime.clear_run_info(tmp_path)  # 文件不存在：不抛


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class _FakeOpener:
    def __init__(self, payload=None, error=None):
        self.payload = payload if payload is not None else {"data": {"status": "ok"}}
        self.error = error
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.error is not None:
            raise self.error
        return _FakeResponse(self.payload)


def test_health_parses_response_and_handles_failures(tmp_path, monkeypatch):
    opener = _FakeOpener()
    monkeypatch.setattr(runtime, "_OPENER", opener)
    assert runtime.health(8203, timeout=0.2) == {"status": "ok"}
    assert "127.0.0.1:8203" in opener.requests[0][0] and opener.requests[0][1] == 0.2

    monkeypatch.setattr(runtime, "_OPENER", _FakeOpener(error=OSError("refused")))
    assert runtime.health(8203) is None

    monkeypatch.setattr(runtime, "_OPENER", _FakeOpener(payload={"data": ["bad"]}))
    assert runtime.health(8203) == {}

    monkeypatch.setattr(runtime, "_OPENER", _FakeOpener(payload=["bad"]))
    assert runtime.health(8203) == {}


def test_request_stop_builds_force_url_and_parses_data(monkeypatch):
    opener = _FakeOpener(payload={"data": {"accepted": True}})
    monkeypatch.setattr(runtime, "_OPENER", opener)
    assert runtime.request_stop(8203) == {"accepted": True}
    assert opener.requests[0][0].full_url == "http://127.0.0.1:8203/api/system/stop"
    assert opener.requests[0][0].get_method() == "POST"

    force_opener = _FakeOpener(payload={"data": {"accepted": False}})
    monkeypatch.setattr(runtime, "_OPENER", force_opener)
    assert runtime.request_stop(8203, force=True) == {"accepted": False}
    assert force_opener.requests[0][0].full_url.endswith("/api/system/stop?force=true")

    monkeypatch.setattr(runtime, "_OPENER", _FakeOpener(payload={"data": "bad"}))
    assert runtime.request_stop(8203) == {}
