"""I-30：旁路数据未接入时不得把候选池压到 0，也不得因「缺数据」否决；旁路数据到位后按实际值判定。"""
from __future__ import annotations

import json

from conftest import SCREEN_AS_OF, SCREEN_STOCK_A, SCREEN_STOCK_G, make_strategy_service, run_screen
from yafip.core.db import now_iso

PASSING = {
    "deduct_np_5y_min": 1e8, "roe_5y_mean": 0.20, "ocf_np_ratio_3y": 1.10, "deduct_ratio": 0.90,
    "debt_ratio": 0.40, "fcf_div_cover": 2.0, "pledge_ratio": 0.05, "goodwill_ratio": 0.02, "pe_pct_5y": 0.30,
}
PERIODS = {"deduct_np_5y_min": "5Y", "roe_5y_mean": "5Y", "ocf_np_ratio_3y": "3Y", "deduct_ratio": "3Y",
           "fcf_div_cover": "3Y", "pe_pct_5y": "5Y"}


def add_metric(db, symbol, key, *, value=None, text=None, period=None, as_of=SCREEN_AS_OF, source="external", **extra):
    """直接写一行旁路指标（仅测试用；生产只经 strategy.ingest / POST metrics/ingest）。"""
    db.execute(
        "INSERT INTO strategy_metric(market, symbol, metric_key, period, value, text_value, as_of_date, source, "
        "doc_ref, confidence, calc_version, created_at) VALUES('CN_A', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            symbol, key, PERIODS.get(key, "") if period is None else period, value, text, as_of, source,
            extra.get("doc_ref"), extra.get("confidence"),
            extra.get("calc_version", "pct-v1" if key == "pe_pct_5y" else "") or "",
            now_iso(),
        ),
    )
    return db.scalar("SELECT MAX(id) FROM strategy_metric")


def hits_of(db, symbol):
    return {row["rule_id"]: dict(row) for row in db.query(
        "SELECT rule_id, outcome, detail, evidence_ref FROM strategy_rule_hit WHERE symbol=? AND scope='universe'", (symbol,)
    )}


def test_empty_bypass_table_does_not_empty_the_pool(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    _, result = run_screen(service)
    assert db.scalar("SELECT COUNT(*) FROM strategy_metric") == 0
    assert result["pool_size"] == 2, "旁路一条数据都没有，候选池也不能是 0"
    outcomes = {row["outcome"] for row in db.query(
        "SELECT DISTINCT outcome FROM strategy_rule_hit WHERE rule_id IN "
        "('R-QUA-01','R-GOV-01','R-GOV-02','R-GOV-03','R-QUAL-01','R-QUAL-02','R-QUAL-03','R-QUAL-04','R-DIV-01')"
    )}
    assert outcomes == {"REVIEW"}, "缺旁路数据只能转人工，不得否决"
    # 被后续层否决的标的（000002 市值不足）不留待复核项
    small = hits_of(db, "000002.SZ")
    assert set(small) == {"R-SIZE-01"} and small["R-SIZE-01"]["outcome"] == "VETO"
    for symbol in (SCREEN_STOCK_A, SCREEN_STOCK_G):
        assert len(hits_of(db, symbol)) == 9, symbol
        assert all(row["outcome"] == "REVIEW" for row in hits_of(db, symbol).values())


def test_partial_bypass_data_is_judged_by_value(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    metric_id = add_metric(db, SCREEN_STOCK_A, "roe_5y_mean", value=0.05)
    _, result = run_screen(service)
    assert result["pool_size"] == 1
    roe = hits_of(db, SCREEN_STOCK_A)["R-QUAL-01"]
    assert roe["outcome"] == "VETO" and roe["detail"] == "roe_5y_mean=0.05 <= 0.12"
    assert json.loads(roe["evidence_ref"]) == {"metric_id": metric_id}, "旁路命中带可回溯的证据坐标"
    # A 没走到最终池：它的字段缺失类待复核项不再留痕
    assert {row["rule_id"] for row in db.query(
        "SELECT rule_id FROM strategy_rule_hit WHERE symbol=? AND outcome='REVIEW'", (SCREEN_STOCK_A,)
    )} == set()
    assert len(hits_of(db, SCREEN_STOCK_G)) == 9


def test_full_bypass_data_leaves_no_missing_review(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    for key, value in PASSING.items():
        add_metric(db, SCREEN_STOCK_A, key, value=value)
    add_metric(db, SCREEN_STOCK_A, "audit_opinion", text="标准无保留")
    _, result = run_screen(service)
    assert result["pool_size"] == 2 and result["review_symbols"] == 1
    assert hits_of(db, SCREEN_STOCK_A) == {}, "旁路齐全且达标的标的没有任何命中"
    assert len(hits_of(db, SCREEN_STOCK_G)) == 9
    # 估值分位只加分：A 得 2 分，G 得 0 分，池大小不变
    scores = {row["symbol"]: row["score"] for row in db.query(
        "SELECT symbol, score FROM strategy_pool_snapshot WHERE layer='L4'"
    )}
    assert scores == {SCREEN_STOCK_A: 2.0, SCREEN_STOCK_G: 0.0}


def test_hard_veto_rules_fire_once_bypass_data_arrives(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    add_metric(db, SCREEN_STOCK_A, "audit_opinion", text="保留意见")
    add_metric(db, SCREEN_STOCK_G, "pledge_ratio", value=0.45)
    _, result = run_screen(service)
    assert result["pool_size"] == 0, "数据到位后按实际值否决——这时池子小是对的"
    assert hits_of(db, SCREEN_STOCK_A)["R-GOV-01"]["detail"] == "audit_opinion=保留意见 NOT_IN [标准无保留]"
    assert hits_of(db, SCREEN_STOCK_G)["R-GOV-02"]["outcome"] == "VETO"


def test_stale_missing_review_disappears_when_data_arrives(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    run_screen(service, task_id="before")
    assert len(hits_of(db, SCREEN_STOCK_A)) == 9
    for key, value in PASSING.items():
        add_metric(db, SCREEN_STOCK_A, key, value=value)
    add_metric(db, SCREEN_STOCK_A, "audit_opinion", text="标准无保留")
    run_screen(service, task_id="after")
    assert hits_of(db, SCREEN_STOCK_A) == {}, "数据接入后同一筛选日重跑：字段缺失类待复核项应消失"
