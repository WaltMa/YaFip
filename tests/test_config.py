"""ConfigService 读取侧兜底测试（写入侧 I-19 已有校验，此处防绕过 API 的毒值）。"""
from __future__ import annotations

import pytest

from conftest import make_db

from yafip.config import ConfigService


def _poison(db, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO app_config(key, value, updated_at) VALUES(?, ?, '2025-01-01T00:00:00') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def test_getters_fallback_on_poison_values(tmp_path):
    """直改库/旧库残留的 inf/nan 不允许让启动崩溃或节流失效：读取侧回退默认值。"""
    db = make_db(tmp_path)
    config = ConfigService(db)
    _poison(db, "task.max_concurrency", "inf")   # int(float("inf")) → OverflowError
    _poison(db, "task.cpu_ratio", "nan")         # 非有限数
    _poison(db, "task.cpu_budget_ratio", "inf")  # get_float 放行 inf 会让节流失效
    config.reload()

    # 默认值取非默认数字以证明「回退」而非「恰好等于存储值」
    assert config.get_int("task.max_concurrency", 7) == 7
    assert config.get_float("task.cpu_ratio", 0.02) == 0.02
    assert config.get_float("task.cpu_budget_ratio", 0.25) == 0.25
    db.close_all()


def test_getters_normal_values_unaffected(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    config.set_many({"task.max_concurrency": "4", "task.cpu_ratio": "0.3"})
    assert config.get_int("task.max_concurrency", 10) == 4
    assert config.get_float("task.cpu_ratio", 0.10) == pytest.approx(0.3)
    db.close_all()
