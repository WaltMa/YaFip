"""指标视图：旁路指标取数（最新报告期、来源优先级、口径版本、事件聚合与有效期）与内置字段的缺失原因。"""
from __future__ import annotations

import json
import math
from datetime import date

import pytest
from conftest import (
    SCREEN_AS_OF,
    SCREEN_PASS_AMOUNT,
    SCREEN_PASS_MV,
    SCREEN_STOCKS,
    make_db,
    make_strategy_service,
    run_screen,
    seed_screen_data,
)
from yafip.strategy.repository import StrategyRepository

A = "600519.SH"
EARLY, LATE = "2025-01-02", "2025-01-08"


def add_metric(db, symbol, key, *, value=None, text=None, period="", as_of=SCREEN_AS_OF, source="external",
               confidence=None, calc_version=None, doc_ref=None):
    db.execute(
        "INSERT INTO strategy_metric(market, symbol, metric_key, period, value, text_value, as_of_date, source, "
        "doc_ref, confidence, calc_version, created_at) VALUES('CN_A', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (symbol, key, period, value, text, as_of, source, doc_ref, confidence, calc_version or "", "2025-01-06T00:00:00"),
    )
    return db.scalar("SELECT MAX(id) FROM strategy_metric")


def view(db, as_of=SCREEN_AS_OF, **overrides):
    options = {"llm_confidence_min": 0.75, "event_valid_days": 730}
    options.update(overrides)
    return StrategyRepository(db).latest_metrics("CN_A", as_of, **options)


# ---------------------------------------------------------------------------
# 单值指标
# ---------------------------------------------------------------------------
def test_empty_table_returns_nothing(tmp_path):
    assert view(make_db(tmp_path)) == {}


def test_takes_latest_row_on_or_before_as_of_and_never_future_rows(tmp_path):
    db = make_db(tmp_path)
    add_metric(db, A, "roe_5y_mean", value=0.20, as_of=EARLY)
    add_metric(db, A, "roe_5y_mean", value=0.05, as_of=LATE)
    at_screen_day = view(db)[A]["roe_5y_mean"]
    assert at_screen_day.value == 0.20 and at_screen_day.as_of_date == EARLY
    later = view(db, LATE)[A]["roe_5y_mean"]
    assert later.value == 0.05 and later.as_of_date == LATE
    assert view(db, "2025-01-01") == {}, "筛选日早于全部指标行：视为缺失"


def test_newest_period_wins_when_dates_differ_and_period_breaks_ties(tmp_path):
    db = make_db(tmp_path)
    add_metric(db, A, "debt_ratio", value=0.70, period="2023", as_of="2024-04-01")
    add_metric(db, A, "debt_ratio", value=0.40, period="2024", as_of="2025-01-02")
    add_metric(db, A, "debt_ratio", value=0.55, period="2024Q3", as_of="2025-01-02")
    assert view(db)[A]["debt_ratio"].value == 0.55, "同一日期取 period 最新的报告期"
    add_metric(db, A, "debt_ratio", value=0.44, period="2024", as_of="2025-01-03")
    assert view(db)[A]["debt_ratio"].value == 0.44, "更晚的日期优先于 period 排序"


def test_source_priority_breaks_ties(tmp_path):
    db = make_db(tmp_path)
    add_metric(db, A, "pledge_ratio", value=0.11, source="llm")
    add_metric(db, A, "pledge_ratio", value=0.22, source="external")
    add_metric(db, A, "pledge_ratio", value=0.33, source="tushare")
    assert view(db)[A]["pledge_ratio"].value == 0.33
    db.execute("DELETE FROM strategy_metric WHERE source='tushare'")
    assert view(db)[A]["pledge_ratio"].value == 0.22
    db.execute("DELETE FROM strategy_metric WHERE source='external'")
    assert view(db)[A]["pledge_ratio"].value == 0.11


def test_percentile_metric_only_accepts_current_calc_version(tmp_path):
    db = make_db(tmp_path)
    add_metric(db, A, "pe_pct_5y", value=0.90, period="5Y", calc_version="pct-v0")
    assert A not in view(db), "只有旧口径版本的行：该指标视为缺失"
    add_metric(db, A, "pe_pct_5y", value=0.30, period="5Y", calc_version="pct-v1")
    assert view(db)[A]["pe_pct_5y"].value == 0.30


def test_value_types_follow_metric_spec(tmp_path):
    db = make_db(tmp_path)
    row_id = add_metric(db, A, "audit_opinion", text="保留意见", doc_ref='{"doc_id": "ann-1", "page": 3}')
    add_metric(db, A, "industry_code", text="C39")
    add_metric(db, A, "unknown_metric", value=1.0)
    metrics = view(db)[A]
    audit = metrics["audit_opinion"]
    assert audit.text == "保留意见" and audit.value is None and audit.metric_id == row_id
    assert json.loads(audit.evidence) == {"metric_id": row_id, "doc_ref": {"doc_id": "ann-1", "page": 3}}
    assert metrics["industry_code"].text == "C39"
    assert "unknown_metric" not in metrics, "未注册的指标键不参与判定"


def test_symbols_filter_limits_the_view(tmp_path):
    db = make_db(tmp_path)
    add_metric(db, A, "roe_5y_mean", value=0.2)
    add_metric(db, "601318.SH", "roe_5y_mean", value=0.3)
    assert set(view(db, symbols=[A])) == {A}
    assert set(view(db, symbols=["000001.SZ"])) == {"000001.SZ"}, "没有指标行的标的也有空视图"


def test_non_finite_confidence_is_treated_as_missing(tmp_path):
    db = make_db(tmp_path)
    add_metric(db, A, "audit_opinion", text="保留意见", source="llm", confidence=math.nan)
    assert view(db)[A]["audit_opinion"].confidence is None


# ---------------------------------------------------------------------------
# 事件（多值）
# ---------------------------------------------------------------------------
def add_event(db, symbol, text, as_of, period="", source="external", confidence=None, doc_ref=None):
    return add_metric(db, symbol, "event_type", text=text, period=period, as_of=as_of, source=source,
                      confidence=confidence, doc_ref=doc_ref)


def test_events_are_aggregated_deduplicated_and_ordered(tmp_path):
    db = make_db(tmp_path)
    add_event(db, A, "立案调查", "2024-06-01")
    add_event(db, A, "立案调查", "2024-07-01", period="dup")     # 同类事件重复公告：去重
    add_event(db, A, "行政处罚", "2024-06-01", period="same-day-2")  # 同一天两条事件不互相覆盖
    add_event(db, A, "资金占用", "2024-12-01", period="E3")
    event = view(db)[A]["event_type"]
    assert event.values == ("立案调查", "行政处罚", "资金占用")
    assert event.untrusted == () and event.source == "external" and event.as_of_date == "2024-12-01"
    evidence = json.loads(event.evidence)["doc_ref"]
    assert [item["text"] for item in evidence] == ["立案调查", "行政处罚", "立案调查", "资金占用"]
    assert not event.missing and event.value is None and event.text is None


def test_event_validity_window_is_measured_in_days_before_as_of(tmp_path):
    db = make_db(tmp_path)
    add_event(db, A, "立案调查", "2024-06-01")
    add_event(db, A, "业绩大幅下修", "2020-01-01")
    assert view(db)[A]["event_type"].values == ("立案调查",), "默认 730 天：五年前的事件已过有效期"
    forever = view(db, event_valid_days=0)[A]["event_type"]
    assert forever.values == ("业绩大幅下修", "立案调查")
    assert view(db, event_valid_days=200)[A]["event_type"].values == (), "窗口小于事件年龄：没有有效事件"
    assert "601318.SH" not in view(db), "没有事件行的标的不产生指标"


def test_low_confidence_llm_events_are_marked_untrusted(tmp_path):
    db = make_db(tmp_path)
    add_event(db, A, "立案调查", "2024-06-01", source="llm", confidence=0.4, doc_ref='{"doc_id": "a1"}')
    add_event(db, A, "违规担保", "2024-07-01", period="E2", source="llm", confidence=0.9)
    add_event(db, A, "行政处罚", "2024-08-01", period="E3", source="llm")   # 未给置信度
    event = view(db)[A]["event_type"]
    assert event.untrusted == ("立案调查", "行政处罚")
    assert event.source == "llm" and event.confidence == 0.4
    assert view(db, llm_confidence_min=0.3)[A]["event_type"].untrusted == ("行政处罚",)
    assert view(db, symbols=[A])[A]["event_type"].values == ("立案调查", "违规担保", "行政处罚")


def test_mixed_event_sources_are_reported_as_mixed(tmp_path):
    db = make_db(tmp_path)
    add_event(db, A, "立案调查", "2024-06-01", source="tushare")
    add_event(db, A, "行政处罚", "2024-07-01", period="E2", source="external")
    assert view(db)[A]["event_type"].source == "mixed"


# ---------------------------------------------------------------------------
# 服务层合并视图
# ---------------------------------------------------------------------------
def test_service_view_merges_builtin_and_bypass_fields(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    add_metric(db, SCREEN_STOCKS[0]["symbol"], "roe_5y_mean", value=0.2)
    with service.store.read_snapshot():
        metrics, meta = service.universe_metrics(SCREEN_AS_OF)
    a = metrics[SCREEN_STOCKS[0]["symbol"]]
    assert a["is_st"].value == 0.0 and a["list_years"].value == pytest.approx(
        (date(2025, 1, 6) - date(2000, 1, 1)).days / 365.25
    )
    assert a["total_mv"].value == SCREEN_PASS_MV and a["total_mv"].as_of_date == SCREEN_AS_OF
    assert a["avg_amount_20d"].value > SCREEN_PASS_AMOUNT, "夹具每日成交额递增，均值略高于基准"
    assert a["in_whitelist"].value == 1.0 and a["roe_5y_mean"].value == 0.2
    assert a["event_type"].values == ()
    assert metrics["601318.SH"]["in_whitelist"].value == 0.0
    assert meta["symbols"] == 7 and meta["metric_as_of"] == SCREEN_AS_OF and meta["bar_as_of"] == SCREEN_AS_OF
    assert meta["symbols_without_bars"] == {"600036.SH"}


def test_service_view_explains_why_a_builtin_field_is_missing(tmp_path):
    """内置字段取不到值时带缺失原因（进命中 detail）：无日 K、窗口内无行情、名称缺失、上市日缺失。"""
    db = make_db(tmp_path)
    seed_screen_data(db, [{"symbol": "600036.SH", "name": "招商银行", "mv": SCREEN_PASS_MV, "amount": None}])
    # 行情停在一年多以前：有日 K，但最近的 20 个交易日窗口里没有
    seed_screen_data(
        db,
        [{"symbol": "600000.SH", "name": "浦发银行", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT}],
        as_of="2024-11-29",
    )
    seed_screen_data(
        db,
        [{"symbol": "000002.SZ", "name": "  ", "list_date": None, "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT}],
    )
    _, service, _ = make_strategy_service(tmp_path, seed=False, db=db)
    with service.store.read_snapshot():
        metrics, meta = service.universe_metrics(SCREEN_AS_OF)
    assert metrics["600036.SH"]["avg_amount_20d"].missing_reason == "无日 K 数据"
    assert metrics["600000.SH"]["avg_amount_20d"].missing_reason == "窗口内无行情"
    assert metrics["000002.SZ"]["is_st"].missing_reason == "名称缺失"
    assert metrics["000002.SZ"]["list_years"].missing_reason == "上市日缺失"
    assert metrics["000002.SZ"]["avg_amount_20d"].missing is False
    assert meta["symbols_without_bars"] == {"600036.SH"}
    # 运行后这些原因原样出现在命中依据里，方便判断是「数据没覆盖」还是「真的不达标」
    _, result = run_screen(service)
    details = {(row["symbol"], row["rule_id"]): row["detail"] for row in db.query(
        "SELECT symbol, rule_id, detail FROM strategy_rule_hit "
        "WHERE rule_id IN ('R-LIQ-01', 'R-ST-01', 'R-LIST-01') ORDER BY symbol, rule_id"
    )}
    assert details == {
        ("600036.SH", "R-LIQ-01"): "字段缺失：avg_amount_20d（无日 K 数据）",
        ("600000.SH", "R-LIQ-01"): "字段缺失：avg_amount_20d（窗口内无行情）",
        ("000002.SZ", "R-ST-01"): "字段缺失：is_st（名称缺失）",
        ("000002.SZ", "R-LIST-01"): "字段缺失：list_years（上市日缺失）",
    }
    assert result["no_bars_vetoed"] == 1, "只有「无日 K」算数据未覆盖；窗口内无行情是真的不达标"


def test_no_bars_vetoed_counts_only_symbols_lost_to_missing_data(tmp_path):
    """「因无日 K 被否决」只数仅因缺数据落选的标的：市值也不达标的本来就会落选，不算数据未覆盖的损失。"""
    db, service, _ = make_strategy_service(
        tmp_path,
        [
            {"symbol": "600519.SH", "name": "贵州茅台", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT, "whitelist": True},
            # 仅因无日 K 被否决：数据覆盖到了就能判定，才是补行情能挽回的标的
            {"symbol": "600036.SH", "name": "招商银行", "mv": SCREEN_PASS_MV, "amount": None},
            # 市值不足 + 无日 K：两条规则都命中，但补了日 K 也照样落选
            {"symbol": "000002.SZ", "name": "万科A", "mv": 1_000.0, "amount": None},
            {"symbol": "600000.SH", "name": "浦发银行", "mv": SCREEN_PASS_MV, "amount": 1_000.0},
        ],
    )
    _, result = run_screen(service)
    assert result["pool_size"] == 1 and result["veto_count"] == 4
    assert result["no_bars_vetoed"] == 1, "市值不足且无日 K 的标的不应计入「因无日 K 被否决」"
    rows = db.query("SELECT symbol, rule_id FROM strategy_rule_hit WHERE symbol='000002.SZ' ORDER BY rule_id")
    assert [(row["symbol"], row["rule_id"]) for row in rows] == [
        ("000002.SZ", "R-LIQ-01"),
        ("000002.SZ", "R-SIZE-01"),
    ], "同层多规则命中全部留痕（便于回答「为什么被剔除」）"
