from __future__ import annotations

import pytest

from yafip.core.db import Database, SchemaVersionError
from yafip.data.migrations import MIGRATIONS, apply_migrations

# 新库应有的业务表（全模型）
EXPECTED_TABLES = {
    "app_config",
    "audit_log",
    "instrument",
    "instrument_metric",
    "bar_daily",
    "bar_adj_factor",
    "trade_calendar",
    "whitelist_member",
    "sync_state",
    "staging_batch",
    "task",
    "task_log",
    "data_quality_issue",
}
# v11 派生数据层
DERIVED_TABLES = {
    "derived_bar",
    "derived_state",
    "indicator_def",
    "chart_profile",
    "derived_indicator_cache",
    "dataset_def",
}
# v12 研究域：选股策略子系统（非行情表，写入边界见 INVARIANTS I-27）
STRATEGY_TABLES = {
    "strategy_rule",
    "strategy_rule_hit",
    "strategy_pool_snapshot",
    "strategy_position",
    "strategy_metric",
    "strategy_decision",
}
ALL_TABLES = EXPECTED_TABLES | DERIVED_TABLES | STRATEGY_TABLES
SCHEMA_VERSION = 12
# 明确不存在的旧表
ABSENT_TABLES = {
    "stock_basic",
    "stock_daily",
    "stock_adj_factor",
    "fetch_progress",
    "datasource_config",
    "schedule",
}


def _tables(db: Database) -> set[str]:
    return {
        str(r["name"])
        for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")
        if not str(r["name"]).startswith("sqlite_")
    }


def test_init_schema_fresh_db_creates_full_model(tmp_path):
    db = Database(tmp_path / "data" / "yafip.db")
    try:
        first_run = db.init_schema()
        assert first_run is True
        tables = _tables(db)
        assert ALL_TABLES <= tables
        assert not (ABSENT_TABLES & tables)
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        # bar 表索引与质量表自然键
        daily_cols = {row[1] for row in db.query("PRAGMA table_info(bar_daily)")}
        assert {"market", "symbol", "trade_date", "source"} <= daily_cols
        quality_cols = {row[1] for row in db.query("PRAGMA table_info(data_quality_issue)")}
        assert {"market", "symbol"} <= quality_cols
        task_cols = {row[1] for row in db.query("PRAGMA table_info(task)")}
        assert {"task_type", "executor", "market"} <= task_cols
        assert not ({"business", "action"} & task_cols)
        # 研究域表的关键列：SCORE 分值、决策与命中的关联
        rule_cols = {row[1] for row in db.query("PRAGMA table_info(strategy_rule)")}
        assert {"rule_id", "version", "on_missing", "score_value"} <= rule_cols
        decision_cols = {row[1] for row in db.query("PRAGMA table_info(strategy_decision)")}
        assert {"human_decision", "hit_ids"} <= decision_cols
    finally:
        db.close_all()


def test_init_schema_idempotent_on_restart(tmp_path):
    db = Database(tmp_path / "data" / "yafip.db")
    try:
        db.init_schema()
        first_run = db.init_schema()  # 重复启动：幂等，不抛异常
        assert first_run is False
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert ALL_TABLES <= _tables(db)
    finally:
        db.close_all()


def test_v10_db_upgrades_in_place(tmp_path):
    """带数据的 v10 库启动后原地升级到当前版本：新表存在、原数据保留、重复启动幂等。"""
    db = Database(tmp_path / "data" / "yafip.db")
    try:
        db.init_schema()
        db.execute(
            "INSERT INTO whitelist_member(market, symbol, source, computed_at) "
            "VALUES('CN_A', '600519.SH', 'manual', '2026-01-01T00:00:00')"
        )
        # 模拟 v10 库：去掉派生层与研究域表并把版本号回拨到 10
        for table in sorted(DERIVED_TABLES | STRATEGY_TABLES):
            db.execute(f"DROP TABLE {table}")
        db.execute("PRAGMA user_version = 10")
        assert (DERIVED_TABLES | STRATEGY_TABLES).isdisjoint(_tables(db))

        assert db.init_schema() is False
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert ALL_TABLES <= _tables(db)
        assert db.scalar("SELECT COUNT(*) FROM whitelist_member") == 1
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 0
        assert db.scalar("SELECT COUNT(*) FROM strategy_rule") == 0

        assert db.init_schema() is False
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
    finally:
        db.close_all()


def test_v11_db_upgrades_in_place_keeps_derived_data(tmp_path):
    """带数据的 v11 库（派生层已重建）启动后原地升级到 v12：研究域表建好、原数据一行不动。"""
    db = Database(tmp_path / "data" / "yafip.db")
    try:
        db.init_schema()
        db.execute(
            "INSERT INTO bar_daily(market, symbol, trade_date, close, amount) "
            "VALUES('CN_A', '600519.SH', '2026-12-25', 1500.0, 300000.0)"
        )
        db.execute(
            "INSERT INTO derived_state(market, symbol, period, row_count, status) "
            "VALUES('CN_A', '600519.SH', 'D', 5000, 'success')"
        )
        # 模拟 v11 库：去掉研究域表并把版本号回拨到 11
        for table in sorted(STRATEGY_TABLES):
            db.execute(f"DROP TABLE {table}")
        db.execute("PRAGMA user_version = 11")
        assert STRATEGY_TABLES.isdisjoint(_tables(db))

        assert db.init_schema() is False
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert ALL_TABLES <= _tables(db)
        assert db.scalar("SELECT COUNT(*) FROM bar_daily") == 1
        assert db.scalar("SELECT row_count FROM derived_state") == 5000
        for table in STRATEGY_TABLES:
            assert db.scalar(f"SELECT COUNT(*) FROM {table}") == 0
    finally:
        db.close_all()


def test_init_schema_rejects_old_db(tmp_path):
    """旧库（user_version<10 且有业务表）必须明确报错并提示归档。"""
    db = Database(tmp_path / "data" / "yafip.db")
    try:
        with db.tx() as conn:
            conn.execute(
                "CREATE TABLE app_config(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            conn.execute("CREATE TABLE stock_basic(ts_code TEXT PRIMARY KEY, name TEXT)")
            conn.execute("PRAGMA user_version = 8")
        with pytest.raises(SchemaVersionError, match="归档"):
            db.init_schema()
    finally:
        db.close_all()


def test_init_schema_accepts_current_version_db(tmp_path):
    """当前版本的库正常启动（即使文件已存在，不触发守卫）。"""
    db = Database(tmp_path / "data" / "yafip.db")
    try:
        db.init_schema()
        db.init_schema()  # 第二次：user_version 已是当前版本，不触发守卫
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
    finally:
        db.close_all()


def test_apply_migrations_idempotent(tmp_path):
    """真正触发迁移后再验证幂等（此前只跑 current=10，applied==0 是恒真断言）。"""
    db = Database(tmp_path / "data" / "yafip.db")
    try:
        db.init_schema()
        # 模拟版本号落后的异常路径，使 v10 / v11 / v12 迁移真的执行
        db.execute("PRAGMA user_version = 9")
        assert db.scalar("PRAGMA user_version") == 9

        applied = apply_migrations(db, 9)
        assert applied == 3, "版本落后时应应用 v10、v11、v12 三个迁移"
        assert db.scalar("PRAGMA user_version") == 10, "v10 兜底迁移应把版本推进到 10"

        # v11 / v12 是空操作占位，不改版本号（版本号以 schema.sql 为准），可重复应用
        assert apply_migrations(db, 10) == 2
        assert apply_migrations(db, 11) == 1
        assert apply_migrations(db, 12) == 0, "版本已最新时不应重复应用"
        assert db.scalar("PRAGMA user_version") == 10
    finally:
        db.close_all()


def test_migrations_registry_sorted_and_unique(tmp_path):
    assert MIGRATIONS, "迁移注册表不应为空"
    versions = [v for v, _name, _fn in MIGRATIONS]
    assert versions == sorted(versions)
    assert len(versions) == len(set(versions))
    names = [name for _v, name, _fn in MIGRATIONS]
    assert len(names) == len(set(names)), "迁移名称不得重复"
    assert all(callable(fn) for _v, _name, fn in MIGRATIONS)
