"""漏斗判定（evaluator.py）：逐层交集、VETO/REVIEW/SCORE 的后果、逐层快照、确定性。"""
from __future__ import annotations

from dataclasses import replace

from conftest import strategy_view as symbol_view

from yafip.strategy.evaluator import run_funnel, run_layer
from yafip.strategy.rules import DEFAULT_RULES, LAYERS


def funnel_of(views, rules=DEFAULT_RULES):
    return run_funnel(views, rules)


def hit_ids(result):
    return sorted(hit.rule_id for hit in result.hits)


def test_full_pass_survives_every_layer_with_score():
    result = funnel_of({"600519.SH": symbol_view(pe_pct_5y=0.30)})
    assert [layer.layer for layer in result.layers] == ["L0", *LAYERS]
    assert result.funnel == [{"layer": "L0", "n": 1}, {"layer": "L1", "n": 1}, {"layer": "L2", "n": 1},
                             {"layer": "L3", "n": 1}, {"layer": "L4", "n": 1}]
    row = result.final.rows["600519.SH"]
    # 两条估值规则都命中：分位 < 70% 加 1 分，< 40% 再加 1 分
    assert row.score == 2.0 and row.reasons == [] and row.reason == ""
    assert result.hits == [], "全部达标的标的不应有任何命中"


def test_score_only_adds_up_and_never_affects_survival():
    views = {
        "A": symbol_view(pe_pct_5y=0.30),       # 2 分
        "B": symbol_view(pe_pct_5y=0.50),       # 1 分
        "C": symbol_view(pe_pct_5y=0.90),       # 0 分
        "D": symbol_view(**{"!pe_pct_5y": 0}),  # 缺失：跳过，不否决、不转人工
    }
    result = funnel_of(views)
    assert result.final.survivors == ["A", "B", "C", "D"]
    assert {symbol: row.score for symbol, row in result.final.rows.items()} == {"A": 2.0, "B": 1.0, "C": 0.0, "D": 0.0}
    assert result.hits == [], "评分不写命中"


def test_veto_removes_at_its_layer_and_stops_there():
    """逐层取交集：在 L1 被否决的标的不会再进 L2，也就不会留下 L2 的命中。"""
    result = funnel_of({"A": symbol_view(is_st=1.0, total_mv=1_000.0)})
    assert result.funnel == [{"layer": "L0", "n": 1}, {"layer": "L1", "n": 0},
                             {"layer": "L2", "n": 0}, {"layer": "L3", "n": 0}, {"layer": "L4", "n": 0}]
    assert hit_ids(result) == ["R-ST-01"]
    assert "A" not in result.final.rows


def test_vetoes_at_l2_and_l3():
    thin = funnel_of({"A": symbol_view(total_mv=1_999_999.0), "B": symbol_view(avg_amount_20d=299_000.0)})
    assert thin.final.survivors == []
    assert sorted((hit.rule_id, hit.layer) for hit in thin.hits) == [("R-LIQ-01", "L2"), ("R-SIZE-01", "L2")]

    weak = funnel_of({
        "roe": symbol_view(roe_5y_mean=0.12),          # <= 0.12 否决
        "cash": symbol_view(ocf_np_ratio_3y=0.79),
        "deduct": symbol_view(deduct_ratio=0.5),
        "debt": symbol_view(debt_ratio=0.61),
        "div": symbol_view(fcf_div_cover=0.5),         # 只转人工
    })
    assert weak.final.survivors == ["div"]
    assert weak.final.rows["div"].reason == "R-DIV-01：fcf_div_cover=0.5 < 1.5"
    assert hit_ids(weak) == ["R-DIV-01", "R-QUAL-01", "R-QUAL-02", "R-QUAL-03", "R-QUAL-04"]


def test_hard_veto_rules_on_bypass_data():
    """旁路数据接入后，硬排雷规则按实际值否决。"""
    views = {
        "loss": symbol_view(deduct_np_5y_min=0.0),
        "probe": symbol_view(event_type=("立案调查",)),
        "audit": symbol_view(audit_opinion="保留意见"),
        "pledge": symbol_view(pledge_ratio=0.31),
        "goodwill": symbol_view(goodwill_ratio=0.11),
        "revise": symbol_view(event_type=("业绩大幅下修", "主营业务重大不利变更")),
        "ok": symbol_view(),
    }
    result = funnel_of(views)
    assert result.final.survivors == ["ok"]
    assert hit_ids(result) == ["R-CHG-01", "R-GOV-01", "R-GOV-02", "R-GOV-03", "R-LAW-01", "R-QUA-01"]


def test_review_keeps_symbol_in_pool_and_records_reason():
    result = funnel_of({"A": symbol_view(audit_opinion="保留意见"), "B": symbol_view(fcf_div_cover=1.0)})
    # 审计非标是 L1 否决；分红覆盖不足只是待复核
    assert result.final.survivors == ["B"]
    assert result.final.rows["B"].reason == "R-DIV-01：fcf_div_cover=1 < 1.5"


def test_all_hits_in_same_layer_are_recorded_even_after_a_veto():
    result = funnel_of({"A": symbol_view(is_st=1.0, list_years=2.0, pledge_ratio=0.5)})
    assert hit_ids(result) == ["R-GOV-02", "R-LIST-01", "R-ST-01"]


def test_review_reasons_accumulate_across_layers_in_snapshot():
    view = symbol_view()
    view.pop("pledge_ratio")
    result = funnel_of({"A": view, "B": symbol_view()})
    l1_row = result.layers[1].rows["A"]
    assert l1_row.reason == "R-GOV-02：字段缺失：pledge_ratio"
    assert result.layers[1].survivors == ["A", "B"], "转人工不剔除"
    assert result.layers[2].rows["A"].reason == l1_row.reason
    assert result.final.rows["B"].reason == ""


def test_layer_snapshots_are_independent_copies():
    result = funnel_of({"A": symbol_view(fcf_div_cover=1.0)})
    result.final.rows["A"].reasons.append("事后改动")
    assert result.layers[2].rows["A"].reasons == [], "各层快照互不影响"


def test_funnel_is_deterministic_and_sorted():
    views = {f"S{i:02d}": symbol_view() for i in range(20)}
    first = funnel_of(views)
    second = funnel_of(dict(reversed(list(views.items()))))
    assert first.funnel == second.funnel
    assert first.final.survivors == sorted(views)
    assert [hit.detail for hit in first.hits] == [hit.detail for hit in second.hits]


def test_symbols_argument_restricts_l0():
    views = {"A": symbol_view(), "B": symbol_view(is_st=1.0), "C": symbol_view()}
    assert funnel_of(views).funnel[0] == {"layer": "L0", "n": 3}
    assert run_funnel(views, DEFAULT_RULES, symbols=["B", "C", "C"]).funnel[0] == {"layer": "L0", "n": 2}


def test_symbol_without_any_metrics_is_vetoed_not_crashing():
    result = run_funnel({"GHOST": {}}, DEFAULT_RULES)
    assert result.final.survivors == []
    st = next(hit for hit in result.hits if hit.rule_id == "R-ST-01")
    assert st.outcome == "VETO" and st.detail == "字段缺失：is_st"


def test_industry_group_rule_applies_only_to_matching_industry():
    rule = replace(next(r for r in DEFAULT_RULES if r.rule_id == "R-QUAL-04"), industry_group="J66")
    views = {
        "bank": symbol_view(debt_ratio=0.9, industry_code="J66"),
        "tech": symbol_view(debt_ratio=0.9, industry_code="C39"),
        "unknown": symbol_view(debt_ratio=0.9, **{"!industry_code": 0}),
    }
    result = run_funnel(views, [rule])
    assert result.final.survivors == ["tech", "unknown"]
    assert [(hit.rule_id, hit.outcome) for hit in result.hits] == [("R-QUAL-04", "VETO")]


def test_run_layer_without_state_starts_from_zero():
    result = run_layer("L4", [r for r in DEFAULT_RULES if r.layer == "L4"], {"A": symbol_view()}, ["A"])
    assert result.survivors == ["A"] and result.rows["A"].score == 2.0
