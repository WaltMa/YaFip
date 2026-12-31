"""I-27 研究域写入边界：strategy_* 只经 strategy/repository.py 写；研究域不写回原始层、派生层与白名单。"""
from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import SCREEN_STOCKS, make_strategy_service, run_screen, seed_screen_data

from yafip.strategy.errors import StrategyError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "yafip"
STRATEGY_DIR = SRC / "strategy"
STRATEGY_REPO = STRATEGY_DIR / "repository.py"

RAW_TABLES = ("instrument", "instrument_metric", "bar_daily", "bar_adj_factor", "whitelist_member")
DERIVED_TABLES = ("derived_bar", "derived_state")
# 「写入了哪张表」：INSERT INTO / UPDATE / DELETE FROM 后面紧跟的表名。
# upsert 的「DO UPDATE SET …」不是更新某张表（它是 INSERT 的一部分），用否定前瞻排除。
WRITE_RE = re.compile(
    r"\b(INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE(?:\s+OR\s+\w+\s+)?\s+(?!SET\b)|DELETE\s+FROM)\s+([a-z_]+)",
    re.IGNORECASE,
)


def writes(path: Path) -> list[tuple[str, str]]:
    text = path.read_text(encoding="utf-8")
    return [(match.group(1).split()[0].upper(), match.group(2).lower()) for match in WRITE_RE.finditer(text)]


def strategy_tables(tables) -> set[str]:
    return {table for table in tables if table.startswith("strategy_")}


def test_strategy_tables_are_written_only_in_repository():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if path == STRATEGY_REPO:
            continue
        tables = strategy_tables({table for _, table in writes(path)})
        if tables:
            offenders.append(f"{path.relative_to(ROOT)}：{'、'.join(sorted(tables))}")
    assert not offenders, "strategy_* 表只能由 strategy/repository.py 写入：\n" + "\n".join(offenders)


def test_repository_writes_strategy_tables_only():
    """仓储里出现的写入语句只针对 strategy_*：没有原始层、派生层、白名单，也不直接写水位表。"""
    tables = {table for _, table in writes(STRATEGY_REPO)}
    assert tables == {
        "strategy_rule", "strategy_rule_hit", "strategy_pool_snapshot", "strategy_metric",
        "strategy_position", "strategy_decision",
    }, tables
    assert not tables & set(RAW_TABLES + DERIVED_TABLES + ("sync_state", "app_config", "task", "audit_log"))


def test_strategy_package_never_writes_raw_derived_or_whitelist_tables():
    offenders = []
    for path in sorted(STRATEGY_DIR.glob("*.py")):
        hit = {table for _, table in writes(path)} & set(RAW_TABLES + DERIVED_TABLES)
        if hit:
            offenders.append(f"{path.name}：{'、'.join(sorted(hit))}")
    assert not offenders, "研究域不得写回原始层 / 派生层 / 白名单：\n" + "\n".join(offenders)


def test_rule_rows_are_never_updated_or_deleted_anywhere():
    pattern = re.compile(r"(UPDATE\s+strategy_rule\b(?!_)|DELETE\s+FROM\s+strategy_rule\b(?!_))", re.IGNORECASE)
    offenders = [
        str(path.relative_to(ROOT))
        for path in sorted(SRC.rglob("*.py"))
        if pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"已生效的规则行不得原地修改或删除（I-29）：{offenders}"


def test_decision_rows_are_never_updated_or_deleted_anywhere():
    """人工决策是留痕：只追加，任何地方都不得原地修改或删除。"""
    pattern = re.compile(r"(UPDATE\s+strategy_decision\b|DELETE\s+FROM\s+strategy_decision\b)", re.IGNORECASE)
    offenders = [
        str(path.relative_to(ROOT))
        for path in sorted(SRC.rglob("*.py"))
        if pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"决策留痕只追加，不得修改或删除：{offenders}"


def fingerprint(db):
    """原始层、派生层、白名单与抓取水位的只读指纹：筛选前后必须逐项相等。"""
    return {
        table: [tuple(row) for row in db.query(f"SELECT * FROM {table} ORDER BY 1, 2, 3")]
        for table in RAW_TABLES
    } | {
        "derived": [tuple(row) for row in db.query("SELECT * FROM derived_state")],
        "bars_watermark": db.scalar("SELECT last_success_at FROM sync_state WHERE dataset='bars'"),
        "derived_rows": db.scalar("SELECT COUNT(*) FROM derived_bar"),
    }


def test_screen_leaves_raw_derived_and_whitelist_tables_untouched(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    before = fingerprint(db)
    assert before["whitelist_member"], "夹具应至少有一只白名单成员"
    run_screen(service)
    run_screen(service, task_id="run-2")
    assert fingerprint(db) == before
    # 只有研究域的规则 / 命中 / 快照三张表被写入；水位表与审计日志各留痕
    counts = {
        table: db.scalar(f"SELECT COUNT(*) FROM {table}")
        for table in ("strategy_rule", "strategy_rule_hit", "strategy_pool_snapshot",
                      "strategy_metric", "strategy_position", "strategy_decision")
    }
    assert counts == {
        "strategy_rule": 17, "strategy_rule_hit": 23, "strategy_pool_snapshot": 36,
        "strategy_metric": 0, "strategy_position": 0, "strategy_decision": 0,
    }
    assert db.scalar("SELECT COUNT(*) FROM sync_state WHERE dataset='STRATEGY'") == 1
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='strategy.screen'") == 2


def test_all_persistence_happens_inside_one_transaction_under_commit_lock(tmp_path, monkeypatch):
    """命中替换、快照、水位三者在同一事务内，且全程持有提交单写队列（与派生层重建不撞锁）。"""
    db, service, _ = make_strategy_service(tmp_path)
    calls: list[tuple[str, bool, bool]] = []
    lock_held = {"value": False}

    @contextmanager
    def fake_lock():
        lock_held["value"] = True
        try:
            yield
        finally:
            lock_held["value"] = False

    monkeypatch.setattr("yafip.strategy.service.commit_lock", fake_lock)
    store = service.store
    original = {
        "replace_hits": store.replace_hits,
        "save_pool": store.save_pool,
        "seed_rules": store.seed_rules,
    }

    def wrap(name, fn):
        def inner(*args, **kwargs):
            in_tx = db.connect().in_transaction
            calls.append((name, in_tx, lock_held["value"]))
            return fn(*args, **kwargs)
        return inner

    for name, fn in original.items():
        monkeypatch.setattr(store, name, wrap(name, fn))
    original_set = service.repo.set_sync_state

    def set_state(*args, **kwargs):
        calls.append(("set_sync_state", db.connect().in_transaction, lock_held["value"]))
        return original_set(*args, **kwargs)
    monkeypatch.setattr(service.repo, "set_sync_state", set_state)

    run_screen(service)
    assert [name for name, _, _ in calls] == ["seed_rules", "replace_hits", "replace_hits", "save_pool", "set_sync_state"]
    assert all(in_tx and locked for _, in_tx, locked in calls), calls
    assert not db.connect().in_transaction, "落库后事务已提交"


def test_failed_run_writes_nothing_to_any_table(tmp_path):
    """构建指标视图阶段失败（成交额单位不符）：任何研究域表都不得留下半截结果。"""
    db, service, _ = make_strategy_service(tmp_path, seed=False)
    seed_screen_data(db, SCREEN_STOCKS, amount_unit="元")
    before = {row["name"] for row in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    with pytest.raises(StrategyError, match="成交额单位"):
        run_screen(service)
    for table in ("strategy_rule", "strategy_rule_hit", "strategy_pool_snapshot"):
        assert db.scalar(f"SELECT COUNT(*) FROM {table}") == 0
    assert {row["name"] for row in db.query("SELECT name FROM sqlite_master WHERE type='table'")} == before
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action LIKE 'strategy.%'") == 0
