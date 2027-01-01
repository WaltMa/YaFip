"""I-29 版本化确定性规则：规则行只插入不更新；改阈值 = 新版本行；命中带 rule_version / scope / as_of_date。"""
from __future__ import annotations

from dataclasses import replace

import pytest
from conftest import SCREEN_PASS_AMOUNT, SCREEN_STOCKS, make_strategy_service, run_screen

from yafip.strategy.errors import RuleError
from yafip.strategy.rules import DEFAULT_RULES, RULE_VERSION

MV_THRESHOLD = "R-SIZE-01"


def by_id(rule_id: str):
    return next(rule for rule in DEFAULT_RULES if rule.rule_id == rule_id)


def test_seeding_is_insert_only_and_idempotent(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    store = service.store
    assert store.seed_rules(DEFAULT_RULES) == len(DEFAULT_RULES)
    assert store.seed_rules(DEFAULT_RULES) == 0, "重复写入不产生新行"
    run_screen(service)  # 运行时的种子同样只插入
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule") == len(DEFAULT_RULES)
    assert store.rule_versions() == [RULE_VERSION] and store.latest_version() == RULE_VERSION


def test_existing_version_rows_are_never_rewritten(tmp_path):
    """同一版本号下改阈值不生效：已生效的规则只能以新版本表达。"""
    db, service, _ = make_strategy_service(tmp_path)
    store = service.store
    store.seed_rules(DEFAULT_RULES)
    assert store.seed_rules([replace(by_id(MV_THRESHOLD), threshold=1.0)]) == 0
    assert db.scalar("SELECT threshold FROM strategy_rule WHERE rule_id=?", (MV_THRESHOLD,)) == 2_000_000.0
    # 把整套默认规则带着"新阈值"再写一遍也不改已有行
    tweaked = tuple(
        replace(rule, threshold=1.0) if rule.rule_id == MV_THRESHOLD else rule for rule in DEFAULT_RULES
    )
    service.store.seed_rules(tweaked)
    run_screen(service)
    assert db.scalar("SELECT threshold FROM strategy_rule WHERE rule_id=?", (MV_THRESHOLD,)) == 2_000_000.0
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule") == len(DEFAULT_RULES)


def test_new_threshold_lives_in_a_new_version_and_old_version_stays_reproducible(tmp_path):
    stocks = [*SCREEN_STOCKS, {"symbol": "600030.SH", "name": "中信证券", "mv": 1_500_000.0, "amount": SCREEN_PASS_AMOUNT}]
    db, service, _ = make_strategy_service(tmp_path, stocks)
    mid = "600030.SH"   # 市值 150 亿：v1（≥200 亿）否决，v2（≥100 亿）通过

    _, v1 = run_screen(service, {"rule_version": 1}, task_id="v1-run")
    assert v1["rule_version"] == 1 and v1["pool_size"] == 2

    version_2 = tuple(
        replace(rule, version=2, threshold=1_000_000.0 if rule.rule_id == MV_THRESHOLD else rule.threshold)
        for rule in DEFAULT_RULES
    )
    assert service.store.seed_rules(version_2) == len(DEFAULT_RULES)
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule") == 2 * len(DEFAULT_RULES)
    thresholds = {row["version"]: row["threshold"] for row in db.query(
        "SELECT version, threshold FROM strategy_rule WHERE rule_id=?", (MV_THRESHOLD,)
    )}
    assert thresholds == {1: 2_000_000.0, 2: 1_000_000.0}
    assert service.store.latest_version() == 2

    _, v2 = run_screen(service, task_id="v2-run")   # 默认取最新版本
    assert v2["rule_version"] == 2 and v2["pool_size"] == 3
    assert "600030.SH" not in {row["symbol"] for row in db.query(
        "SELECT symbol FROM strategy_pool_snapshot WHERE run_id='v1-run' AND layer='L4'"
    )}
    # v1 仍可按库里的 v1 规则行复现
    _, again = run_screen(service, {"rule_version": 1}, task_id="v1-again")
    assert again["rule_version"] == 1 and again["pool_size"] == 2
    # 两个版本同筛选日的命中互不覆盖
    versions = {row["rule_version"] for row in db.query(
        "SELECT DISTINCT rule_version FROM strategy_rule_hit WHERE symbol='600030.SH'"
    )}
    assert versions == {1, 2}


def test_hits_always_carry_version_scope_and_as_of(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    not_null = {row["name"] for row in db.query("PRAGMA table_info(strategy_rule_hit)") if row["notnull"]}
    assert {"rule_id", "rule_version", "scope", "market", "symbol", "as_of_date", "outcome", "run_id", "detected_at"} <= not_null
    run_screen(service)
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule_hit") > 0
    # 每条命中都能对上一条同版本、同 ID 的规则行：留痕可复现
    orphans = db.scalar(
        "SELECT COUNT(*) FROM strategy_rule_hit h WHERE NOT EXISTS ("
        " SELECT 1 FROM strategy_rule r WHERE r.rule_id=h.rule_id AND r.version=h.rule_version)"
    )
    assert orphans == 0
    # 有旁路证据的命中带证据坐标；内置字段与字段缺失的命中没有证据
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule_hit WHERE outcome='VETO' AND scope='portfolio'") == 0


def test_rules_query_is_read_only_and_does_not_seed(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    payload = service.rules()
    assert payload["seeded"] is False and payload["version"] == RULE_VERSION and payload["versions"] == []
    expected = [rule.rule_id for rule in sorted(DEFAULT_RULES, key=lambda r: (r.layer, r.rule_id))]
    assert [item["rule_id"] for item in payload["items"]] == expected
    assert all(item["metric_unit"] for item in payload["items"])
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule") == 0, "只读查询不得写入规则"


def test_rules_query_exposes_enum_values_and_units(tmp_path):
    _, service, _ = make_strategy_service(tmp_path)
    items = {item["rule_id"]: item for item in service.rules()["items"]}
    assert items["R-LAW-01"]["enum_values"][:2] == ["立案调查", "处罚事先告知书"]
    assert items["R-GOV-01"]["enum_values"] == ["标准无保留"]
    assert items["R-SIZE-01"]["enum_values"] == [] and items["R-SIZE-01"]["metric_unit"] == "万元"
    assert items["R-LIQ-01"]["metric_unit"] == "千元" and items["S-VAL-01"]["score_value"] == 1.0
    assert items["R-ST-01"]["enabled"] == 1 and items["R-ST-01"]["version"] == RULE_VERSION


def test_unknown_version_fails_before_persisting(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    with pytest.raises(RuleError, match="不存在"):
        service.create_screen({"rule_version": 7})
    with pytest.raises(RuleError, match="不存在"):
        run_screen(service, {"rule_version": 7})
    for table in ("strategy_rule", "strategy_rule_hit", "strategy_pool_snapshot"):
        assert db.scalar(f"SELECT COUNT(*) FROM {table}") == 0
