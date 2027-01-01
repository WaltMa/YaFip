"""I-31 池与白名单隔离：候选池只存 strategy_pool_snapshot，任何路径不得写 whitelist_member；
白名单仅作参考列 in_whitelist，不参与准入判定。"""
from __future__ import annotations

import re
from pathlib import Path

from conftest import (
    SCREEN_PASS_AMOUNT,
    SCREEN_PASS_MV,
    SCREEN_STOCK_A,
    SCREEN_STOCK_G,
    make_strategy_service,
    run_screen,
)

STRATEGY_DIR = Path(__file__).resolve().parents[1] / "src" / "yafip" / "strategy"


def test_strategy_package_never_writes_whitelist():
    pattern = re.compile(r"(INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE(?:\s+OR\s+\w+\s+)?|DELETE\s+FROM)\s+whitelist_member", re.IGNORECASE)
    offenders = [path.name for path in sorted(STRATEGY_DIR.glob("*.py")) if pattern.search(path.read_text(encoding="utf-8"))]
    assert not offenders, f"研究域不得写白名单：{offenders}"


def whitelist_rows(db):
    return [tuple(row) for row in db.query("SELECT * FROM whitelist_member ORDER BY symbol")]


def test_screen_keeps_whitelist_untouched_and_stores_pool_in_snapshot(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    before = whitelist_rows(db)
    _, result = run_screen(service)
    assert whitelist_rows(db) == before, "候选池不得写进白名单"
    assert result["pool_size"] == 2
    pool = {row["symbol"]: row for row in db.query(
        "SELECT symbol, reason, score FROM strategy_pool_snapshot WHERE run_id='run-1' AND layer='L4'"
    )}
    assert set(pool) == {SCREEN_STOCK_A, SCREEN_STOCK_G}
    assert SCREEN_STOCK_G not in {row[1] for row in before}, "G 不在白名单，但凭市值与成交额进入候选池"


def test_pool_api_marks_whitelist_membership_as_reference_only(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    run_screen(service)
    run, items, total = service.pool(layer="L4")
    assert run["run_id"] == "run-1" and total == 2
    flags = {item["symbol"]: item["in_whitelist"] for item in items}
    assert flags == {SCREEN_STOCK_A: 1, SCREEN_STOCK_G: 0}
    assert [item["symbol"] for item in items] == [SCREEN_STOCK_A, SCREEN_STOCK_G]  # 同为 0 分，按代码升序
    # 诊断只给数字，不提供补写入口：调用后白名单不变
    before = whitelist_rows(db)
    diagnostics = service.summary()["diagnostics"]
    assert diagnostics["large_cap_total"] == 6 and diagnostics["large_cap_in_whitelist"] == 1
    assert whitelist_rows(db) == before


def test_whitelist_membership_does_not_affect_admission(tmp_path):
    """同样的股票，全在白名单 / 全不在白名单 / 白名单里有不相关标的，漏斗结果完全一致。"""
    funnels = []
    for variant in ("none", "all", "unrelated"):
        stocks = [
            {"symbol": "600519.SH", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT},
            {"symbol": "601318.SH", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT},
        ]
        if variant == "all":
            for stock in stocks:
                stock["whitelist"] = True
        elif variant == "unrelated":
            stocks[1]["whitelist"] = True
        db, service, _ = make_strategy_service(tmp_path / variant, stocks)
        funnels.append((run_screen(service)[1]["funnel"], sorted(
            row["symbol"] for row in db.query("SELECT symbol FROM strategy_pool_snapshot WHERE layer='L4'")
        )))
    assert funnels[0] == funnels[1] == funnels[2]
    assert funnels[0][1] == ["600519.SH", "601318.SH"]


def test_no_endpoint_or_service_method_touches_whitelist_service(tmp_path):
    """StrategyService 不持有 WhitelistService：结构上就没有改白名单的途径。"""
    import inspect

    from yafip.strategy.service import StrategyService

    signature = inspect.signature(StrategyService.__init__)
    assert "whitelist" not in signature.parameters
    source = inspect.getsource(StrategyService)
    for forbidden in ("upsert_member", "delete_member", "add_member", "import_etf", "whitelist.update"):
        assert forbidden not in source, forbidden
