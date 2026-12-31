"""指标键字典（metrics.py）：规则引用的键全部注册、缺失处置分布、枚举白名单与单位口径。"""
from __future__ import annotations

from yafip.strategy.metrics import CALC_VERSIONS, ENUM_VALUES, METRIC_SPECS, MULTI_KEYS, MetricValue, source_rank
from yafip.strategy.rules import (
    AMOUNT_THRESHOLD_QIAN,
    CHANGE_EVENTS,
    DEFAULT_RULES,
    LAW_EVENTS,
    STANDARD_AUDIT,
    MV_THRESHOLD_WAN,
)


def test_every_rule_metric_key_is_registered():
    referenced = {rule.metric_key for rule in DEFAULT_RULES}
    assert referenced <= set(METRIC_SPECS)
    # 规则集用到的内置字段与旁路字段（旁路未接入时全部转人工或跳过）
    assert {key for key in referenced if METRIC_SPECS[key].internal} == {
        "is_st", "list_years", "total_mv", "avg_amount_20d",
    }
    assert {key for key in referenced if not METRIC_SPECS[key].internal} == {
        "deduct_np_5y_min", "roe_5y_mean", "ocf_np_ratio_3y", "deduct_ratio", "debt_ratio",
        "fcf_div_cover", "pledge_ratio", "goodwill_ratio", "audit_opinion", "event_type", "pe_pct_5y",
    }


def test_on_missing_defaults_follow_i30():
    """I-30：内置字段默认 VETO、旁路财务/治理字段 REVIEW、事件与评分类 SKIP。"""
    for key, spec in METRIC_SPECS.items():
        if not spec.internal:
            assert spec.on_missing_default in ("REVIEW", "SKIP"), f"{key} 是旁路字段，不得默认否决"
    assert METRIC_SPECS["in_whitelist"].on_missing_default == "SKIP"
    for key in ("weight", "position_layer"):
        assert METRIC_SPECS[key].on_missing_default == "SKIP"
    for key in ("is_st", "list_years", "total_mv", "avg_amount_20d"):
        assert METRIC_SPECS[key].on_missing_default == "VETO"
    assert METRIC_SPECS["event_type"].on_missing_default == "SKIP"
    assert METRIC_SPECS["pe_pct_5y"].on_missing_default == "SKIP"


def test_rule_on_missing_matches_spec_defaults():
    """验收判据：旁路缺失字段的 on_missing 分布与 METRIC_SPECS 一致（默认规则不覆盖字典默认值）。"""
    for rule in DEFAULT_RULES:
        assert rule.on_missing == METRIC_SPECS[rule.metric_key].on_missing_default, rule.rule_id


def test_enum_whitelists_cover_rule_values():
    assert set(LAW_EVENTS) | set(CHANGE_EVENTS) == set(ENUM_VALUES["event_type"])
    assert not set(LAW_EVENTS) & set(CHANGE_EVENTS)
    assert set(STANDARD_AUDIT) < set(ENUM_VALUES["audit_opinion"])
    assert "标准无保留" in ENUM_VALUES["audit_opinion"]
    for rule in DEFAULT_RULES:
        if rule.enum_values:
            assert set(rule.enum_values) <= set(ENUM_VALUES[rule.metric_key]), rule.rule_id


def test_units_and_thresholds_match_storage_units():
    assert METRIC_SPECS["total_mv"].unit == "万元"
    assert METRIC_SPECS["avg_amount_20d"].unit == "千元"
    assert MV_THRESHOLD_WAN == 2_000_000 and AMOUNT_THRESHOLD_QIAN == 300_000
    assert METRIC_SPECS["avg_amount_20d"].period_default == "20D"
    assert METRIC_SPECS["roe_5y_mean"].period_default == "5Y"
    assert METRIC_SPECS["ocf_np_ratio_3y"].period_default == "3Y"


def test_calc_version_is_declared_for_percentile_metric():
    assert METRIC_SPECS["pe_pct_5y"].calc_version_required
    assert CALC_VERSIONS["pe_pct_5y"] == "pct-v1"
    assert [key for key, spec in METRIC_SPECS.items() if spec.calc_version_required] == ["pe_pct_5y"]


def test_event_type_is_the_only_multi_valued_metric():
    assert MULTI_KEYS == {"event_type"}
    assert METRIC_SPECS["event_type"].free_period and METRIC_SPECS["event_type"].multi


def test_source_priority_prefers_tushare_over_external_over_llm():
    assert source_rank("tushare") > source_rank("external") > source_rank("llm") > source_rank("unknown") == 0


def test_metric_value_missing_semantics():
    assert MetricValue("total_mv").missing
    assert MetricValue("audit_opinion", text="  ").missing
    assert not MetricValue("total_mv", value=0.0).missing, "0 是有效值，不是缺失"
    assert not MetricValue("deduct_np_5y_min", value=-3.0).missing
    # 事件：没有行 = 没有事件，不是缺数据
    assert not MetricValue("event_type").missing


def test_evidence_json_combines_metric_id_and_doc_ref():
    assert MetricValue("is_st", value=0.0).evidence is None
    assert MetricValue("roe_5y_mean", value=0.2, metric_id=7).evidence == '{"metric_id": 7}'
    value = MetricValue("audit_opinion", text="保留意见", metric_id=7, doc_ref='{"page": 3, "quote": "保留意见"}')
    assert value.evidence == '{"metric_id": 7, "doc_ref": {"page": 3, "quote": "保留意见"}}'
    # doc_ref 不是合法 JSON 时原样保留，不丢证据
    assert MetricValue("audit_opinion", text="x", doc_ref="page 3").evidence == '{"doc_ref": "page 3"}'
