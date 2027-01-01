"""持仓 scope（I-28）：持仓复跑 L1 规则集只产出告警，不改候选池、不改持仓。"""
from __future__ import annotations

from conftest import strategy_view
from yafip.strategy.evaluator import PORTFOLIO, run_funnel, run_portfolio
from yafip.strategy.rules import DEFAULT_RULES


def test_portfolio_rerun_uses_only_l1_rules_and_marks_scope():
    # 持仓标的规模很小（不满足 L2），但持仓复跑不看 L2 及以后的规则
    view = strategy_view(total_mv=1_000.0, avg_amount_20d=1.0, roe_5y_mean=0.01)
    hits = run_portfolio({"600519.SH": view}, DEFAULT_RULES, ["600519.SH"])
    assert hits == [], "持仓复跑只跑 L1；L2/L3 的不达标不构成告警"
    probe = strategy_view(event_type=("立案调查",), fcf_div_cover=0.2)
    hits = run_portfolio({"000001.SZ": probe}, DEFAULT_RULES, ["000001.SZ"])
    assert [(hit.rule_id, hit.outcome, hit.scope, hit.layer) for hit in hits] == [
        ("R-LAW-01", "VETO", PORTFOLIO, "L1")
    ]


def test_portfolio_veto_is_an_alert_not_a_pool_change():
    """候选池命中 = 剔除；持仓命中 = 清仓告警。两者 scope 分开，互不影响。"""
    views = {"A": strategy_view(event_type=("资金占用",))}
    universe = run_funnel(views, DEFAULT_RULES, symbols=["A"])
    portfolio = run_portfolio(views, DEFAULT_RULES, ["A"])
    assert universe.final.survivors == [] and universe.hits[0].scope == "universe"
    assert [hit.scope for hit in portfolio] == [PORTFOLIO] and portfolio[0].outcome == "VETO"
    # 指标视图是只读输入：复跑前后不变
    assert views["A"]["event_type"].values == ("资金占用",)


def test_portfolio_missing_bypass_data_becomes_review_alert():
    view = strategy_view(**{"!audit_opinion": 0, "!pledge_ratio": 0})
    hits = run_portfolio({"A": view}, DEFAULT_RULES, ["A"])
    assert sorted((hit.rule_id, hit.outcome) for hit in hits) == [
        ("R-GOV-01", "REVIEW"), ("R-GOV-02", "REVIEW")
    ]


def test_portfolio_alert_for_listed_under_five_years():
    """用户确认（A6）：持仓复跑保持 L1 全集——上市年限既是准入标准也是持有标准。"""
    hits = run_portfolio({"NEW": strategy_view(list_years=3.0)}, DEFAULT_RULES, ["NEW"])
    assert [(hit.rule_id, hit.outcome) for hit in hits] == [("R-LIST-01", "VETO")]


def test_portfolio_rerun_accepts_symbols_outside_universe():
    assert run_portfolio({}, DEFAULT_RULES, []) == []
    hits = run_portfolio({"GHOST": {}}, DEFAULT_RULES, ["GHOST"])
    assert {hit.outcome for hit in hits} == {"VETO", "REVIEW"}
