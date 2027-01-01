"""旁路指标的枚举白名单，以及接入之后的判定效果（设计稿 §2.3；I-30）。

枚举越界的产物在接入时整批拒绝（8003）；白名单内的值进入判定器后：
法务 / 主营变更事件一票否决，非标审计意见否决，置信度不足的 LLM 抽取只能转人工。
"""
from __future__ import annotations

import json

import pytest
from conftest import SCREEN_AS_OF, SCREEN_STOCKS, make_strategy_service, run_screen

from yafip.strategy.errors import IngestError
from yafip.strategy.ingest import validate_batch
from yafip.strategy.metrics import ENUM_VALUES
from yafip.strategy.rules import CHANGE_EVENTS, LAW_EVENTS, STANDARD_AUDIT

A = "600519.SH"
TODAY = "2026-12-30"
DOC = {"doc_id": "ann-2026-001", "page": 3, "section": "二", "char_span": [120, 168], "quote": "……被立案调查……"}
LAW_DETAIL = f"event_type=立案调查 IN [{'/'.join(LAW_EVENTS)}]"


def event(text, **fields):
    return {"market": "CN_A", "symbol": A, "metric_key": "event_type", "text_value": text, "as_of_date": SCREEN_AS_OF, **fields}


def audit(text, **fields):
    return {"market": "CN_A", "symbol": A, "metric_key": "audit_opinion", "text_value": text, "as_of_date": SCREEN_AS_OF, **fields}


def hit_of(db, rule_id, symbol=A):
    return db.query_one(
        "SELECT outcome, detail, evidence_ref FROM strategy_rule_hit WHERE symbol=? AND rule_id=? AND scope='universe'",
        (symbol, rule_id),
    )


def final_pool(db):
    return [row["symbol"] for row in db.query(
        "SELECT symbol FROM strategy_pool_snapshot WHERE run_id='run-1' AND layer='L4'")]


# ---------------------------------------------------------------------------
# 白名单本身
# ---------------------------------------------------------------------------
def test_enum_whitelists_match_the_rule_sets():
    assert set(ENUM_VALUES["event_type"]) == set(LAW_EVENTS) | set(CHANGE_EVENTS)
    assert len(ENUM_VALUES["event_type"]) == 9 and not set(LAW_EVENTS) & set(CHANGE_EVENTS)
    assert len(ENUM_VALUES["audit_opinion"]) == 5 and set(STANDARD_AUDIT) <= set(ENUM_VALUES["audit_opinion"])
    assert ENUM_VALUES["audit_opinion"][0] == STANDARD_AUDIT[0]


@pytest.mark.parametrize("text", ENUM_VALUES["audit_opinion"])
def test_every_whitelisted_audit_opinion_is_accepted(text):
    assert validate_batch([audit(text)], max_rows=10, today=TODAY).rows[0]["text_value"] == text


@pytest.mark.parametrize("text", ENUM_VALUES["event_type"])
def test_every_whitelisted_event_type_is_accepted(text):
    assert validate_batch([event(text)], max_rows=10, today=TODAY).rows[0]["text_value"] == text


@pytest.mark.parametrize(
    "row",
    [
        audit("标准无保留意见"), audit("无保留"), audit("standard"), audit("标准无保留（带强调事项段）"), audit(""),
        event("问询函"), event("监管关注"), event("立案"), event(""),
        {"market": "CN_A", "symbol": A, "metric_key": "audit_opinion", "value": 1, "text_value": "标准无保留",
         "as_of_date": SCREEN_AS_OF},
    ],
)
def test_values_outside_the_whitelists_are_rejected(row):
    with pytest.raises(IngestError, match="第 1 行") as caught:
        validate_batch([row], max_rows=10, today=TODAY)
    assert caught.value.code == "8003"


def test_whitespace_around_a_whitelisted_value_is_trimmed():
    rows = validate_batch([audit(" 标准无保留 "), event("\t行政处罚\n")], max_rows=10, today=TODAY).rows
    assert [row["text_value"] for row in rows] == ["标准无保留", "行政处罚"]


# ---------------------------------------------------------------------------
# 接入后的判定效果
# ---------------------------------------------------------------------------
def test_ingested_law_event_vetoes_at_l1_with_traceable_evidence(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([event("立案调查", source="llm", confidence=0.93, doc_ref=dict(DOC))])
    ctx, result = run_screen(service)
    assert result["funnel"][1]["n"] == 4 and A not in final_pool(db)
    hit = hit_of(db, "R-LAW-01")
    assert (hit["outcome"], hit["detail"]) == ("VETO", LAW_DETAIL)
    stored_id = db.scalar("SELECT id FROM strategy_metric WHERE symbol=?", (A,))
    assert json.loads(hit["evidence_ref"]) == {"doc_ref": [
        {"metric_id": stored_id, "text": "立案调查", "as_of_date": SCREEN_AS_OF, "source": "llm",
         "confidence": 0.93, "doc_ref": DOC}
    ]}, "事件是多值指标：证据逐行列出，每条都能回到公告原文坐标"
    # 同一只股票只被事件否决；它没有走到最终池，所以不留下「字段缺失」的待复核
    assert [row["rule_id"] for row in db.query("SELECT rule_id FROM strategy_rule_hit WHERE symbol=? ORDER BY rule_id", (A,))] == [
        "R-LAW-01",
    ]


@pytest.mark.parametrize("text", CHANGE_EVENTS)
def test_ingested_change_event_vetoes_at_l1(tmp_path, text):
    db, service, _ = make_strategy_service(tmp_path / text, SCREEN_STOCKS)
    service.ingest_rows([event(text)])
    ctx, result = run_screen(service)
    assert A not in final_pool(db) and result["funnel"][1]["n"] == 4
    assert hit_of(db, "R-CHG-01")["outcome"] == "VETO" and hit_of(db, "R-CHG-01")["detail"].startswith(f"event_type={text} IN [")


def test_low_confidence_llm_event_only_leads_to_review(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([event("立案调查", source="llm", confidence=0.6, doc_ref=dict(DOC))])
    ctx, result = run_screen(service)
    assert A in final_pool(db), "置信度不足的事件抽取不足以否决"
    hit = hit_of(db, "R-LAW-01")
    assert hit["outcome"] == "REVIEW"
    assert hit["detail"] == f"LLM 置信度 0.6 不足（阈值 0.75），转人工复核：{LAW_DETAIL}"
    assert json.loads(hit["evidence_ref"])["doc_ref"][0]["doc_ref"] == DOC


def test_a_trusted_event_decides_even_when_another_extraction_is_untrusted(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([
        event("行政处罚"),  # external 来源：可信
        event("立案调查", source="llm", confidence=0.5, doc_ref=dict(DOC)),
    ])
    ctx, result = run_screen(service)
    assert A not in final_pool(db), "可信部分命中即否决，不被低置信的另一条拖成转人工"
    assert hit_of(db, "R-LAW-01")["outcome"] == "VETO"


@pytest.mark.parametrize(
    "as_of, within_window",
    [("2023-01-06", False), ("2023-01-07", True)],  # 筛选日前第 731 / 730 天；默认有效期 730 天
)
def test_events_outside_the_validity_window_do_not_count(tmp_path, as_of, within_window):
    db, service, _ = make_strategy_service(tmp_path / as_of, SCREEN_STOCKS)
    service.ingest_rows([event("立案调查", as_of_date=as_of)])
    run_screen(service)
    assert (A in final_pool(db)) is (not within_window)
    assert (hit_of(db, "R-LAW-01") is not None) is within_window
    assert db.scalar("SELECT COUNT(*) FROM strategy_metric WHERE symbol=?", (A,)) == 1, "过期事件留在表里，只是不再构成判定依据"


def test_validity_window_can_be_disabled(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.config.set_many({"strategy.event_valid_days": "0"})
    service.ingest_rows([event("资金占用", as_of_date="2018-06-01")])
    run_screen(service)
    assert A not in final_pool(db) and hit_of(db, "R-LAW-01")["outcome"] == "VETO"


@pytest.mark.parametrize("text", ENUM_VALUES["audit_opinion"])
def test_only_the_standard_unqualified_opinion_passes(tmp_path, text):
    db, service, _ = make_strategy_service(tmp_path / text, SCREEN_STOCKS)
    service.ingest_rows([audit(text)])
    ctx, result = run_screen(service)
    standard = text == STANDARD_AUDIT[0]
    assert (A in final_pool(db)) is standard
    if standard:
        assert hit_of(db, "R-GOV-01") is None, "标准无保留意见不命中治理规则"
    else:
        hit = hit_of(db, "R-GOV-01")
        assert (hit["outcome"], hit["detail"]) == ("VETO", f"audit_opinion={text} NOT_IN [标准无保留]")


def test_missing_audit_opinion_only_leads_to_review(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([{  # 其它指标齐全，只缺审计意见
        "market": "CN_A", "symbol": A, "metric_key": key, "as_of_date": SCREEN_AS_OF, **fields,
    } for key, fields in {
        "deduct_np_5y_min": {"value": 1e8}, "roe_5y_mean": {"value": 0.2}, "ocf_np_ratio_3y": {"value": 1.0},
        "deduct_ratio": {"value": 0.9}, "debt_ratio": {"value": 0.3}, "fcf_div_cover": {"value": 2.0},
        "pledge_ratio": {"value": 0.1}, "goodwill_ratio": {"value": 0.02},
    }.items()])
    ctx, result = run_screen(service)
    assert A in final_pool(db), "旁路没给审计意见是「取不到值」：转人工，不否决（I-30）"
    hit = hit_of(db, "R-GOV-01")
    assert (hit["outcome"], hit["detail"]) == ("REVIEW", "字段缺失：audit_opinion")
    assert result["review_count"] == 10, "贵州茅台只剩这一条待复核；中国平安仍是 9 条字段缺失"
