"""字段缺失三态（I-30）：取不到值时按 on_missing 处置，不静默、不把候选池压到 0。"""
from __future__ import annotations

from conftest import strategy_view
from yafip.strategy.evaluator import run_funnel
from yafip.strategy.metrics import METRIC_SPECS, MetricValue
from yafip.strategy.rules import DEFAULT_RULES, Rule, evaluate

BYPASS_KEYS = [key for key, spec in METRIC_SPECS.items() if not spec.internal]
# 旁路未接入时会转人工的规则：L1 四条 + L3 五条
MISSING_REVIEW_RULES = (
    "R-QUA-01", "R-GOV-01", "R-GOV-02", "R-GOV-03",
    "R-QUAL-01", "R-QUAL-02", "R-QUAL-03", "R-QUAL-04", "R-DIV-01",
)


def no_bypass_view():
    return strategy_view(**{f"!{key}": 0 for key in BYPASS_KEYS})


def test_on_missing_three_states_decide_outcome():
    """on_missing 只在取不到值时生效：VETO 否决、REVIEW 转人工、SKIP 不命中；与 severity 无关。"""
    for severity in ("VETO", "REVIEW"):
        for on_missing, expected in (("VETO", "VETO"), ("REVIEW", "REVIEW"), ("SKIP", None)):
            rule = Rule("R-T", "L3", severity, "universe", "debt_ratio", ">", 0.6, on_missing=on_missing)
            hit = evaluate(rule, MetricValue("debt_ratio"))
            assert (hit.outcome if hit else None) == expected, (severity, on_missing)


def test_bypass_veto_rules_missing_data_turn_into_review():
    result = run_funnel({"A": no_bypass_view()}, DEFAULT_RULES)
    # 没有任何旁路数据：标的仍走到最终池（内置的 L0–L2 条件都满足）
    assert result.final.survivors == ["A"]
    hits = {hit.rule_id: hit for hit in result.hits}
    assert set(hits) == set(MISSING_REVIEW_RULES)
    for rule_id in MISSING_REVIEW_RULES:
        assert hits[rule_id].outcome == "REVIEW", f"{rule_id} 不得因缺数据而否决"
        assert hits[rule_id].detail.startswith("字段缺失：")
        assert hits[rule_id].evidence_ref is None
    assert len(result.final.rows["A"].reasons) == len(MISSING_REVIEW_RULES)


def test_event_and_score_metrics_skip_when_absent():
    """事件与估值缺失即跳过：不否决、不转人工、不加分。"""
    result = run_funnel({"A": no_bypass_view()}, DEFAULT_RULES)
    assert {hit.rule_id for hit in result.hits} == set(MISSING_REVIEW_RULES)
    assert result.final.rows["A"].score == 0.0
    assert not any("R-LAW-01" in reason or "S-VAL" in reason for reason in result.final.rows["A"].reasons)


def test_no_bypass_data_does_not_empty_the_pool():
    views = {f"S{i:02d}": no_bypass_view() for i in range(30)}
    result = run_funnel(views, DEFAULT_RULES)
    assert result.final.survivors == sorted(views)
    assert all(hit.outcome == "REVIEW" for hit in result.hits)


def test_internal_fields_missing_is_veto():
    """内置字段是硬条件：取不到值一律否决（保守不通过）。"""
    for key, rule_id in (
        ("is_st", "R-ST-01"), ("list_years", "R-LIST-01"),
        ("total_mv", "R-SIZE-01"), ("avg_amount_20d", "R-LIQ-01"),
    ):
        result = run_funnel({"A": strategy_view(**{f"!{key}": 0})}, DEFAULT_RULES)
        assert result.final.survivors == [], key
        hit = next(h for h in result.hits if h.rule_id == rule_id)
        assert hit.outcome == "VETO" and hit.detail == f"字段缺失：{key}"


def test_missing_reason_is_kept_in_detail():
    value = MetricValue("avg_amount_20d", missing_reason="无日 K 数据")
    hit = evaluate(next(r for r in DEFAULT_RULES if r.rule_id == "R-LIQ-01"), value)
    assert hit.outcome == "VETO" and hit.detail == "字段缺失：avg_amount_20d（无日 K 数据）"
