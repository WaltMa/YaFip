"""规则契约与判定器（rules.py）：校验判据、受限算子、字段缺失三态、LLM 降级、无动态求值。"""
from __future__ import annotations

import math
import re
from dataclasses import replace
from pathlib import Path

import pytest

from yafip.strategy import rules as R
from yafip.strategy.errors import RuleError
from yafip.strategy.metrics import MetricValue
from yafip.strategy.rules import DEFAULT_RULES, Rule, evaluate, group_rules, rule_from_row, rule_row, validate_rules

STRATEGY_DIR = Path(__file__).resolve().parents[1] / "src" / "yafip" / "strategy"


def by_id(rule_id: str) -> Rule:
    return next(rule for rule in DEFAULT_RULES if rule.rule_id == rule_id)


def num(key: str, value, **extra) -> MetricValue:
    return MetricValue(key, value=value, **extra)


def txt(key: str, text, **extra) -> MetricValue:
    return MetricValue(key, text=text, **extra)


# ---------------------------------------------------------------------------
# 规则集与校验
# ---------------------------------------------------------------------------
def test_default_rules_are_valid_and_complete():
    validate_rules(DEFAULT_RULES)  # 不合法会抛 RuleError
    assert len(DEFAULT_RULES) == 17
    by_layer: dict[str, list[Rule]] = {layer: [] for layer in R.LAYERS}
    for rule in DEFAULT_RULES:
        by_layer[rule.layer].append(rule)
    assert {layer: len(items) for layer, items in by_layer.items()} == {"L1": 8, "L2": 2, "L3": 5, "L4": 2}
    # 硬排雷层只否决；L3 有 4 条否决 + 1 条转人工；L4 全是评分
    assert {rule.severity for rule in by_layer["L1"] + by_layer["L2"]} == {"VETO"}
    assert sorted(rule.severity for rule in by_layer["L3"]) == ["REVIEW", "VETO", "VETO", "VETO", "VETO"]
    assert {rule.severity for rule in by_layer["L4"]} == {"SCORE"}
    assert all(rule.version == R.RULE_VERSION and rule.enabled for rule in DEFAULT_RULES)
    assert all(rule.severity in ("VETO", "REVIEW") for rule in DEFAULT_RULES if rule.rule_id.startswith("R-"))
    assert all(rule.rule_id.startswith("S-") for rule in DEFAULT_RULES if rule.severity == "SCORE")


def test_threshold_units_match_storage_units():
    """阈值单位与原始层一致：市值万元、成交额千元（写错单位会让漏斗整体失真）。"""
    assert by_id("R-SIZE-01").threshold == 2_000_000 == 200 * 10_000
    assert by_id("R-LIQ-01").threshold == 300_000 == 3 * 100_000
    assert by_id("R-LIST-01").threshold == 5.0
    assert by_id("R-GOV-02").threshold == 0.30 and by_id("R-GOV-03").threshold == 0.10
    assert by_id("R-DIV-01").threshold == 1.5


@pytest.mark.parametrize(
    "field, value, fragment",
    [
        ("layer", "L9", "layer"),
        ("severity", "BLOCK", "severity"),
        ("scope", "world", "scope"),
        ("op", "LIKE", "op"),
        ("on_missing", "IGNORE", "on_missing"),
        ("effective_from", "2026/12/28", "effective_from"),
        ("version", 0, "version"),
        ("metric_key", "close_price", "未在指标键字典注册"),
    ],
)
def test_validate_rejects_out_of_range_fields(field, value, fragment):
    with pytest.raises(RuleError, match=fragment):
        validate_rules([replace(by_id("R-ST-01"), **{field: value})])


def test_validate_rejects_duplicate_and_empty_ids():
    with pytest.raises(RuleError, match="重复"):
        validate_rules([by_id("R-ST-01"), by_id("R-ST-01")])
    with pytest.raises(RuleError, match="不能为空"):
        validate_rules([replace(by_id("R-ST-01"), rule_id=" ")])


@pytest.mark.parametrize("threshold", [None, math.nan, math.inf, "5", True])
def test_numeric_rule_requires_finite_threshold(threshold):
    with pytest.raises(RuleError, match="threshold"):
        validate_rules([replace(by_id("R-LIST-01"), threshold=threshold)])


def test_enum_rules_need_whitelisted_values():
    with pytest.raises(RuleError, match="enum_values"):
        validate_rules([replace(by_id("R-LAW-01"), enum_values=())])
    with pytest.raises(RuleError, match="超出"):
        validate_rules([replace(by_id("R-LAW-01"), enum_values=("立案调查", "董事长离职"))])
    with pytest.raises(RuleError, match="只能用于枚举或文本型"):
        validate_rules([replace(by_id("R-ST-01"), op="IN", threshold=None, enum_values=("x",))])
    with pytest.raises(RuleError, match="数值型指标"):
        validate_rules([replace(by_id("R-GOV-01"), op=">", threshold=1.0, enum_values=())])
    with pytest.raises(RuleError, match="MISSING 不带"):
        validate_rules([replace(by_id("R-GOV-01"), op="MISSING", threshold=1.0)])


def test_score_rules_only_outside_hard_layers_and_with_positive_score():
    with pytest.raises(RuleError, match="硬排雷层"):
        validate_rules([replace(by_id("S-VAL-01"), layer="L1")])
    for bad in (0.0, -1.0, math.nan, None):
        with pytest.raises(RuleError, match="score_value"):
            validate_rules([replace(by_id("S-VAL-01"), score_value=bad)])
    with pytest.raises(RuleError, match="score_value 必须为 0"):
        validate_rules([replace(by_id("R-ST-01"), score_value=1.0)])


def test_validate_rejects_identical_conditions_in_same_layer():
    twin = replace(by_id("R-LAW-01"), rule_id="R-LAW-99")
    with pytest.raises(RuleError, match="完全相同"):
        validate_rules([by_id("R-LAW-01"), twin])


def test_group_rules_sorts_deterministically():
    grouped = group_rules(sorted(DEFAULT_RULES, key=lambda r: r.rule_id, reverse=True))
    assert [rule.rule_id for rule in grouped["L1"]] == sorted(rule.rule_id for rule in grouped["L1"])
    assert set(grouped) == set(R.LAYERS)


# ---------------------------------------------------------------------------
# 判定器
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "op, value, threshold, hit",
    [
        (">", 0.35, 0.3, True), (">", 0.3, 0.3, False), (">", 0.2, 0.3, False),
        (">=", 0.3, 0.3, True), (">=", 0.29, 0.3, False),
        ("<", 5.0, 5.0, False), ("<", 4.99, 5.0, True),
        ("<=", 0.0, 0.0, True), ("<=", 0.01, 0.0, False),
        ("==", 1.0, 1.0, True), ("==", 0.0, 1.0, False),
        ("!=", 0.0, 1.0, True), ("!=", 1.0, 1.0, False),
    ],
)
def test_evaluate_numeric_ops(op, value, threshold, hit):
    rule = Rule("R-T", "L3", "VETO", "universe", "debt_ratio", op, threshold)
    validate_rules([rule])
    result = evaluate(rule, num("debt_ratio", value))
    assert (result is not None) is hit


def test_hit_carries_version_layer_scope_detail_and_evidence():
    rule = replace(by_id("R-GOV-02"), version=3)
    hit = evaluate(rule, num("pledge_ratio", 0.35, metric_id=42))
    assert (hit.rule_id, hit.rule_version, hit.layer, hit.scope, hit.outcome) == (
        "R-GOV-02", 3, "L1", "universe", "VETO"
    )
    assert hit.detail == "pledge_ratio=0.35 > 0.3"
    assert hit.evidence_ref == '{"metric_id": 42}'
    # scope 可由调用方覆盖（持仓复跑用同一批规则产出 portfolio 命中）
    assert evaluate(rule, num("pledge_ratio", 0.35), scope="portfolio").scope == "portfolio"


def test_hit_detail_formats_large_numbers_with_thousands_separator():
    hit = evaluate(by_id("R-SIZE-01"), num("total_mv", 1_234_567.0))
    assert hit.detail == "total_mv=1,234,567 < 2,000,000"
    hit = evaluate(by_id("R-LIQ-01"), num("avg_amount_20d", 123_456.789))
    assert hit.detail == "avg_amount_20d=123,456.789 < 300,000"


def test_evaluate_in_and_not_in_on_single_and_multi_values():
    law, audit = by_id("R-LAW-01"), by_id("R-GOV-01")
    assert evaluate(law, MetricValue("event_type", values=())) is None
    assert evaluate(law, MetricValue("event_type", values=("业绩大幅下修",))) is None
    hit = evaluate(law, MetricValue("event_type", values=("业绩大幅下修", "立案调查")))
    assert hit.outcome == "VETO" and "立案调查" in hit.detail
    assert evaluate(audit, txt("audit_opinion", "标准无保留")) is None
    hit = evaluate(audit, txt("audit_opinion", "保留意见"))
    assert hit.outcome == "VETO" and hit.detail == "audit_opinion=保留意见 NOT_IN [标准无保留]"


def test_evaluate_missing_op_hits_whenever_value_absent():
    rule = Rule("R-M", "L3", "REVIEW", "universe", "pledge_ratio", "MISSING")
    assert evaluate(rule, None).outcome == "REVIEW"
    assert evaluate(rule, MetricValue("pledge_ratio")).outcome == "REVIEW"
    assert evaluate(rule, num("pledge_ratio", 0.1)) is None


@pytest.mark.parametrize("value", [True, False, math.nan, math.inf, "0.5", None])
def test_non_numeric_values_are_treated_as_missing(value):
    """bool / NaN / inf / 字符串都不是可判定的数值：按缺失处理，不让规则静默不命中。"""
    hit = evaluate(by_id("R-GOV-02"), num("pledge_ratio", value))
    assert hit.outcome == "REVIEW" and hit.detail.startswith("字段缺失：pledge_ratio")


def test_low_confidence_llm_extraction_is_forced_to_review():
    """LLM 只做提取与提示、不做判定：置信度不足时不否决、不加分，一律转人工。"""
    law, val = by_id("R-LAW-01"), by_id("S-VAL-01")
    event = MetricValue("event_type", values=("立案调查",), source="llm", confidence=0.6, doc_ref='{"doc_id":"a1"}')
    hit = evaluate(law, event)
    assert hit.outcome == "REVIEW" and "LLM 置信度 0.6 不足" in hit.detail and "立案调查" in hit.detail
    assert hit.evidence_ref == '{"doc_ref": {"doc_id": "a1"}}'

    low_score = evaluate(val, num("pe_pct_5y", 0.3, source="llm", confidence=0.2))
    assert low_score.outcome == "REVIEW" and low_score.score == 0.0
    # 未给置信度 / 非有限数同样视为不足
    assert evaluate(law, MetricValue("event_type", values=("立案调查",), source="llm")).outcome == "REVIEW"
    assert evaluate(law, MetricValue("event_type", values=("立案调查",), source="llm", confidence=math.nan)).outcome == "REVIEW"

    # 置信度达标才按规则本体处置；非 LLM 来源不看置信度
    assert evaluate(law, MetricValue("event_type", values=("立案调查",), source="llm", confidence=0.75)).outcome == "VETO"
    assert evaluate(law, MetricValue("event_type", values=("立案调查",), source="external", confidence=0.1)).outcome == "VETO"
    good = evaluate(val, num("pe_pct_5y", 0.3, source="llm", confidence=0.9))
    assert good.outcome == "SCORE" and good.score == 1.0

    # 阈值可配
    assert evaluate(law, event, llm_confidence_min=0.5).outcome == "VETO"


def test_multi_value_event_downgrades_only_the_low_confidence_part():
    """多值事件逐行区分可信与否：有可信事件命中就按规则处置；只有低置信度 LLM 结果命中时转人工。"""
    law = by_id("R-LAW-01")
    only_llm = MetricValue("event_type", values=("立案调查",), untrusted=("立案调查",), source="llm", confidence=0.3)
    hit = evaluate(law, only_llm)
    assert hit.outcome == "REVIEW" and "LLM 置信度 0.3 不足" in hit.detail and "立案调查" in hit.detail
    mixed = MetricValue("event_type", values=("立案调查", "行政处罚"), untrusted=("立案调查",), source="mixed")
    assert evaluate(law, mixed).outcome == "VETO"
    unrelated = MetricValue("event_type", values=("业绩大幅下修",), untrusted=("业绩大幅下修",), source="llm", confidence=0.3)
    assert evaluate(law, unrelated) is None


def test_evaluate_rejects_unknown_op_and_missing_threshold():
    with pytest.raises(RuleError, match="不支持的 op"):
        evaluate(replace(by_id("R-ST-01"), op="BETWEEN"), num("is_st", 1.0))
    with pytest.raises(RuleError, match="缺少 threshold"):
        evaluate(replace(by_id("R-ST-01"), threshold=None), num("is_st", 1.0))


def test_rule_roundtrips_through_db_row():
    for rule in DEFAULT_RULES:
        names = (
            "rule_id version layer severity scope metric_key op threshold enum_values on_missing score_value "
            "industry_group effective_from enabled note"
        ).split()
        row = dict(zip(names, rule_row(rule)))
        assert rule_from_row(row) == rule


def test_rule_engine_has_no_dynamic_evaluation():
    """I-29：规则引擎不做任意表达式求值（re.compile 之类带前缀的同名方法不算）。"""
    dynamic = re.compile(r"(?<![\w.])(eval|exec|compile)\(")
    for path in STRATEGY_DIR.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            assert not dynamic.search(line), f"{path.name}:{lineno} 不应做动态求值：{line.strip()}"
        assert "__import__" not in text, f"{path.name} 不应使用 __import__"
